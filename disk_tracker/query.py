#!/usr/bin/env python3
"""Ask a disk-tracker database where the space is.

  query.py info                   the last scan: when, how long, totals
  query.py du [PATH] [--depth N]  PATH's total; with --depth, the totals of
                                  its subdirectories N levels down too
  query.py owners [PATH]          space by user (--groups: user:group), under PATH
  query.py user NAME [PATH]       one user's (or uid's) space by group, under PATH

Every command takes --db FILE and --apparent; owners and user take --limit N.
PATH is absolute (under the scanned root) or relative to it. FILE defaults to
the only database next to this script (the tracker puts a copy of it beside
the databases), or in /srv/shire. From any host that mounts shire:

  /astro/store/shire/@Service/gadget/data/gadget-monitor/disk-tracker/query.py du /astro/store/shire --depth 1

(/service/shire/gadget-monitor/disk-tracker/query.py on the gadget VM).

It needs only Python 3 and its standard library.

Sizes are allocated space (as du); add --apparent for file sizes instead.
Every total is of the whole tree under a directory.
"""

import argparse
import os
import sqlite3
import sys
import time
import urllib.parse
from pathlib import Path

SEP, END = "\x01", "\x02"  # as in tracker.py


def human(n):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if abs(n) < 1024 or unit == "PiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


def find_db():
    for d in (Path(__file__).resolve().parent, Path("/srv/shire")):
        found = sorted(d.glob("*.sqlite"))
        if len(found) == 1:
            return found[0]
        if found:
            sys.exit(f"pick a database with --db: {', '.join(map(str, found))}")
    sys.exit("no database next to query.py or in /srv/shire: give one with --db")


def open_db(path):
    """Open the database immutable: SQLite ignores the WAL and takes no
    locks, which suits a file on NFS read from other hosts. What it reads is
    the database file as the tracker's last checkpoint left it. A scan is
    checkpointed in parts, one directory under the root at a time (see
    stat_of and in_progress)."""
    uri = "file:" + urllib.parse.quote(os.path.abspath(path)) + "?immutable=1"
    return sqlite3.connect(uri, uri=True)


def stat_of(path):
    """What changes when the tracker checkpoints part of a scan into the
    database file. If it changes while a query reads, the query may have read
    some pages from before and some from after."""
    st = os.stat(path)
    return st.st_mtime_ns, st.st_size


def root_of(db):
    return db.execute("SELECT value FROM scan WHERE key = 'root'").fetchone()[0].rstrip("/")


def lookup(db, path):
    """Path -> its key in dirs."""
    root = root_of(db)
    if path in (None, "", root, root + "/"):
        return ""
    if path.startswith(root + "/"):
        path = path[len(root) + 1:]
    elif path.startswith("/"):
        sys.exit(f"{path} is not under the scanned root {root}")
    # The walker writes a backslash in a name as \\ and \x01 as \x01 (walker.py).
    parts = [p.replace("\\", "\\\\").replace(SEP, "\\x01") for p in path.strip("/").split("/")]
    key = "".join(SEP + p for p in parts)
    if not db.execute("SELECT 1 FROM dirs WHERE key = ?", (key,)).fetchone():
        sys.exit(f"no directory {path!r} under {root}")
    return key


def full_path(db, key):
    return root_of(db) + key.replace(SEP, "/")


def names(db):
    users = dict(db.execute("SELECT uid, name FROM users"))
    groups = dict(db.execute("SELECT gid, name FROM groups"))
    return (lambda u: users.get(u, str(u))), (lambda g: groups.get(g, str(g)))


def in_progress(db):
    """(when the scan under way started, the directories under the root it
    has still to do), or None."""
    try:
        started = db.execute("SELECT value FROM progress WHERE key = 'started'").fetchone()
        if started is None:
            return None
        todo = [full_path(db, k) for k, in db.execute("SELECT key FROM pending ORDER BY key")]
    except sqlite3.OperationalError:  # a database from before scans were done in parts
        return None
    return started[0], todo


def cmd_info(db, args):
    scan = dict(db.execute("SELECT key, value FROM scan"))
    if "finished" not in scan:
        print("no scan has finished yet")
    for k, v in scan.items():
        if k in ("started", "finished"):
            v = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(v))
        print(f"{k:18} {v}")
    nbytes, files, dirs, unreadable = db.execute(
        "SELECT bytes, files, subdirs, unreadable FROM dirs WHERE key = ''").fetchone()
    print(f"{'total':18} {human(nbytes)} in {files} files, {dirs} directories ({unreadable} unreadable)")
    progress = in_progress(db)
    if progress:
        started, todo = progress
        print(f"\na scan started {time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime(started))} "
              f"is under way, {len(todo)} directories under the root to go: their totals (and so the "
              "root's, and owners) are the last finished scan's, or missing if there was none.")
        for p in todo:
            print(f"  {p}")


def children(db, key, col):
    """The directories directly under key: each is the first key after the
    previous one's subtree, so this costs one index seek per child."""
    lo, hi = key + SEP, key + END
    while True:
        row = db.execute(f"SELECT key, {col}, files, unreadable FROM dirs "
                         "WHERE key >= ? AND key < ? ORDER BY key LIMIT 1", (lo, hi)).fetchone()
        if row is None:
            return
        yield row
        lo = row[0] + END


