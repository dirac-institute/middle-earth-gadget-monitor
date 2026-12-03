"""disk-tracker: who uses the space on the big shared disks, and where.

For each target in config/disk_tracker.toml (a host and a directory on it),
about once a day: log in over SSH as the collector does, run the walker
(walker.py, sent over stdin) at low CPU and I/O priority, and keep a SQLite
database, <name>.sqlite, that answers in well under a second:

  - how much is under a directory (its dirs row);
  - how much each user/group owns (owners, a small table);
  - how much each user/group owns under a directory (usage, one key range).

One database, one schema, updated in place. A scan is one transaction: the
walker's answers are applied as they arrive, the totals are brought up to
date at the end, it commits, and the WAL is checkpointed into the database
file. The database is in WAL mode, so the thread that feeds the walker reads
the directories, from a second connection, as they were before the scan,
while the scan changes them. A scan that fails or is killed leaves nothing
behind.

The database file is meant to be read from any host that mounts shire, with
query.py, which is copied next to it at startup. Those readers open it
immutable: they ignore the WAL and take no locks (NFS), so they see the
database file as the last checkpoint left it, that is the last finished
scan. The file is 664, so they can't write to it.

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

import json
import logging
import os
import queue
import shlex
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
VM_URL = os.environ["GADGET_VM_URL"]

QUERY = SRV / "disk_tracker" / "query.py"
RETRY_S = 3600          # after a failed scan
TICK_S = 300            # how often the loop looks for a due scan
PROGRESS_S = 300        # how often a running scan pushes its elapsed time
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
-- The last scan that finished: target, root, times, counts.
CREATE TABLE IF NOT EXISTS scan (key TEXT PRIMARY KEY, value) WITHOUT ROWID;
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


def send(reader, pipe, new):
    """Feed the walker every known directory, in key order, then the new ones
    the replies turn up (newest first, which keeps the queue short) until
    walk() puts None. Runs in its own thread, so walk() can read replies.
    reader is a read transaction opened before the scan changed anything."""

    def put(line):
        pipe.write(line.encode() + b"\n")

    try:
        for key, i, c, m, x, names in reader.execute(
                "SELECT key, ino, ctime, mtime, digest, names FROM dirs LEFT JOIN names USING (key)"):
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
    except (BrokenPipeError, ValueError):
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


def walk(t, db):
    """Run the walker over every known directory and apply its answers to db,
    inside the scan's transaction, as they arrive."""
    reader = sqlite3.connect(f"file:{db_path(t)}?mode=ro", uri=True,
                             isolation_level=None, check_same_thread=False)
    reader.execute("BEGIN")
    expected = reader.execute("SELECT count(*) FROM dirs").fetchone()[0]  # the snapshot starts here
    db.execute("BEGIN IMMEDIATE")
    new = queue.LifoQueue()
    if not expected:
        db.execute("INSERT INTO dirs (key) VALUES ('')")
        new.put([""])
        expected = 1

    src = WALKER.read_bytes()
    job = json.dumps({"root": t["root"], "threads": t.get("threads", 16)})
    proc = subprocess.Popen(ssh_cmd(t), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    proc.stdin.write(f"{len(src)}\n".encode() + src + job.encode() + b"\n")
    sender = threading.Thread(target=send, args=(reader, proc.stdin, new), daemon=True)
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
                expected += apply(t, db, rec, new)
            if replies == expected:
                new.put(None)  # every answer is in: let the walker finish
            if time.monotonic() - last_log > 600:
                log.info("%s: %d of %d directories answered, %d changed",
                         t["name"], replies, expected, changed)
                last_log = time.monotonic()
        rc = proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        new.put(None)
        sender.join()
    if rc != 0 or end is None or replies != expected:
        raise ScanFailed(f"walker exited with {rc}, {replies} of {expected} directories answered"
                         + ("" if end else ", without its end line"))
    return end


def in_order(db, sql, chunk=BATCH):
    """The rows of `SELECT key, ... FROM dirs`, in key order, read a chunk at
    a time so the caller can update dirs between them."""
    last = None
    while True:
        rows = db.execute(f"{sql} WHERE key > ? ORDER BY key LIMIT {chunk}" if last is not None
                          else f"{sql} ORDER BY key LIMIT {chunk}", () if last is None else (last,)).fetchall()
        if not rows:
            return
        yield from rows
        last = rows[-1][0]


def totals(db):
    """Bring the derived data up to date with what the walk changed: which
    copy of each hard-linked file is counted, every directory's subtree
    totals, and owners. One pass over dirs and usage, both in key order; a
    stack of the open directories collects each one's subtree as the keys
    move past it. Only rows whose totals changed are written."""
    db.execute("UPDATE links SET counted = NOT counted WHERE counted != "
               "(dir = (SELECT min(dir) FROM links l WHERE l.ino = links.ino))")
    linked = {}
    for d, uid, gid, nbytes, apparent in db.execute(
            "SELECT dir, uid, gid, bytes, apparent_bytes FROM links WHERE counted"):
        linked.setdefault(d, []).append((uid, gid, 1, nbytes, apparent))
    usage = db.execute("SELECT dir, uid, gid, files, bytes, apparent_bytes FROM usage")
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
            db, "SELECT key, error, bytes, apparent_bytes, files, subdirs, unreadable FROM dirs"):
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
    db.execute("DELETE FROM owners")
    db.executemany("INSERT INTO owners VALUES (?,?,?,?,?)", [(u, g, *v) for (u, g), v in owners.items()])
    return root


