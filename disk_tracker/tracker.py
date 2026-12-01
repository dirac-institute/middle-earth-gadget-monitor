"""disk-tracker: who uses the space on the big shared disks, and where.

For each target in config/disk_tracker.toml (a host and a directory on it),
about once a day: log in over SSH as the collector does, run the walker
(walker.py, sent over stdin) at low CPU and I/O priority, and turn its output
into a SQLite database that answers, in seconds:

  - how much is under a directory (dirs.bytes, one row);
  - how much each user/group owns (owners, a small table);
  - how much each user/group owns under a directory (usage, one range scan).

Every scan builds a new database and swaps it in. The walker has to lstat
every file every time anyway (a file that grows doesn't change its
directory's mtime, and the faster ways to find changed inodes need root or a
watcher that runs all the time), so rebuilding costs little beyond the scan,
and it lets directory ids follow a depth-first order in which every subtree
is one contiguous id range. README.md, "Disk tracker", has the schema.

The database is built in /srv/work (${GADGET_LOCAL_DIR}/disk-tracker, local
disk), kept there for fast queries, and copied to /srv/shire
(${GADGET_SHIRE_DIR}/disk-tracker). Each scan's outcome goes to
VictoriaMetrics as gadget_disk_tracker_*.
"""

import json
import logging
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
import urllib.request
from pathlib import Path

SRV = Path("/srv")
CONFIG_FILE = SRV / "config" / "disk_tracker.toml"
KNOWN_HOSTS = SRV / "config" / "known_hosts"
WALKER = SRV / "disk_tracker" / "walker.py"
WORK = SRV / "work"
SHIRE = SRV / "shire"
KEY_SRC = Path("/run/secrets/ssh-key")
KEY_COPY = Path("/dev/shm/gadget-ssh-key")
VM_URL = os.environ["GADGET_VM_URL"]

RETRY_S = 3600          # after a failed scan
TICK_S = 300            # how often the loop looks for a due scan
SEP = "\x01"            # path separator in sort keys: sorts before any name byte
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

