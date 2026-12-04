"""disk-tracker: who uses the space on the big shared disks, and where.

For each target in config/disk_tracker.toml (a host and a directory on it),
about once a day: log in over SSH as the collector does, run the walker
(walker.py, sent over stdin) at low CPU and I/O priority, and keep a SQLite
database, <name>.sqlite, that answers in well under a second:

  - how much is under a directory (its dirs row);
  - how much each user/group owns (owners, a small table);
  - how much each user/group owns under a directory (usage, one key range).

One database, one schema, updated in place. A scan is done in parts, one
transaction each: first the root directory alone, then each directory
directly under it with everything below (a "unit"), then the totals of the
whole tree. A part's answers are applied as they arrive; it commits, and the
WAL is checkpointed into the database file. The parts still to do are kept
in the database (pending), so a scan that fails or is killed (a deploy)
loses only the unit it was in, and the next start carries on from there: a
first scan of shire takes days. The database is in WAL mode, so the thread
that feeds the walker reads the directories, from a second connection, as
they were before the part, while the part changes them.

The database file is meant to be read from any host that mounts shire, with
query.py, which is copied next to it at startup. Those readers open it
immutable: they ignore the WAL and take no locks (NFS), so they see the
database file as the last checkpoint left it: while a scan runs, the units
it has finished are new and the others as the last scan left them. The file
is 664, so they can't write to it.

Scans are incremental. The walker is sent every known directory with its
inode, ctime and mtime, the names of its files, and a digest of what they
added up to. An unchanged directory (no entry added, removed or renamed) isn't
listed again; its files are lstatted by name, which catches a file that grew
or shrank in place, and the walker answers with an empty line if they add up
to the same. A changed or new directory is listed. README.md, "Disk
tracker", has the schema.

Everything lives in /srv/shire (${GADGET_SHIRE_DIR}/disk-tracker): a big
tree's database doesn't fit on the VM's /local. Each scan's outcome goes to
VictoriaMetrics as gadget_disk_tracker_*.
"""

import fcntl
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import shlex
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
import urllib.request
import zlib
from pathlib import Path

SRV = Path("/srv")
CONFIG_FILE = SRV / "config" / "disk_tracker.toml"
KNOWN_HOSTS = SRV / "config" / "known_hosts"
WALKER = SRV / "disk_tracker" / "walker.py"
SHIRE = SRV / "shire"
KEY_SRC = Path("/run/secrets/ssh-key")
KEY_COPY = Path("/dev/shm/gadget-ssh-key")
WALKER_KEY = Path("/run/secrets/gadget/disk-walker-key")
SERVER_PORT = 9120
VM_URL = os.environ["GADGET_VM_URL"]

QUERY = SRV / "disk_tracker" / "query.py"
RETRY_S = 3600          # after a failed scan
TICK_S = 300            # how often the loop looks for a due scan
PROGRESS_S = 300        # how often a running scan pushes its elapsed time
THREADS = 32            # the walker's parallel lstat calls, unless the target says
SEP = "\x01"            # "/" in keys: sorts before any name byte
END = "\x02"            # a subtree is the keys from k up to (not including) k + END
BATCH = 10_000

# The collector's agent bootstrap (collector/ssh_checks.py): leave the NFS home
# directory at once, run isolated, read the source from stdin. Low CPU and I/O
# priority: the target is a file server with users on it.
BOOTSTRAP = (
    "import sys;n=int(sys.stdin.buffer.readline());"
    "exec(compile(sys.stdin.buffer.read(n),'disk-tracker-walker','exec'))"
)
REMOTE_CMD = ("cd / && exec nice -n 19 ionice -c 2 -n 7 "
              f"/usr/bin/python3 -I -u -c {shlex.quote(BOOTSTRAP)}")