def scan(t):
    name = t["name"]
    started = time.time()
    push_metrics(name, {"scan_running": 1, "scan_elapsed_seconds": 0})
    log.info("%s: scanning %s:%s", name, t["address"], t["root"])

    # How long the scan has run so far, so a first scan, which can take
    # hours, shows progress, and each scan leaves a ramp whose top is its
    # duration.
    done = threading.Event()

    def progress():
        while not done.wait(PROGRESS_S):
            push_metrics(name, {"scan_elapsed_seconds": round(time.time() - started)})

    threading.Thread(target=progress, daemon=True).start()
    db = open_db(t)
    try:
        end = walk(t, db)
        walked = time.time()
        log.info("%s: walk done in %.0fs: %s", name, walked - started,
                 {k: v for k, v in end.items() if k not in ("users", "groups")})
        nbytes, _, nfiles, ndirs, unreadable = totals(db)
        db.executemany("INSERT OR REPLACE INTO users VALUES (?,?)",
                       [(int(k), v) for k, v in end["users"].items()])
        db.executemany("INSERT OR REPLACE INTO groups VALUES (?,?)",
                       [(int(k), v) for k, v in end["groups"].items()])
        info = {"target": name, "address": t["address"], "root": t["root"],
                "started": int(started), "walk_seconds": round(walked - started),
                "totals_seconds": round(time.time() - walked), "finished": int(time.time()),
                **{f"walk_{k}": v for k, v in end.items() if k not in ("users", "groups", "seconds")}}
        db.execute("DELETE FROM scan")
        db.executemany("INSERT INTO scan VALUES (?, ?)", info.items())
        db.execute("COMMIT")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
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
        "walk_seconds": round(walked - started),
        "dirs": ndirs, "dirs_listed": end["listed"], "dirs_changed": end["changed"],
        "files": nfiles, "bytes": nbytes,
        "unreadable_dirs": unreadable, "stat_errors": end["stat_errors"],
    })


def last_started(t):
    """When the last scan that finished started; 0 if there is none, or if
    it was of another host or directory."""
    try:
        db = sqlite3.connect(f"file:{db_path(t)}?mode=ro", uri=True)
        try:
            scan = dict(db.execute("SELECT key, value FROM scan"))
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