def cmd_du(db, args):
    """Like du -d N: the directory's total, then (with --depth) its
    subdirectories' totals, biggest first, each followed by its own down to
    depth N. Under each directory that is broken down, a line for the files
    directly in it makes the lines one level down add up to its total."""
    key = lookup(db, args.path)
    col = "apparent_bytes" if args.apparent else "bytes"

    def show(key, nbytes, files, unreadable, depth):
        note = f"  ({unreadable} unreadable directories not counted)" if unreadable else ""
        print(f"{human(nbytes):>11} {files:>12} files  {'  ' * depth}{full_path(db, key)}{note}")
        if depth >= args.depth:
            return
        subs = sorted(children(db, key, col), key=lambda r: -r[1])
        if not subs:
            return
        here = (nbytes - sum(r[1] for r in subs), files - sum(r[2] for r in subs))
        for sub in subs:
            show(*sub, depth + 1)
        print(f"{human(here[0]):>11} {here[1]:>12} files  {'  ' * (depth + 1)}(directly in "
              f"{full_path(db, key)})")

    nbytes, files, unreadable = db.execute(
        f"SELECT {col}, files, unreadable FROM dirs WHERE key = ?", (key,)).fetchone()
    show(key, nbytes, files, unreadable, 0)


def owner_rows(db, key, col, where="", params=()):
    if not key:
        sql = f"SELECT uid, gid, files, {col} FROM owners WHERE 1 {where}"
        return db.execute(sql, params).fetchall()
    sql = (f"SELECT uid, gid, sum(files), sum({col}) FROM direct "
           f"WHERE dir >= ? AND dir < ? {where} GROUP BY uid, gid")
    return db.execute(sql, (key, key + END, *params)).fetchall()


def cmd_owners(db, args):
    key = lookup(db, args.path)
    col = "apparent_bytes" if args.apparent else "bytes"
    uname, gname = names(db)
    rows = owner_rows(db, key, col)
    by_user = {}
    for uid, gid, files, nbytes in rows:
        u = by_user.setdefault(uid, [0, 0])
        u[0] += files
        u[1] += nbytes
    if args.groups:
        for uid, gid, files, nbytes in sorted(rows, key=lambda r: -r[3])[:args.limit]:
            print(f"{human(nbytes):>11} {files:>12} files  {uname(uid)}:{gname(gid)}")
    else:
        for uid, (files, nbytes) in sorted(by_user.items(), key=lambda r: -r[1][1])[:args.limit]:
            print(f"{human(nbytes):>11} {files:>12} files  {uname(uid)}")
    print(f"under {full_path(db, key)}")


def cmd_user(db, args):
    uids = {n: u for u, n in db.execute("SELECT uid, name FROM users")}
    uid = uids.get(args.name)
    if uid is None:
        if not args.name.isdigit():
            sys.exit(f"no user {args.name!r} owns anything in this scan")
        uid = int(args.name)
    key = lookup(db, args.path)
    col = "apparent_bytes" if args.apparent else "bytes"
    _, gname = names(db)
    total = [0, 0]
    for _, gid, files, nbytes in sorted(owner_rows(db, key, col, "AND uid = ?", (uid,)),
                                        key=lambda r: -r[3])[:args.limit]:
        print(f"{human(nbytes):>11} {files:>12} files  group {gname(gid)}")
        total[0] += files
        total[1] += nbytes
    print(f"{human(total[1]):>11} {total[0]:>12} files  {args.name}, under {full_path(db, key)}")


def main():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", help="database file (default: the one next to query.py, or in /srv/shire)")
    common.add_argument("--apparent", action="store_true", help="file sizes rather than allocated space")
    limit = argparse.ArgumentParser(add_help=False)
    limit.add_argument("--limit", type=int, default=30, help="rows to print (default 30)")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info", parents=[common])
    p = sub.add_parser("du", parents=[common])
    p.add_argument("path", nargs="?")
    p.add_argument("--depth", type=int, default=0, help="levels of subdirectories to show (default 0)")
    p = sub.add_parser("owners", parents=[common, limit])
    p.add_argument("path", nargs="?")
    p.add_argument("--groups", action="store_true", help="by user:group rather than by user")
    p = sub.add_parser("user", parents=[common, limit])
    p.add_argument("name")
    p.add_argument("path", nargs="?")
    args = ap.parse_args()
    path = args.db or find_db()
    before = stat_of(path)
    db = open_db(path)
    t0 = time.monotonic()
    try:
        globals()[f"cmd_{args.cmd}"](db, args)
    except sqlite3.DatabaseError as e:
        if stat_of(path) == before:
            raise
        sys.exit(f"{e}: the tracker wrote to {path} while this ran; run it again")
    if stat_of(path) != before:
        print(f"the tracker wrote to {path} while this ran, so these numbers "
              "may mix before and after; run it again", file=sys.stderr)
    elif args.cmd != "info" and in_progress(db):
        print("a scan is under way: some totals are from the last one ('info' says which)",
              file=sys.stderr)
    print(f"({time.monotonic() - t0:.2f}s)", file=sys.stderr)


if __name__ == "__main__":
    main()