# Directories are keyed by path under the root, each "/name" written SEP+name:
# the root is '', a/b is '\x01a\x01b'. In key order a directory comes right
# before everything under it, so a subtree is one key range, k <= key < k+END,
# in every table keyed by directory.
SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS dirs (
    key TEXT PRIMARY KEY,
    ino INTEGER, uid INTEGER, gid INTEGER,
    mtime INTEGER, ctime INTEGER,      -- nanoseconds
    error TEXT,                       -- e.g. 'EACCES': not listed, contents not counted
    digest TEXT,                      -- the walker's, of what its files added up to
    -- the whole subtree, this directory included:
    bytes INTEGER NOT NULL DEFAULT 0,           -- allocated (st_blocks * 512, as du)
    apparent_bytes INTEGER NOT NULL DEFAULT 0,  -- st_size
    files INTEGER NOT NULL DEFAULT 0,
    subdirs INTEGER NOT NULL DEFAULT 0,         -- directories, this one included
    unreadable INTEGER NOT NULL DEFAULT 0       -- directories with an error
) WITHOUT ROWID;
-- The names of the files directly in a directory (zlib'd JSON), so an
-- unchanged directory's files can be lstatted without listing it.
CREATE TABLE IF NOT EXISTS names (key TEXT PRIMARY KEY, names BLOB NOT NULL) WITHOUT ROWID;
-- The files directly in a directory, and its own blocks, by owner; files with
-- several hard links are in links instead.
CREATE TABLE IF NOT EXISTS usage (
    dir TEXT NOT NULL, uid INTEGER NOT NULL, gid INTEGER NOT NULL,
    files INTEGER NOT NULL, bytes INTEGER NOT NULL, apparent_bytes INTEGER NOT NULL,
    PRIMARY KEY (dir, uid, gid)
) WITHOUT ROWID;
-- A file with several hard links, in each directory it is in; it is counted
-- once, where counted = 1: in the directory whose key sorts first.
CREATE TABLE IF NOT EXISTS links (
    dir TEXT NOT NULL, ino INTEGER NOT NULL, uid INTEGER NOT NULL, gid INTEGER NOT NULL,
    bytes INTEGER NOT NULL, apparent_bytes INTEGER NOT NULL,
    counted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (dir, ino)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS links_ino ON links (ino);
-- Everything counted directly in a directory, by owner.
CREATE VIEW IF NOT EXISTS direct AS
    SELECT dir, uid, gid, files, bytes, apparent_bytes FROM usage
    UNION ALL
    SELECT dir, uid, gid, 1, bytes, apparent_bytes FROM links WHERE counted;
-- direct, summed over the whole tree.
CREATE TABLE IF NOT EXISTS owners (
    uid INTEGER NOT NULL, gid INTEGER NOT NULL,
    files INTEGER NOT NULL, bytes INTEGER NOT NULL, apparent_bytes INTEGER NOT NULL,
    PRIMARY KEY (uid, gid)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS users (uid INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS groups (gid INTEGER PRIMARY KEY, name TEXT NOT NULL);
-- The last scan that finished: target, root, times, counts. address and
-- root are written when a scan starts, so a database of a first scan that
-- hasn't finished says what it is of.
CREATE TABLE IF NOT EXISTS scan (key TEXT PRIMARY KEY, value) WITHOUT ROWID;
-- The scan in progress, if any: when it started and its counts so far
-- (key/value), and the units it has still to walk.
CREATE TABLE IF NOT EXISTS progress (key TEXT PRIMARY KEY, value) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS pending (key TEXT PRIMARY KEY) WITHOUT ROWID;
"""

log = logging.getLogger("disk-tracker")


class ScanFailed(Exception):
    pass


def push_metrics(target, values):
    lines = "".join(f'gadget_disk_tracker_{k}{{target="{target}"}} {v}\n' for k, v in values.items())
    try:
        req = urllib.request.Request(f"{VM_URL}/api/v1/import/prometheus",
                                     data=lines.encode(), method="POST")
        urllib.request.urlopen(req, timeout=30).read()
    except Exception as e:
        log.warning("%s: push to VictoriaMetrics failed: %s", target, e)


def db_path(t):
    return SHIRE / f"{t['name']}.sqlite"


def key_of(p):
    return SEP + p.replace("/", SEP) if p else ""


def path_of(key):
    return key[1:].replace(SEP, "/")


def ssh_cmd(t):
    return ["ssh", "-F", "/dev/null", "-i", str(KEY_COPY),
            "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={KNOWN_HOSTS}",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "ConnectTimeout=30",
            "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=10",
            "-o", "Compression=yes", "-o", "LogLevel=ERROR", "-T",
            f"{t['user']}@{t['address']}", REMOTE_CMD]


class Walker:
    """A walker for one part of a scan: its stdin (write job lines, close at
    the end) and stdout (its answers). Over SSH as the target's user (`via =
    "ssh"`, the default), sent its source each time; or a walker server on
    the host (`via = "server"`, server/server.py), which runs its own copy as
    root and so can list private directories (#57)."""

    def __init__(self, t):
        job = json.dumps({"root": t["root"], "threads": t.get("threads", THREADS)}).encode() + b"\n"
        self.via = t.get("via", "ssh")
        if self.via == "ssh":
            src = WALKER.read_bytes()
            self.proc = subprocess.Popen(ssh_cmd(t), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            self.stdin, self.stdout = self.proc.stdin, self.proc.stdout
            self.stdin.write(f"{len(src)}\n".encode() + src + job)
        elif self.via == "server":
            host, port = t.get("server", f"{t['address']}:{SERVER_PORT}").rsplit(":", 1)
            self.sock = socket.create_connection((host, int(port)), timeout=30)
            self.stdout = self.sock.makefile("rb")
            greeting = self.stdout.readline(200).decode("ascii", "replace").split()
            ours = int(re.search(r"^PROTOCOL = (\d+)$", WALKER.read_text(), re.M).group(1))
            if len(greeting) != 3 or greeting[0] != "gadget-disk-walker":
                self.kill()
                raise ScanFailed(f"{host}:{port} is not a walker server: {' '.join(greeting)[:80]!r}")
            if int(greeting[1]) != ours:
                self.kill()
                raise ScanFailed(f"the walker server on {host} speaks protocol {greeting[1]}, "
                                 f"this tracker {ours}: rebuild it from this version")
            mac = hmac.new(bytes.fromhex(WALKER_KEY.read_text().strip()), greeting[2].encode(),
                           hashlib.sha256).hexdigest()
            self.sock.sendall(mac.encode() + b"\n" + job)
            self.sock.settimeout(None)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            self.stdin = SocketWriter(self.sock)
        else:
            raise ScanFailed(f"via = {self.via!r}: should be 'ssh' or 'server'")

    def wait(self):
        """The walker's exit code; over a server, which doesn't say, 0 once
        the connection has closed."""
        if self.via == "ssh":
            return self.proc.wait()
        self.kill()
        return 0

    def kill(self):
        if self.via == "ssh":
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()
        else:
            self.sock.close()


class SocketWriter:
    """The writing half of a connection, as a pipe: close() sends EOF."""

    def __init__(self, sock):
        self.sock, self.f = sock, sock.makefile("wb")

    def write(self, b):
        self.f.write(b)

    def flush(self):
        self.f.flush()

    def close(self):
        self.f.flush()
        self.sock.shutdown(socket.SHUT_WR)


def open_db(t):
    """The target's database, started over if it was of another host or
    directory."""
    path = db_path(t)
    for attempt in (1, 2):
        # Readable by everyone, for query.py on other hosts, and writable by
        # the service user and group only. Set before SQLite opens it: the
        # -wal and -shm files it creates take the database file's mode.
        path.touch()
        path.chmod(0o664)
        db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        db.executescript(SCHEMA + "PRAGMA synchronous=NORMAL; PRAGMA cache_size=-262144;")  # 256 MiB
        seen = dict(db.execute("SELECT key, value FROM scan WHERE key IN ('address', 'root')"))
        if not seen or seen == {"address": t["address"], "root": t["root"]} or attempt == 2:
            return db
        log.info("%s: database was of %s:%s; starting over", t["name"], seen.get("address"), seen.get("root"))
        db.close()
        for suffix in ("", "-wal", "-shm"):
            Path(f"{path}{suffix}").unlink(missing_ok=True)


def send(reader, pipe, new, where, args):
    """Feed the walker every known directory of the part (`where`), in key
    order, then the new ones the replies turn up (newest first, which keeps
    the queue short) until walk() puts None. Runs in its own thread, so
    walk() can read replies. reader is a read transaction opened before the
    part changed anything."""

    def put(line):
        pipe.write(line.encode() + b"\n")

    try:
        for key, i, c, m, x, names in reader.execute(
                # A directory that couldn't be listed is tried again every
                # scan, as if new: it may be readable now (the walker server).
                "SELECT key, iif(error IS NULL, ino, NULL), ctime, mtime, digest, names "
                "FROM dirs LEFT JOIN names USING (key) "
                f"WHERE {where} ORDER BY key", args):
            names = zlib.decompress(names).decode() if names else "[]"
            put(json.dumps([path_of(key), i, c, m, x], separators=(",", ":"))[:-1] + "," + names + "]")
            while not new.empty():
                put(json.dumps(new.get()))
        while True:
            if new.empty():
                pipe.flush()
            item = new.get()
            if item is None:
                break
            put(json.dumps(item))
        pipe.close()
    except (ConnectionError, ValueError):
        pass  # the walker died, or walk() gave up; walk() reports it
    finally:
        reader.execute("COMMIT")
        reader.close()


def delete_subtree(db, key):
    for table, col in (("dirs", "key"), ("names", "key"), ("usage", "dir"), ("links", "dir")):
        db.execute(f"DELETE FROM {table} WHERE {col} >= ? AND {col} < ?", (key, key + END))


def exists(db, key):
    return db.execute("SELECT 1 FROM dirs WHERE key = ?", (key,)).fetchone()


def apply(t, db, rec, new):
    """Apply one of the walker's answers (not an empty line) to db. New
    subdirectories go on the queue `new` for the walker; returns how many."""
    key = rec["p"] and key_of(rec["p"])
    if "gone" in rec:
        if not key:
            raise ScanFailed(f"{t['root']} is not a directory any more")
        delete_subtree(db, key)
        return 0
    if key and not exists(db, key[:key.rindex(SEP)]):
        return 0  # under a directory this scan found gone
    added = 0
    if "n" in rec:  # listed
        db.execute("UPDATE dirs SET ino = ?, uid = ?, gid = ?, mtime = ?, ctime = ?, error = ?, "
                   "digest = ? WHERE key = ?",
                   (rec["i"], rec["u"], rec["g"], rec["m"], rec["c"], rec.get("e"), rec["x"], key))
        if rec["n"]:
            db.execute("INSERT OR REPLACE INTO names VALUES (?, ?)",
                       (key, zlib.compress(json.dumps(rec["n"]).encode())))
        else:
            db.execute("DELETE FROM names WHERE key = ?", (key,))
        for d in rec["d"]:
            sub = key + SEP + d
            if not exists(db, sub):
                db.execute("INSERT INTO dirs (key) VALUES (?)", (sub,))
                new.put([path_of(sub)])
                added += 1
    else:  # unchanged, but its files add up differently
        db.execute("UPDATE dirs SET digest = ? WHERE key = ?", (rec["x"], key))
    db.execute("DELETE FROM usage WHERE dir = ?", (key,))
    db.executemany("INSERT INTO usage VALUES (?,?,?,?,?,?)", [(key, *f) for f in rec["f"]])
    db.execute("DELETE FROM links WHERE dir = ?", (key,))
    db.executemany("INSERT OR IGNORE INTO links (dir, ino, uid, gid, bytes, apparent_bytes) "
                   "VALUES (?,?,?,?,?,?)", [(key, *h) for h in rec["h"]])
    return added


def walk(t, db, unit, answered):
    """Open a transaction and run the walker over one part of the scan: the
    root alone (unit None), or a unit, the subtree under the directory with
    key `unit`. Its answers are applied to db as they arrive; the caller
    commits. answered[0] counts the answers, for the progress metric. A new
    directory has a dirs row with no inode (a unit found by the root's
    listing, say), which never matches, so the walker lists it."""
    if unit is None:
        where, args = "key = ''", ()
    else:
        where, args = "key >= ? AND key < ?", (unit, unit + END)
    reader = sqlite3.connect(f"file:{db_path(t)}?mode=ro", uri=True,
                             isolation_level=None, check_same_thread=False)
    reader.execute("BEGIN")
    expected = reader.execute(f"SELECT count(*) FROM dirs WHERE {where}", args).fetchone()[0]  # the snapshot starts here
    db.execute("BEGIN IMMEDIATE")
    new = queue.LifoQueue()
    # The root's subdirectories are units of their own, walked later: what its
    # listing turns up goes nowhere.
    found = new if unit is not None else queue.Queue()
    if not expected and unit is None:
        db.execute("INSERT INTO dirs (key) VALUES ('')")
        new.put([""])
        expected = 1

    try:
        proc = Walker(t)
    except (OSError, ValueError, ScanFailed) as e:
        reader.close()
        if isinstance(e, ScanFailed):
            raise
        raise ScanFailed(f"cannot start the walker (via {t.get('via', 'ssh')}): {e}") from e
    sender = threading.Thread(target=send, args=(reader, proc.stdin, new, where, args), daemon=True)
    sender.start()
    end, replies, changed, last_log = None, 0, 0, time.monotonic()
    try:
        for line in proc.stdout:
            if line == b"\n":  # unchanged
                replies += 1
            else:
                rec = json.loads(line)
                if "end" in rec:
                    end = rec["end"]
                    continue
                replies += 1
                changed += 1
                added = apply(t, db, rec, found)
                if found is new:
                    expected += added
            answered[0] += 1
            if replies == expected:
                new.put(None)  # every answer is in: let the walker finish
            if time.monotonic() - last_log > 600:
                log.info("%s: %s: %d of %d directories answered, %d changed",
                         t["name"], "/" + path_of(unit or ""), replies, expected, changed)
                last_log = time.monotonic()
        rc = proc.wait()
    finally:
        proc.kill()
        new.put(None)
        sender.join()
    if rc != 0 or end is None or replies != expected:
        raise ScanFailed(f"walker exited with {rc}, {replies} of {expected} directories of "
                         f"/{path_of(unit or '')} answered"
                         + ("" if end else ", without its end line")
                         + ("; see the walker server's log (a wrong key?)"
                            if proc.via == "server" and not replies else ""))
    return end


def in_order(db, sql, lo="", hi=None, chunk=BATCH):
    """The rows of `SELECT key, ... FROM dirs` with lo <= key < hi, in key
    order, read a chunk at a time so the caller can update dirs between them."""
    cond, args = "key >= ?", [lo]
    if hi is not None:
        cond, args = cond + " AND key < ?", args + [hi]
    while True:
        rows = db.execute(f"{sql} WHERE {cond} ORDER BY key LIMIT {chunk}", args).fetchall()
        if not rows:
            return
        yield from rows
        args[0] = rows[-1][0]
        cond = cond.replace("key >= ?", "key > ?")


def totals(db, unit=None):
    """Bring the derived data up to date with what the walk changed: which
    copy of each hard-linked file is counted, every directory's subtree
    totals, and owners. One pass over dirs and usage, both in key order; a
    stack of the open directories collects each one's subtree as the keys
    move past it. Only rows whose totals changed are written.

    With a unit, only its subtree, then the root's row: cheap enough to run
    after each unit, so readers see its totals while the scan goes on. A
    hard-linked file whose counted copy moves to or from another unit, and
    owners, wait for the pass over the whole tree at the end of the scan."""
    lo, hi = ("", None) if unit is None else (unit, unit + END)
    rng, args = ("", ()) if unit is None else (" AND dir >= ? AND dir < ?", (lo, hi))
    db.execute("UPDATE links SET counted = NOT counted WHERE counted != "
               "(dir = (SELECT min(dir) FROM links l WHERE l.ino = links.ino))"
               + ("" if unit is None else
                  " AND ino IN (SELECT ino FROM links WHERE dir >= ? AND dir < ?)"), args)
    linked = {}
    for d, uid, gid, nbytes, apparent in db.execute(
            "SELECT dir, uid, gid, bytes, apparent_bytes FROM links WHERE counted" + rng, args):
        linked.setdefault(d, []).append((uid, gid, 1, nbytes, apparent))
    usage = db.execute("SELECT dir, uid, gid, files, bytes, apparent_bytes FROM usage"
                       + (" WHERE dir >= ? AND dir < ?" if unit is not None else "")
                       + " ORDER BY dir, uid, gid", args)
    row = next(usage, None)
    owners, updates, stack = {}, [], []  # stack: [key, totals, stored totals]

    def add_owner(uid, gid, files, nbytes, apparent, tot):
        o = owners.setdefault((uid, gid), [0, 0, 0])
        o[0] += files
        o[1] += nbytes
        o[2] += apparent
        tot[0] += nbytes
        tot[1] += apparent
        tot[2] += files

    def close():
        key, tot, stored = stack.pop()
        if tot != stored:
            updates.append((*tot, key))
        if stack:
            ptot = stack[-1][1]
            for i in range(5):
                ptot[i] += tot[i]

    for key, error, *stored in in_order(
            db, "SELECT key, error, bytes, apparent_bytes, files, subdirs, unreadable FROM dirs", lo, hi):
        while stack and not key.startswith(stack[-1][0] + SEP):
            close()
        tot = [0, 0, 0, 1, 1 if error else 0]
        while row is not None and row[0] <= key:
            if row[0] == key:
                add_owner(*row[1:], tot)
            row = next(usage, None)
        for link in linked.pop(key, ()):
            add_owner(*link, tot)
        stack.append([key, tot, stored])
        if len(updates) >= BATCH:
            db.executemany("UPDATE dirs SET bytes = ?, apparent_bytes = ?, files = ?, subdirs = ?, "
                           "unreadable = ? WHERE key = ?", updates)
            updates.clear()
    root = stack[0][1] if stack else None
    while stack:
        close()
    db.executemany("UPDATE dirs SET bytes = ?, apparent_bytes = ?, files = ?, subdirs = ?, "
                   "unreadable = ? WHERE key = ?", updates)
    if unit is not None:
        root_totals(db)
        return root
    db.execute("DELETE FROM owners")
    db.executemany("INSERT INTO owners VALUES (?,?,?,?,?)", [(u, g, *v) for (u, g), v in owners.items()])
    return root


def units(db):
    """The keys of the directories directly under the root, each found by one
    index lookup past the previous one's subtree."""
    found = []
    row = db.execute("SELECT key FROM dirs WHERE key > '' ORDER BY key LIMIT 1").fetchone()
    while row:
        found.append(row[0])
        row = db.execute("SELECT key FROM dirs WHERE key >= ? ORDER BY key LIMIT 1",
                         (row[0] + END,)).fetchone()
    return found


def root_totals(db):
    """The root's row from what is directly in it and its units' rows."""
    error, = db.execute("SELECT error FROM dirs WHERE key = ''").fetchone()
    tot = [0, 0, 0, 1, 1 if error else 0]
    for nbytes, apparent, files in db.execute(
            "SELECT bytes, apparent_bytes, files FROM direct WHERE dir = ''"):
        tot[0] += nbytes
        tot[1] += apparent
        tot[2] += files
    for key in units(db):
        sub = db.execute("SELECT bytes, apparent_bytes, files, subdirs, unreadable FROM dirs "
                         "WHERE key = ?", (key,)).fetchone()
        for i in range(5):
            tot[i] += sub[i]
    db.execute("UPDATE dirs SET bytes = ?, apparent_bytes = ?, files = ?, subdirs = ?, "
               "unreadable = ? WHERE key = ''", tot)


def add_end(db, counts, end):
    """Add one part's end line to the scan's counts and names, in db."""
    for k, v in end.items():
        if k not in ("users", "groups", "seconds"):
            counts[k] = counts.get(k, 0) + v
    db.executemany("INSERT OR REPLACE INTO users VALUES (?,?)", [(int(k), v) for k, v in end["users"].items()])
    db.executemany("INSERT OR REPLACE INTO groups VALUES (?,?)", [(int(k), v) for k, v in end["groups"].items()])
    db.execute("INSERT OR REPLACE INTO progress VALUES ('counts', ?)", (json.dumps(counts),))


def commit(db):
    db.execute("COMMIT")
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def scan(t):
    name = t["name"]
    db = open_db(t)
    progress = dict(db.execute("SELECT key, value FROM progress"))
    started = progress.get("started", time.time())
    counts = json.loads(progress.get("counts", "{}"))
    answered = [counts.get("answered", 0)]
    push_metrics(name, {"scan_running": 1, "scan_elapsed_seconds": round(time.time() - started),
                        "scan_dirs_answered": answered[0]})

    # How long the scan has run so far and how many directories it has
    # done, so a first scan, which can take days, shows progress and its
    # rate, and each scan leaves a ramp whose top is its duration.
    done = threading.Event()

    def report():
        while not done.wait(PROGRESS_S):
            push_metrics(name, {"scan_elapsed_seconds": round(time.time() - started),
                                "scan_dirs_answered": answered[0]})

    threading.Thread(target=report, daemon=True).start()
    try:
        if progress:
            log.info("%s: carrying on with the scan of %s:%s started %s, %d units to go", name,
                     t["address"], t["root"], time.strftime("%F %T", time.localtime(started)),
                     db.execute("SELECT count(*) FROM pending").fetchone()[0])
        else:
            log.info("%s: scanning %s:%s", name, t["address"], t["root"])
            end = walk(t, db, None, answered)
            db.execute("INSERT INTO progress VALUES ('started', ?)", (started,))
            db.executemany("INSERT OR REPLACE INTO scan VALUES (?, ?)",
                           [("address", t["address"]), ("root", t["root"])])
            db.executemany("INSERT INTO pending VALUES (?)", [(k,) for k in units(db)])
            add_end(db, counts, end)
            root_totals(db)
            commit(db)
        for unit, in db.execute("SELECT key FROM pending ORDER BY key").fetchall():
            t0 = time.time()
            end = walk(t, db, unit, answered)
            totals(db, unit)
            counts["answered"] = answered[0]
            add_end(db, counts, end)
            db.execute("DELETE FROM pending WHERE key = ?", (unit,))
            commit(db)
            log.info("%s: /%s done in %.0fs: %s", name, path_of(unit), time.time() - t0,
                     {k: v for k, v in end.items() if k not in ("users", "groups")})
        walked = time.time()
        log.info("%s: walk done in %.0fs: %s", name, walked - started, counts)
        db.execute("BEGIN IMMEDIATE")
        nbytes, _, nfiles, ndirs, unreadable = totals(db)
        info = {"target": name, "address": t["address"], "root": t["root"],
                "started": int(started), "walk_seconds": round(walked - started),
                "totals_seconds": round(time.time() - walked), "finished": int(time.time()),
                **{f"walk_{k}": v for k, v in counts.items() if k != "answered"}}
        db.execute("DELETE FROM scan")
        db.executemany("INSERT INTO scan VALUES (?, ?)", info.items())
        db.execute("DELETE FROM progress")
        commit(db)
    finally:
        done.set()
        if db.in_transaction:
            db.execute("ROLLBACK")
        db.close()
    duration = time.time() - started
    log.info("%s: done in %.0fs (totals %.0fs, %.0f MB): %.3f TB in %d files, %d directories",
             name, duration, time.time() - walked, db_path(t).stat().st_size / 1e6,
             nbytes / 1e12, nfiles, ndirs)
    push_metrics(name, {
        "scan_running": 0, "scan_success": 1,
        "last_success_timestamp_seconds": int(time.time()),
        "scan_seconds": round(duration), "scan_elapsed_seconds": round(duration),
        "scan_dirs_answered": answered[0],
        "walk_seconds": round(walked - started),
        "dirs": ndirs, "dirs_listed": counts["listed"], "dirs_changed": counts["changed"],
        "files": nfiles, "bytes": nbytes,
        "unreadable_dirs": unreadable, "stat_errors": counts["stat_errors"],
    })


def last_started(t):
    """When the last scan that finished started; 0 if there is none, if it
    was of another host or directory, or if a scan is under way (it carries
    on at once)."""
    try:
        db = sqlite3.connect(f"file:{db_path(t)}?mode=ro", uri=True)
        try:
            scan = dict(db.execute("SELECT key, value FROM scan"))
            try:
                if db.execute("SELECT 1 FROM progress").fetchone():
                    return 0
            except sqlite3.OperationalError:
                pass  # a database from before scans were done in parts
        finally:
            db.close()
    except Exception:
        return 0
    if (scan.get("address"), scan.get("root")) != (t["address"], t["root"]):
        return 0
    return scan.get("started", 0)


def install_key():
    """Copy the key off NFS once, as the collector does."""
    while True:
        try:
            data = KEY_SRC.read_bytes()
            break
        except OSError as e:
            log.error("cannot read SSH key %s (%s); retrying in 60s", KEY_SRC, e)
            time.sleep(60)
    fd = os.open(KEY_COPY, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def install_query():
    """Put query.py next to the databases, for people on other hosts. Written
    to a temporary file and renamed, so a copy someone is running isn't
    changed under them."""
    tmp = SHIRE / ".query.py.new"
    tmp.write_bytes(QUERY.read_bytes())
    tmp.chmod(0o775)
    tmp.replace(SHIRE / "query.py")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stdout)
    targets = tomllib.loads(CONFIG_FILE.read_text())["target"]
    log.info("targets: %s", ", ".join(f"{t['name']} ({t['address']}:{t['root']})" for t in targets))
    install_key()
    os.umask(0o002)
    SHIRE.chmod(0o775)
    install_query()
    # One tracker at a time per directory: a second one (a one-off container
    # left running across a deploy, say) would write the same databases.
    lock = open(SHIRE / ".lock", "a")
    while True:
        try:
            fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            log.warning("another tracker holds %s; waiting", SHIRE / ".lock")
            time.sleep(TICK_S)
    retry_at = {}
    while True:
        for t in targets:
            due = last_started(t) + t.get("interval_hours", 24) * 3600
            if time.time() < max(due, retry_at.get(t["name"], 0)):
                continue
            try:
                scan(t)
            except Exception as e:
                log.exception("%s: scan failed: %s; retrying in %ds", t["name"], e, RETRY_S)
                retry_at[t["name"]] = time.time() + RETRY_S
                push_metrics(t["name"], {"scan_running": 0, "scan_success": 0})
        time.sleep(TICK_S)


if __name__ == "__main__":
    main()
