"""disk-tracker: who uses the space on the big shared disks, and where.

For each target in config/disk_tracker.toml (a host and a directory on it),
about once a day: log in over SSH as the collector does, run the walker
(walker.py, sent over stdin) at low CPU and I/O priority, and turn its output
into a SQLite database that answers, in seconds:

  - how much is under a directory (dirs.bytes, one row);
  - how much each user/group owns (owners, a small table);
  - how much each user/group owns under a directory (usage, one range scan).

Scans are incremental. The tracker keeps what the walker last saw in a
state database (.<name>.state.sqlite) and sends the walker every directory
it knows, with its inode, ctime and mtime. The walker stats each one and
lists only those that changed (an entry added, removed or renamed changes
the directory's ctime) or are new; an unchanged directory's files are taken
from the state. The answers go to a walk database, are folded into the state
in one transaction, and a fresh query database is built from the state and
renamed over <name>.sqlite. Building it whole each time lets directory ids
follow a depth-first order in which every subtree is one contiguous id
range. README.md, "Disk tracker", has the schema.

What this misses: a file that grows or shrinks in place leaves its
directory alone, so it keeps its old size until something in that directory
is created, removed or renamed.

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
import time
import threading
import tomllib
import urllib.request
from pathlib import Path

SRV = Path("/srv")
CONFIG_FILE = SRV / "config" / "disk_tracker.toml"
KNOWN_HOSTS = SRV / "config" / "known_hosts"
WALKER = SRV / "disk_tracker" / "walker.py"
SHIRE = SRV / "shire"
KEY_SRC = Path("/run/secrets/ssh-key")
KEY_COPY = Path("/dev/shm/gadget-ssh-key")
VM_URL = os.environ["GADGET_VM_URL"]

RETRY_S = 3600          # after a failed scan
TICK_S = 300            # how often the loop looks for a due scan
SEP = "\x01"            # path separator in sort keys: sorts before any name byte
BATCH = 10_000
NS = 10**9              # the walker's times are in nanoseconds

# The collector's agent bootstrap (collector/ssh_checks.py): leave the NFS home
# directory at once, run isolated, read the source from stdin. Low CPU and I/O
# priority: the target is a file server with users on it.
BOOTSTRAP = (
    "import sys;n=int(sys.stdin.buffer.readline());"
    "exec(compile(sys.stdin.buffer.read(n),'disk-tracker-walker','exec'))"
)
REMOTE_CMD = ("cd / && exec nice -n 19 ionice -c 2 -n 7 "
              f"/usr/bin/python3 -I -u -c {shlex.quote(BOOTSTRAP)}")

SCHEMA = """
CREATE TABLE dirs (
    id INTEGER PRIMARY KEY,   -- depth-first order: the subtree is id..last
    parent INTEGER,           -- NULL for the root
    last INTEGER NOT NULL,
    name TEXT NOT NULL,       -- '' for the root; bytes that aren't UTF-8 as \\xNN, \\ as \\\\
    uid INTEGER NOT NULL, gid INTEGER NOT NULL, ino INTEGER NOT NULL,
    mtime INTEGER NOT NULL, ctime INTEGER NOT NULL,
    error TEXT,               -- e.g. 'EACCES': not listed, contents not counted
    -- the whole subtree, this directory included:
    bytes INTEGER NOT NULL,           -- allocated (st_blocks * 512, as du)
    apparent_bytes INTEGER NOT NULL,  -- st_size
    files INTEGER NOT NULL,
    subdirs INTEGER NOT NULL,         -- directories, this one included
    unreadable INTEGER NOT NULL       -- directories with an error
);
-- What is directly in a directory (its files and its own blocks), by owner.
CREATE TABLE usage (
    dir INTEGER NOT NULL, uid INTEGER NOT NULL, gid INTEGER NOT NULL,
    files INTEGER NOT NULL, bytes INTEGER NOT NULL, apparent_bytes INTEGER NOT NULL,
    PRIMARY KEY (dir, uid, gid)
) WITHOUT ROWID;
-- usage summed over the whole tree.
CREATE TABLE owners (
    uid INTEGER NOT NULL, gid INTEGER NOT NULL,
    files INTEGER NOT NULL, bytes INTEGER NOT NULL, apparent_bytes INTEGER NOT NULL,
    PRIMARY KEY (uid, gid)
) WITHOUT ROWID;
CREATE TABLE users (uid INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE groups (gid INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE scan (key TEXT PRIMARY KEY, value) WITHOUT ROWID;
"""

# What the walker last saw, kept from scan to scan and updated in place. dirs
# is keyed by the path with SEP for "/", so it is stored in depth-first order
# and a subtree is one key range; f is the walker's "f" (files directly in it
# by owner, JSON). links holds the files with several hard links, each in
# every directory it appears in; build() counts each once.
STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS dirs (
    key TEXT PRIMARY KEY, u, g, i, m, c, e, f TEXT  -- m, c in nanoseconds
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS links (
    key TEXT NOT NULL, ino INTEGER NOT NULL, uid, gid, bytes, apparent,
    PRIMARY KEY (key, ino)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS users (uid INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS groups (gid INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS target (key TEXT PRIMARY KEY, value) WITHOUT ROWID;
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


def connect(path, journal=False):
    db = sqlite3.connect(path, isolation_level=None)
    # One writer. Work files are thrown away if anything goes wrong; the state
    # keeps its rollback journal, so a scan killed while updating it leaves it
    # as it was.
    db.executescript(("" if journal else "PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;")
                     + "PRAGMA cache_size=-262144;")  # 256 MiB
    return db


def ssh_cmd(t):
    return ["ssh", "-F", "/dev/null", "-i", str(KEY_COPY),
            "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={KNOWN_HOSTS}",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "ConnectTimeout=30",
            "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=10",
            "-o", "Compression=yes", "-o", "LogLevel=ERROR", "-T",
            f"{t['user']}@{t['address']}", REMOTE_CMD]


def open_state(t):
    """The target's state, emptied if it was of another host or directory."""
    path = SHIRE / f".{t['name']}.state.sqlite"
    db = connect(path, journal=True)
    db.executescript(STATE_SCHEMA)
    seen = dict(db.execute("SELECT key, value FROM target"))
    if seen and seen != {"address": t["address"], "root": t["root"]}:
        log.info("%s: state was of %s:%s; starting over", t["name"], seen.get("address"), seen.get("root"))
        db.close()
        path.unlink()
        db = connect(path, journal=True)
        db.executescript(STATE_SCHEMA)
    return db, path


def send(state_path, pipe, new):
    """Feed the walker every known directory, in path order, then the new ones
    the replies turn up (newest first, which keeps the queue short) until
    walk() puts None. Runs in its own thread, so walk() can read replies."""
    db = sqlite3.connect(f"file:{state_path}?mode=ro", uri=True)

    def put(item):
        pipe.write((json.dumps(item, separators=(",", ":")) + "\n").encode())

    try:
        for key, i, c, m in db.execute("SELECT key, i, c, m FROM dirs"):
            put([key.replace(SEP, "/"), i, c, m])
            while not new.empty():
                put(new.get())
        while True:
            if new.empty():
                pipe.flush()
            item = new.get()
            if item is None:
                break
            put(item)
        pipe.close()
    except (BrokenPipeError, ValueError):
        pass  # the walker died, or walk() gave up; walk() reports it
    finally:
        db.close()


def walk(t, state, state_path, walk_path):
    """Run the walker over the directories in the state. What changed goes to
    the walk database (attached as w): directories listed afresh, and the
    ones that are gone. The state itself is only read here."""
    state.execute(f"ATTACH '{walk_path}' AS w")
    state.executescript(
        "PRAGMA w.journal_mode=OFF; PRAGMA w.synchronous=OFF;"
        "CREATE TABLE w.dirs (key TEXT PRIMARY KEY, u, g, i, m, c, e, f TEXT) WITHOUT ROWID;"
        "CREATE TABLE w.links (key, ino, uid, gid, bytes, apparent);"
        "CREATE TABLE w.gone (key TEXT PRIMARY KEY) WITHOUT ROWID;")
    expected = state.execute("SELECT count(*) FROM dirs").fetchone()[0]
    new = queue.LifoQueue()
    if not expected:
        new.put([""])
        expected = 1
    src = WALKER.read_bytes()
    job = json.dumps({"root": t["root"], "threads": t.get("threads", 16)})
    proc = subprocess.Popen(ssh_cmd(t), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    proc.stdin.write(f"{len(src)}\n".encode() + src + job.encode() + b"\n")
    sender = threading.Thread(target=send, args=(state_path, proc.stdin, new), daemon=True)
    sender.start()
    end, replies, listed, last_log = None, 0, 0, time.monotonic()
    try:
        state.execute("BEGIN")
        for line in proc.stdout:
            if line == b"\n":  # unchanged
                replies += 1
            else:
                rec = json.loads(line)
                if "end" in rec:
                    end = rec["end"]
                    continue
                replies += 1
                key = rec["p"].replace("/", SEP)
                if "gone" in rec:
                    if not key:
                        raise ScanFailed(f"{t['root']} is not a directory any more")
                    state.execute("INSERT OR IGNORE INTO w.gone VALUES (?)", (key,))
                else:
                    listed += 1
                    state.execute("INSERT OR REPLACE INTO w.dirs VALUES (?,?,?,?,?,?,?,?)",
                                  (key, rec["u"], rec["g"], rec["i"], rec["m"], rec["c"], rec.get("e"),
                                   json.dumps(rec["f"], separators=(",", ":"))))
                    state.executemany("INSERT INTO w.links VALUES (?,?,?,?,?,?)",
                                      [(key, *h) for h in rec["h"]])
                    # Only a directory that changed can have new subdirectories.
                    for d in rec["d"]:
                        sub = f"{key}{SEP}{d}" if key else d
                        if not state.execute("SELECT 1 FROM dirs WHERE key = ?", (sub,)).fetchone():
                            new.put([sub.replace(SEP, "/")])
                            expected += 1
                    if listed % BATCH == 0:
                        state.execute("COMMIT")
                        state.execute("BEGIN")
            if replies == expected:
                new.put(None)  # every answer is in: let the walker finish
            if time.monotonic() - last_log > 600:
                log.info("%s: %d of %d directories answered, %d listed",
                         t["name"], replies, expected, listed)
                last_log = time.monotonic()
        state.execute("COMMIT")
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


def apply(t, state, end):
    """Fold the walk into the state, in one transaction: replace the
    directories that were listed, drop the gone ones with everything under
    them."""
    state.execute("BEGIN")
    state.execute("DELETE FROM links WHERE key IN (SELECT key FROM w.dirs)")
    state.execute("INSERT OR REPLACE INTO dirs SELECT * FROM w.dirs")
    state.execute("INSERT OR IGNORE INTO links SELECT * FROM w.links")
    # Under key, every key runs from key+SEP up to (not including) key+"\x02".
    for (key,) in state.execute("SELECT key FROM w.gone").fetchall():
        for table in ("dirs", "links"):
            state.execute(f"DELETE FROM {table} WHERE key = ? OR (key >= ? AND key < ?)",
                          (key, key + SEP, key + "\x02"))
    state.executemany("INSERT OR REPLACE INTO users VALUES (?,?)",
                      [(int(k), v) for k, v in end["users"].items()])
    state.executemany("INSERT OR REPLACE INTO groups VALUES (?,?)",
                      [(int(k), v) for k, v in end["groups"].items()])
    state.executemany("INSERT OR REPLACE INTO target VALUES (?,?)",
                      [("address", t["address"]), ("root", t["root"])])
    state.execute("COMMIT")
    state.execute("DETACH w")


def build(t, state, db):
    """The state -> the query schema, in one pass over the sorted paths.

    Sorted with SEP for "/", a directory comes right before everything under
    it, so numbering in that order makes each subtree one id range. A stack
    of the open directories gives each one its parent and, once the paths
    move past it, its last id and its subtree totals."""
    db.executescript(SCHEMA)
    # A file with several hard links counts once, in the directory that sorts
    # first (SQLite takes the other columns from the min() row).
    links = {}
    for key, uid, gid, nbytes, apparent in state.execute(
            "SELECT min(key), uid, gid, bytes, apparent FROM links GROUP BY ino"):
        links.setdefault(key, []).append([uid, gid, 1, nbytes, apparent])
    owners = {}
    stack = []      # [id, key, rec, totals]; totals as the last five dirs columns
    next_id = 1
    dir_rows, usage_rows = [], []

    def close(node):
        nid, _, rec, tot = node
        dir_rows.append((nid, rec["parent"], next_id - 1, rec["name"], rec["u"], rec["g"],
                         rec["i"], rec["m"] // NS, rec["c"] // NS, rec["e"], *tot))
        if stack:
            ptot = stack[-1][3]
            for i in range(5):
                ptot[i] += tot[i]

    def flush():
        db.executemany("INSERT INTO dirs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", dir_rows)
        db.executemany("INSERT INTO usage VALUES (?,?,?,?,?,?)", usage_rows)
        dir_rows.clear()
        usage_rows.clear()

    db.execute("BEGIN")
    for key, u, g, i, m, c, e, f in state.execute("SELECT * FROM dirs"):
        while stack and not (stack[-1][1] == "" or key.startswith(stack[-1][1] + SEP)):
            close(stack.pop())
        rec = {"u": u, "g": g, "i": i, "m": m, "c": c, "e": e, "f": json.loads(f)}
        if stack:
            top = stack[-1][1]
            rec["parent"] = stack[-1][0]
            rec["name"] = (key[len(top) + 1:] if top else key).replace(SEP, "/")
        else:
            rec["parent"], rec["name"] = None, ""
        merged = {}
        for uid, gid, files, nbytes, apparent in rec["f"] + links.pop(key, []):
            m = merged.setdefault((uid, gid), [0, 0, 0])
            m[0] += files
            m[1] += nbytes
            m[2] += apparent
        tot = [0, 0, 0, 1, 1 if e else 0]
        for (uid, gid), (files, nbytes, apparent) in merged.items():
            usage_rows.append((next_id, uid, gid, files, nbytes, apparent))
            o = owners.setdefault((uid, gid), [0, 0, 0])
            o[0] += files
            o[1] += nbytes
            o[2] += apparent
            tot[0] += nbytes
            tot[1] += apparent
            tot[2] += files
        stack.append([next_id, key, rec, tot])
        next_id += 1
        if len(usage_rows) >= BATCH:
            flush()
    while stack:
        close(stack.pop())
    flush()
    if links:
        log.warning("%s: hard links in %d directories that have no line", t["name"], len(links))
    db.executemany("INSERT INTO owners VALUES (?,?,?,?,?)",
                   [(u, g, *v) for (u, g), v in owners.items()])
    uids, gids = {u for u, _ in owners}, {g for _, g in owners}
    db.executemany("INSERT INTO users VALUES (?,?)",
                   [r for r in state.execute("SELECT * FROM users") if r[0] in uids])
    db.executemany("INSERT INTO groups VALUES (?,?)",
                   [r for r in state.execute("SELECT * FROM groups") if r[0] in gids])
    db.execute("COMMIT")
    db.execute("CREATE INDEX dirs_parent_name ON dirs (parent, name)")
    db.execute("ANALYZE")
    return next_id - 1


def scan(t):
    name = t["name"]
    walk_path, new_path = SHIRE / f".{name}.walk.sqlite", SHIRE / f".{name}.new.sqlite"
    for p in (walk_path, new_path):
        p.unlink(missing_ok=True)
    started = time.time()
    push_metrics(name, {"scan_running": 1})
    log.info("%s: scanning %s:%s", name, t["address"], t["root"])
    state, state_path = open_state(t)
    try:
        try:
            end = walk(t, state, state_path, walk_path)
            walked = time.time()
            log.info("%s: walk done in %.0fs: %s", name, walked - started,
                     {k: v for k, v in end.items() if k not in ("users", "groups")})
            apply(t, state, end)
        finally:
            walk_path.unlink(missing_ok=True)
        applied = time.time()
        db = connect(new_path)
        try:
            ndirs = build(t, state, db)
            nbytes, nfiles, unreadable = db.execute(
                "SELECT bytes, files, unreadable FROM dirs WHERE id = 1").fetchone()
            info = {"target": name, "address": t["address"], "root": t["root"],
                    "started": int(started), "walk_seconds": round(walked - started),
                    "apply_seconds": round(applied - walked),
                    "build_seconds": round(time.time() - applied), "finished": int(time.time()),
                    **{f"walk_{k}": v for k, v in end.items() if k not in ("users", "groups", "seconds")}}
            db.executemany("INSERT INTO scan VALUES (?, ?)", info.items())
        finally:
            db.close()
    finally:
        state.close()
    final = SHIRE / f"{name}.sqlite"
    os.replace(new_path, final)
    log.info("%s: applied in %.0fs, built %d directories in %.0fs (%.0f MB)", name,
             applied - walked, ndirs, time.time() - applied, final.stat().st_size / 1e6)
    duration = time.time() - started
    log.info("%s: done in %.0fs: %.3f TB in %d files", name, duration, nbytes / 1e12, nfiles)
    push_metrics(name, {
        "scan_running": 0, "scan_success": 1,
        "last_success_timestamp_seconds": int(time.time()),
        "scan_seconds": round(duration), "walk_seconds": round(walked - started),
        "dirs": ndirs, "dirs_listed": end["listed"], "files": nfiles, "bytes": nbytes,
        "unreadable_dirs": unreadable, "stat_errors": end["stat_errors"],
    })


def last_started(t):
    """When the scan in this target's current database started; 0 if there is
    none, or if it was of another host or directory."""
    try:
        db = sqlite3.connect(f"file:{SHIRE / (t['name'] + '.sqlite')}?mode=ro&immutable=1", uri=True)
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


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stdout)
    targets = tomllib.loads(CONFIG_FILE.read_text())["target"]
    log.info("targets: %s", ", ".join(f"{t['name']} ({t['address']}:{t['root']})" for t in targets))
    install_key()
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
