r"""disk-tracker remote walker.

Runs on the target for one scan, started like the collector's agent: a tiny
bootstrap reads this file's source from stdin, so nothing is installed on the
target. The first line after the source is the job, as JSON:
{"root": "/astro/store/shire", "threads": 16}.

The tracker decides what to look at; the walker only looks. Every further
line on stdin is one directory, as a JSON list:

  ["a/b", ino, ctime, mtime]   known: list it only if it changed
  ["a/b"]                      new: list it

and for each the walker writes one line to stdout, in no particular order:

  (an empty line)              unchanged: same inode, ctime and mtime
  {"p": "a/b", "gone": 1}      no longer a directory under root
  {"p": "a/b", "i": ino, "u": uid, "g": gid, "m": mtime, "c": ctime,
   "e": "EACCES" (only if it could not be listed),
   "f": [[uid, gid, files, bytes, apparent_bytes], ...],
   "h": [[ino, uid, gid, bytes, apparent_bytes], ...],
   "d": ["sub", ...]}          listed

"p" is relative to root ("" for root itself); bytes that are not UTF-8 are
written as \xNN and a backslash as \\, so paths survive the round trip.
Times are in nanoseconds. "f" sums the files directly in the directory
by owner, plus the directory's own blocks under its owner with a file count
of 0. "h" lists files with several hard links separately, so the tracker can
count each once. "d" names the subdirectories on the same filesystem. bytes
is allocated space (st_blocks * 512, what du counts), apparent_bytes is
st_size. Symlinks are not counted or followed.

An unchanged directory has gained and lost no entries, so its files need no
lstat; a file that grows in place is missed until its directory changes.
At the end of stdin the walker finishes, then writes {"end": {...}}: counts,
and the names of every uid and gid it saw.

Must stay compatible with the targets' system python3 (3.9, stdlib only).
"""

import errno
import grp
import json
import os
import pwd
import queue
import re
import signal
import stat
import sys
import threading
import time

# Die on the first write after the SSH session is gone (the container was
# restarted, say). Python ignores SIGPIPE by default, and the BrokenPipeError
# would only end the thread that hit it, leaving the walker behind on the host.
signal.signal(signal.SIGPIPE, signal.SIG_DFL)

stdin = sys.stdin.buffer
job = json.loads(stdin.readline())
ROOT = os.fsencode(job["root"].rstrip("/") or "/")
THREADS = int(job.get("threads", 16))
CHUNK = 2000  # names per lstat task, so one huge directory spreads over the pool
# Directories read from stdin but not answered yet: the tracker can send
# millions, and stdin stops being read when this many are in hand.
in_flight = threading.Semaphore(4 * CHUNK)
# Stat errors that mean the directory is really gone; anything else (EIO,
# ESTALE) leaves it as it was, since a known directory dropped by mistake is
# found again only when its parent changes.
GONE = {errno.ENOENT, errno.ENOTDIR, errno.EACCES}

out = sys.stdout.buffer
out_lock = threading.Lock()
work = queue.Queue()
counts = {"checked": 0, "listed": 0, "gone": 0, "files": 0, "unreadable_dirs": 0,
          "stat_errors": 0}
counts_lock = threading.Lock()
owners = set()  # (uid, gid) pairs seen, for the names at the end
root_dev = os.lstat(ROOT).st_dev


def name(b):
    return b.replace(b"\\", b"\\\\").decode("utf-8", "backslashreplace")


def unname(s):
    return re.sub(rb"\\(\\|x[0-9a-f]{2})",
                  lambda m: b"\\" if m.group(1) == b"\\" else bytes([int(m.group(1)[1:], 16)]),
                  s.encode())


def emit(line):
    with out_lock:
        out.write(line)
    in_flight.release()


def emit_json(obj):
    emit((json.dumps(obj, separators=(",", ":")) + "\n").encode())


def count(key, n=1):
    with counts_lock:
        counts[key] += n


