"""disk-tracker remote walker.

Runs on the target for one scan, started like the collector's agent: a tiny
bootstrap reads this file's source from stdin, so nothing is installed on the
target. The first line after the source is the job, as JSON:
{"root": "/astro/store/shire", "threads": 8}.

Walks the tree under root with a pool of threads (os.scandir and lstat
release the GIL, so threads overlap the disk waits) and writes one JSON line
per directory to stdout, in no particular order:

  {"p": "a/b", "i": ino, "u": uid, "g": gid, "m": mtime, "c": ctime,
   "e": "EACCES" (only if the directory could not be listed),
   "f": [[uid, gid, files, bytes, apparent_bytes], ...]}

"p" is relative to root ("" for root itself); names that are not UTF-8 are
written with backslash escapes. "f" sums the regular files (and devices,
sockets, ...) directly in the directory by owner, plus the directory's own
blocks under its owner with a file count of 0. bytes is allocated space
(st_blocks * 512, what du counts), apparent_bytes is st_size.

Not counted: symlinks (the data is counted where it lives, if under root),
and anything on another filesystem (mount points are not crossed).
A file with several hard links is counted once, in the directory that sorts
first among its links; those come at the end as {"p": ..., "f": [...],
"h": 1} lines, to be added to that directory's own line. The last line is
{"end": {...}} with totals, errors, and the names of every uid and gid seen.

Must stay compatible with the targets' system python3 (3.9, stdlib only).
"""

import errno
import grp
import json
import os
import pwd
import queue
import signal
import stat
import sys
import threading
import time

# Die on the first write after the SSH session is gone (the container was
# restarted, say). Python ignores SIGPIPE by default, and the BrokenPipeError
# would only end the thread that hit it, leaving the walker behind on the host.
signal.signal(signal.SIGPIPE, signal.SIG_DFL)

job = json.loads(sys.stdin.buffer.readline())
ROOT = os.fsencode(job["root"].rstrip("/") or "/")
THREADS = int(job.get("threads", 8))
CHUNK = 2000  # names per lstat task, so one huge directory spreads over the pool

out = sys.stdout.buffer
out_lock = threading.Lock()
links_lock = threading.Lock()
links = {}  # inode -> (dir, uid, gid, bytes, apparent) for files with st_nlink > 1
work = queue.LifoQueue()  # depth-first keeps the queue short
counts = {"dirs": 0, "files": 0, "unreadable_dirs": 0, "stat_errors": 0, "walker_errors": 0}
counts_lock = threading.Lock()
owners = set()  # (uid, gid) pairs seen, for the names at the end


def name(b):
    return b.decode("utf-8", "backslashreplace")


def emit(obj):
    line = (json.dumps(obj, separators=(",", ":")) + "\n").encode()
    with out_lock:
        out.write(line)


class Dir:
    """One directory being scanned: its entries are statted in chunks, possibly
    by several threads, and the line is written when the last chunk is done."""

    def __init__(self, rel, st, dev):
        self.rel, self.dev = rel, dev
        self.path = ROOT + b"/" + rel if rel else ROOT
        self.usage = {(st.st_uid, st.st_gid): [0, st.st_blocks * 512, st.st_size]}
        self.rec = {"p": name(rel), "i": st.st_ino, "u": st.st_uid, "g": st.st_gid,
                    "m": int(st.st_mtime), "c": int(st.st_ctime)}
        self.files = self.stat_errors = 0
        self.chunks = 1  # the listing itself counts as one until it is done
        self.lock = threading.Lock()

    def list(self):
        """Read the directory and queue its names for lstat in chunks."""
        try:
            names = os.listdir(self.path)
        except OSError as e:
            self.rec["e"] = errno.errorcode.get(e.errno, str(e.errno))
            names = []
        chunks = [names[i:i + CHUNK] for i in range(0, len(names), CHUNK)]
        with self.lock:
            self.chunks += len(chunks)
        for c in chunks:
            work.put((self.stat, c))

    def stat(self, names):
        usage, files, errors = {}, 0, 0
        prefix = self.path + b"/"
        relp = self.rel + b"/" if self.rel else b""
        for n in names:
            try:
                s = os.lstat(prefix + n)
            except OSError:
                errors += 1
                continue
            mode = s.st_mode
            if stat.S_ISDIR(mode):
                if s.st_dev == self.dev:
                    work.put((Dir(relp + n, s, self.dev).list, None))
                continue
            if stat.S_ISLNK(mode):
                continue
            if s.st_nlink > 1:
                with links_lock:
                    old = links.get(s.st_ino)
                    if old is None or self.rel < old[0]:
                        links[s.st_ino] = (self.rel, s.st_uid, s.st_gid, s.st_blocks * 512, s.st_size)
                continue
            files += 1
            u = usage.get((s.st_uid, s.st_gid))
            if u is None:
                u = usage[(s.st_uid, s.st_gid)] = [0, 0, 0]
            u[0] += 1
            u[1] += s.st_blocks * 512
            u[2] += s.st_size
        with self.lock:
            for k, v in usage.items():
                u = self.usage.setdefault(k, [0, 0, 0])
                u[0] += v[0]
                u[1] += v[1]
                u[2] += v[2]
            self.files += files
            self.stat_errors += errors

    def done(self):
        with self.lock:
            self.chunks -= 1
            if self.chunks:
                return
        self.rec["f"] = [[k[0], k[1], *v] for k, v in self.usage.items()]
        emit(self.rec)
        with counts_lock:
            counts["dirs"] += 1
            counts["files"] += self.files
            counts["stat_errors"] += self.stat_errors
            counts["unreadable_dirs"] += "e" in self.rec
            owners.update(self.usage)


def worker():
    while True:
        fn, arg = work.get()
        try:
            fn() if arg is None else fn(arg)
        except Exception as e:  # never let one directory stop the scan
            sys.stderr.write("walker: %r\n" % (e,))
            with counts_lock:
                counts["walker_errors"] += 1
        finally:
            # A chunk that failed still counts as done, so its directory's
            # line is written (short of what the chunk held).
            fn.__self__.done()
            work.task_done()


def main():
    t0 = time.monotonic()
    st = os.lstat(ROOT)
    work.put((Dir(b"", st, st.st_dev).list, None))
    for _ in range(THREADS):
        threading.Thread(target=worker, daemon=True).start()
    work.join()
    by_dir = {}
    for rel, uid, gid, nbytes, apparent in links.values():
        u = by_dir.setdefault(rel, {}).setdefault((uid, gid), [0, 0, 0])
        u[0] += 1
        u[1] += nbytes
        u[2] += apparent
    for rel, usage in by_dir.items():
        emit({"p": name(rel), "h": 1, "f": [[k[0], k[1], *v] for k, v in usage.items()]})
    for rel, uid, gid, _, _ in links.values():
        owners.add((uid, gid))
    end = dict(counts, hardlinked_files=len(links), seconds=round(time.monotonic() - t0, 1))
    end["users"], end["groups"] = {}, {}
    for uid in {o[0] for o in owners}:
        try:
            end["users"][uid] = pwd.getpwuid(uid).pw_name
        except KeyError:
            pass
    for gid in {o[1] for o in owners}:
        try:
            end["groups"][gid] = grp.getgrgid(gid).gr_name
        except KeyError:
            pass
    emit({"end": end})
    out.flush()


main()
