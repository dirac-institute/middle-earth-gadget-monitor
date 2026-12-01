#!/usr/bin/env python3
"""Ask a disk-tracker database where the space is.

  query.py info                  the scan: when, how long, totals
  query.py du [PATH] [--depth N]  a directory's subdirectories, biggest first
  query.py owners [PATH]          space by user (--groups: user:group), under PATH
  query.py user NAME [PATH]       one user's (or uid's) space by group, under PATH

Every command takes --db FILE, --apparent and --limit N.
PATH is absolute (under the scanned root) or relative to it. FILE defaults to
the only database in /srv/work (or /srv/shire while a scan is building a new
one), so in the container this is enough:

  podman exec gadget-monitor-disk-tracker python3 /srv/disk_tracker/query.py du /astro/store/shire

Sizes are allocated space (as du); add --apparent for file sizes instead.
"""

import argparse
import glob
import sqlite3
import sys
import time


def human(n):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if abs(n) < 1024 or unit == "PiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


def open_db(path):
    if path is None:
        # The local copy, or shire's while a new one is being built.
        for d in ("/srv/work", "/srv/shire"):
            found = [f for f in glob.glob(f"{d}/*.sqlite")
                     if not f.endswith((".raw.sqlite", ".new.sqlite"))]
            if found:
                break
        if len(found) != 1:
            sys.exit(f"pick a database with --db: {found or 'none in /srv/work or /srv/shire'}")
        path = found[0]
    # immutable: nothing writes a finished database, and it may be on NFS.
    return sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)


def lookup(db, path):
    """Path -> its dirs row id, following names down from the root."""
    root = db.execute("SELECT value FROM scan WHERE key = 'root'").fetchone()[0].rstrip("/")
    if path in (None, "", root, root + "/"):
        return 1
    if path.startswith(root + "/"):
        path = path[len(root) + 1:]
    elif path.startswith("/"):
        sys.exit(f"{path} is not under the scanned root {root}")
    did = 1
    for part in path.strip("/").split("/"):
        row = db.execute("SELECT id FROM dirs WHERE parent = ? AND name = ?", (did, part)).fetchone()
        if row is None:
            sys.exit(f"no directory {part!r} in {full_path(db, did)}")
        did = row[0]
    return did


def full_path(db, did):
    root = db.execute("SELECT value FROM scan WHERE key = 'root'").fetchone()[0].rstrip("/")
    parts = []
    while did != 1:
        did, name = db.execute("SELECT parent, name FROM dirs WHERE id = ?", (did,)).fetchone()
        parts.append(name)
    return "/".join([root] + parts[::-1])


def names(db):
    users = dict(db.execute("SELECT uid, name FROM users"))
    groups = dict(db.execute("SELECT gid, name FROM groups"))
    return (lambda u: users.get(u, str(u))), (lambda g: groups.get(g, str(g)))


def cmd_info(db, args):
    scan = dict(db.execute("SELECT key, value FROM scan"))
    for k, v in scan.items():
        if k in ("started", "finished"):
            v = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(v))
        print(f"{k:18} {v}")
    nbytes, files, dirs, unreadable = db.execute(
        "SELECT bytes, files, subdirs, unreadable FROM dirs WHERE id = 1").fetchone()
    print(f"{'total':18} {human(nbytes)} in {files} files, {dirs} directories ({unreadable} unreadable)")


def cmd_du(db, args):
    did = lookup(db, args.path)
    col = "apparent_bytes" if args.apparent else "bytes"
    top = db.execute(f"SELECT id, last, {col}, files, unreadable FROM dirs WHERE id = ?", (did,)).fetchone()
    base = full_path(db, did)
    rows, frontier = [], [(did, base, 0)]
    while frontier:
        pid, ppath, depth = frontier.pop()
        if depth >= args.depth:
            continue
        for cid, name, nbytes, files, unreadable in db.execute(
                f"SELECT id, name, {col}, files, unreadable FROM dirs WHERE parent = ?", (pid,)):
            rows.append((nbytes, files, unreadable, f"{ppath}/{name}"))
            frontier.append((cid, f"{ppath}/{name}", depth + 1))
    rows.sort(reverse=True)
    for nbytes, files, unreadable, path in rows[:args.limit]:
        note = f"  ({unreadable} unreadable)" if unreadable else ""
        print(f"{human(nbytes):>11} {files:>12} files  {path}{note}")
    if len(rows) > args.limit:
        print(f"... and {len(rows) - args.limit} more (--limit)")
    note = f"  ({top[4]} unreadable directories not counted)" if top[4] else ""
    print(f"{human(top[2]):>11} {top[3]:>12} files  {base} (total){note}")


def owner_rows(db, did, col, where="", params=()):
    if did == 1:
        sql = f"SELECT uid, gid, files, {col} FROM owners WHERE 1 {where}"
        return db.execute(sql, params).fetchall()
    first, last = db.execute("SELECT id, last FROM dirs WHERE id = ?", (did,)).fetchone()
    sql = (f"SELECT uid, gid, sum(files), sum({col}) FROM usage "
           f"WHERE dir BETWEEN ? AND ? {where} GROUP BY uid, gid")
    return db.execute(sql, (first, last, *params)).fetchall()


def cmd_owners(db, args):
    did = lookup(db, args.path)
    col = "apparent_bytes" if args.apparent else "bytes"
    uname, gname = names(db)
    rows = owner_rows(db, did, col)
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
    print(f"under {full_path(db, did)}")


def cmd_user(db, args):
    uids = {n: u for u, n in db.execute("SELECT uid, name FROM users")}
    uid = uids.get(args.name)
    if uid is None:
        if not args.name.isdigit():
            sys.exit(f"no user {args.name!r} owns anything in this scan")
        uid = int(args.name)
    did = lookup(db, args.path)
    col = "apparent_bytes" if args.apparent else "bytes"
    _, gname = names(db)
    total = [0, 0]
    for _, gid, files, nbytes in sorted(owner_rows(db, did, col, "AND uid = ?", (uid,)),
                                        key=lambda r: -r[3]):
        print(f"{human(nbytes):>11} {files:>12} files  group {gname(gid)}")
        total[0] += files
        total[1] += nbytes
    print(f"{human(total[1]):>11} {total[0]:>12} files  {args.name}, under {full_path(db, did)}")


def main():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", help="database file (default: the one in /srv/work)")
    common.add_argument("--apparent", action="store_true", help="file sizes rather than allocated space")
    common.add_argument("--limit", type=int, default=30, help="rows to print (default 30)")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info", parents=[common])
    p = sub.add_parser("du", parents=[common])
    p.add_argument("path", nargs="?")
    p.add_argument("--depth", type=int, default=1)
    p = sub.add_parser("owners", parents=[common])
    p.add_argument("path", nargs="?")
    p.add_argument("--groups", action="store_true", help="by user:group rather than by user")
    p = sub.add_parser("user", parents=[common])
    p.add_argument("name")
    p.add_argument("path", nargs="?")
    args = ap.parse_args()
    db = open_db(args.db)
    t0 = time.monotonic()
    globals()[f"cmd_{args.cmd}"](db, args)
    print(f"({time.monotonic() - t0:.2f}s)", file=sys.stderr)


if __name__ == "__main__":
    main()