def check(rel, known):
    """Answer one line from stdin: unchanged, gone, or list the directory."""
    path = ROOT + b"/" + rel if rel else ROOT
    try:
        st = os.lstat(path)
    except OSError as e:
        if e.errno not in GONE:
            count("stat_errors")
            emit(b"\n")
            return
        st = None
    if st is None or not stat.S_ISDIR(st.st_mode) or st.st_dev != root_dev:
        count("gone")
        emit_json({"p": name(rel), "gone": 1})
        return
    count("checked")
    if known == [st.st_ino, st.st_ctime_ns, st.st_mtime_ns]:
        emit(b"\n")
        return
    Dir(rel, path, st).list()


class Dir:
    """One directory being listed: its entries are statted in chunks, possibly
    by several threads, and the line is written when the last chunk is done."""

    def __init__(self, rel, path, st):
        self.rel, self.path = rel, path
        self.usage = {(st.st_uid, st.st_gid): [0, st.st_blocks * 512, st.st_size]}
        self.links, self.subdirs = [], []
        self.rec = {"p": name(rel), "i": st.st_ino, "u": st.st_uid, "g": st.st_gid,
                    "m": st.st_mtime_ns, "c": st.st_ctime_ns}
        self.files = self.stat_errors = 0
        self.chunks = 1  # the listing itself counts as one until it is done
        self.lock = threading.Lock()

    def list(self):
        try:
            names = os.listdir(self.path)
        except OSError as e:
            self.rec["e"] = errno.errorcode.get(e.errno, str(e.errno))
            names = []
        chunks = [names[i:i + CHUNK] for i in range(0, len(names), CHUNK)]
        with self.lock:
            self.chunks += len(chunks)
        for c in chunks:
            work.put((self.stat, (c,)))
        self.done()

    def stat(self, names):
        usage, links, subdirs, files, errors = {}, [], [], 0, 0
        prefix = self.path + b"/"
        for n in names:
            try:
                s = os.lstat(prefix + n)
            except OSError:
                errors += 1
                continue
            mode = s.st_mode
            if stat.S_ISDIR(mode):
                if s.st_dev == root_dev:
                    subdirs.append(name(n))
                continue
            if stat.S_ISLNK(mode):
                continue
            if s.st_nlink > 1:
                links.append([s.st_ino, s.st_uid, s.st_gid, s.st_blocks * 512, s.st_size])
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
            self.links += links
            self.subdirs += subdirs
            self.files += files
            self.stat_errors += errors
        self.done()

    def done(self):
        with self.lock:
            self.chunks -= 1
            if self.chunks:
                return
        self.rec["f"] = [[k[0], k[1], *v] for k, v in self.usage.items()]
        self.rec["h"] = self.links
        self.rec["d"] = self.subdirs
        emit_json(self.rec)
        with counts_lock:
            counts["listed"] += 1
            counts["files"] += self.files + len(self.links)
            counts["stat_errors"] += self.stat_errors
            counts["unreadable_dirs"] += "e" in self.rec
            owners.update(self.usage)
            owners.update((h[1], h[2]) for h in self.links)


def worker():
    while True:
        fn, arg = work.get()
        try:
            fn(*arg)
        except Exception as e:
            # A directory's line is lost, and the tracker would wait for it
            # forever: give up on the whole scan instead.
            sys.stderr.write("walker: %r\n" % (e,))
            os._exit(1)
        finally:
            work.task_done()


def main():
    t0 = time.monotonic()
    for _ in range(THREADS):
        threading.Thread(target=worker, daemon=True).start()
    for line in stdin:
        item = json.loads(line)
        in_flight.acquire()
        work.put((check, (unname(item[0]), item[1:])))
    work.join()
    end = dict(counts, seconds=round(time.monotonic() - t0, 1), users={}, groups={})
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
    out.write((json.dumps({"end": end}) + "\n").encode())
    out.flush()


main()