SCHEMA = """
CREATE TABLE dirs (
    id INTEGER PRIMARY KEY,   -- depth-first order: the subtree is id..last
    parent INTEGER,           -- NULL for the root
    last INTEGER NOT NULL,
    name TEXT NOT NULL,       -- '' for the root; bytes that aren't UTF-8 as \\xNN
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


def connect(path):
    db = sqlite3.connect(path, isolation_level=None)
    # One writer, and the file is thrown away if anything goes wrong.
    db.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;"
                     "PRAGMA cache_size=-262144;")  # 256 MiB
    return db


def ssh_cmd(t):
    return ["ssh", "-F", "/dev/null", "-i", str(KEY_COPY),
            "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={KNOWN_HOSTS}",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "ConnectTimeout=30",
            "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=10",
            "-o", "Compression=yes", "-o", "LogLevel=ERROR", "-T",
            f"{t['user']}@{t['address']}", REMOTE_CMD]


def walk(t, raw):
    """Run the walker on the target and store what it sends."""
    src = WALKER.read_bytes()
    job = json.dumps({"root": t["root"], "threads": t.get("threads", 16)})
    proc = subprocess.Popen(ssh_cmd(t), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    proc.stdin.write(f"{len(src)}\n".encode() + src + job.encode() + b"\n")
    proc.stdin.close()
    end = load(t["name"], proc.stdout, raw)
    rc = proc.wait()
    if rc != 0 or end is None:
        raise ScanFailed(f"walker exited with {rc}" + ("" if end else ", without its end line"))
    return end


def load(name, lines, raw):
    """Walker lines -> the raw database; returns the end line's contents.

    The table is keyed by the sort key, so it is stored in the order build()
    reads it: no separate sort, which would need as much space again."""
    raw.executescript(
        "CREATE TABLE dirs (key TEXT PRIMARY KEY, u, g, i, m, c, e, f TEXT) WITHOUT ROWID;"
        "CREATE TABLE links (key TEXT NOT NULL, f TEXT NOT NULL);")
    end, n, files, rows, links, last_log = None, 0, 0, [], [], time.monotonic()
    raw.execute("BEGIN")
    for line in lines:
        rec = json.loads(line)
        if "end" in rec:
            end = rec["end"]
            continue
        key, f = rec["p"].replace("/", SEP), json.dumps(rec["f"], separators=(",", ":"))
        if "h" in rec:
            links.append((key, f))
            continue
        files += sum(x[2] for x in rec["f"])
        rows.append((key, rec["u"], rec["g"], rec["i"], rec["m"], rec["c"], rec.get("e"), f))
        if len(rows) >= BATCH:
            raw.executemany("INSERT OR REPLACE INTO dirs VALUES (?,?,?,?,?,?,?,?)", rows)
            n += len(rows)
            rows.clear()
            if time.monotonic() - last_log > 600:
                log.info("%s: %d directories, %d files so far", name, n, files)
                last_log = time.monotonic()
    raw.executemany("INSERT OR REPLACE INTO dirs VALUES (?,?,?,?,?,?,?,?)", rows)
    raw.executemany("INSERT INTO links VALUES (?, ?)", links)
    raw.execute("COMMIT")
    return end


def build(t, raw, db, end):
    """Raw lines -> the final schema, in one pass over the sorted paths.

    Sorted with SEP for "/", a directory comes right before everything under
    it, so numbering in that order makes each subtree one id range. A stack
    of the open directories gives each one its parent and, once the paths
    move past it, its last id and its subtree totals."""
    db.executescript(SCHEMA)
    links = {}
    for key, f in raw.execute("SELECT key, f FROM links"):
        links.setdefault(key, []).extend(json.loads(f))
    owners = {}
    stack = []      # [id, key, rec, totals]; totals as the last five dirs columns
    next_id = 1
    dir_rows, usage_rows = [], []

    def close(node):
        nid, _, rec, tot = node
        dir_rows.append((nid, rec["parent"], next_id - 1, rec["name"], rec["u"], rec["g"],
                         rec["i"], rec["m"], rec["c"], rec["e"], *tot))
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
    for key, u, g, i, m, c, e, f in raw.execute("SELECT * FROM dirs ORDER BY key"):
        while stack and not (stack[-1][1] == "" or key.startswith(stack[-1][1] + SEP)):
            close(stack.pop())
        rec = {"u": u, "g": g, "i": i, "m": m, "c": c, "e": e, "f": json.loads(f)}
        if stack:
            # Normally the parent; if a directory's line went missing, its
            # subdirectories hang off the nearest ancestor that has one.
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
    db.executemany("INSERT INTO users VALUES (?,?)", [(int(k), v) for k, v in end["users"].items()])
    db.executemany("INSERT INTO groups VALUES (?,?)", [(int(k), v) for k, v in end["groups"].items()])
    db.execute("COMMIT")
    db.execute("CREATE INDEX dirs_parent_name ON dirs (parent, name)")
    db.execute("ANALYZE")
    return next_id - 1


def scan(t):
    name = t["name"]
    raw_path, new_path = WORK / f"{name}.raw.sqlite", WORK / f"{name}.new.sqlite"
    for p in (raw_path, new_path):
        p.unlink(missing_ok=True)
    started = time.time()
    push_metrics(name, {"scan_running": 1})
    log.info("%s: scanning %s:%s", name, t["address"], t["root"])
    raw = connect(raw_path)
    try:
        end = walk(t, raw)
        walked = time.time()
        log.info("%s: walk done in %.0fs: %s", name, walked - started,
                 {k: v for k, v in end.items() if k not in ("users", "groups")})
        # /local is small: the raw lines, the old and the new database don't
        # all fit at once for a big tree. query.py reads shire's copy meanwhile.
        (WORK / f"{name}.sqlite").unlink(missing_ok=True)
        db = connect(new_path)
        try:
            ndirs = build(t, raw, db, end)
            nbytes, nfiles = db.execute("SELECT bytes, files FROM dirs WHERE id = 1").fetchone()
            info = {"target": name, "address": t["address"], "root": t["root"],
                    "started": int(started), "walk_seconds": round(walked - started),
                    "build_seconds": round(time.time() - walked), "finished": int(time.time()),
                    **{k: v for k, v in end.items() if k not in ("users", "groups", "seconds")}}
            db.executemany("INSERT INTO scan VALUES (?, ?)", info.items())
        finally:
            db.close()
    finally:
        raw.close()
        raw_path.unlink(missing_ok=True)
    final = WORK / f"{name}.sqlite"
    os.replace(new_path, final)
    log.info("%s: built %d directories in %.0fs (%.0f MB); copying to shire", name, ndirs,
             time.time() - walked, final.stat().st_size / 1e6)
    # Old copy out first, so shire never holds two (PLAN.md, "Size budget");
    # the temporary name keeps readers from opening a half-written file.
    tmp = SHIRE / f".{name}.sqlite.tmp"
    (SHIRE / f"{name}.sqlite").unlink(missing_ok=True)
    shutil.copyfile(final, tmp)
    os.replace(tmp, SHIRE / f"{name}.sqlite")
    duration = time.time() - started
    log.info("%s: done in %.0fs: %.3f TB in %d files", name, duration, nbytes / 1e12, nfiles)
    push_metrics(name, {
        "scan_running": 0, "scan_success": 1,
        "last_success_timestamp_seconds": int(time.time()),
        "scan_seconds": round(duration), "walk_seconds": round(walked - started),
        "dirs": ndirs, "files": nfiles, "bytes": nbytes,
        "unreadable_dirs": end["unreadable_dirs"], "stat_errors": end["stat_errors"],
    })


def last_started(t):
    """When the scan in this target's current database started; 0 if there is
    none, or if it was of another host or directory."""
    try:
        db = sqlite3.connect(f"file:{WORK / (t['name'] + '.sqlite')}?mode=ro", uri=True)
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
