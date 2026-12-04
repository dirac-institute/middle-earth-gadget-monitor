r"""disk-tracker remote walker.

Runs on the target for one part of a scan, started one of two ways: like the
collector's agent, over SSH, where a tiny bootstrap reads this file's source
from stdin, so nothing is installed on the target; or by the walker server
(server/server.py), which runs a copy built into its image, as root with
only CAP_DAC_READ_SEARCH, so it can list directories the SSH login can't.
Either way stdin and stdout carry the same lines. The first line (after the
source, over SSH) is the job, as JSON:
{"root": "/astro/store/shire", "threads": 32}.

The tracker decides what to look at; the walker only looks. Every further
line on stdin is one directory, as a JSON list:

  ["a/b", ino, ctime, mtime, digest, ["file", ...]]   known
  ["a/b"]                                             new: list it

A known directory whose inode, ctime and mtime are unchanged has gained,
lost and renamed no entries, so its files are the names it was sent: they
are lstatted again (a file can grow or shrink in place) but the directory
isn't listed. A changed or new directory is listed and everything in it
lstatted. For each line the walker writes one line to stdout, in no
particular order:

  (an empty line)              unchanged, files included (same digest)
  {"p": "a/b", "gone": 1}      no longer a directory under root
  {"p": "a/b", "i": ino, "u": uid, "g": gid, "m": mtime, "c": ctime,
   "e": "EACCES" (only if it could not be listed),
   "f": [[uid, gid, files, bytes, apparent_bytes], ...],
   "h": [[ino, uid, gid, bytes, apparent_bytes], ...],
   "x": digest,
   "d": ["sub", ...], "n": ["file", ...]}     listed; "d" and "n" only then

"p" is relative to root ("" for root itself); in it and in names, bytes that
are not UTF-8 (and \x01, which the tracker uses as a separator) are written
as \xNN and a backslash as \\, so they survive the round trip. Times are
in nanoseconds. "f" sums the files directly in the directory by owner, plus
the directory's own blocks under its owner with a file count of 0. "h" lists
files with several hard links separately, so the tracker can count each
once. "x" is a digest of "f" and "h": the tracker sends it back next time,
and a directory whose files give the same digest is answered with an empty
line. "d" names the subdirectories on the same filesystem, "n" everything
else that is counted (not symlinks). bytes is allocated space (st_blocks *
512, what du counts), apparent_bytes is st_size. Symlinks are not counted or
followed.

At the end of stdin the walker finishes, then writes {"end": {...}}: counts,
and the names of every uid and gid it saw.

Must stay compatible with the targets' system python3 (3.9, stdlib only).
"""

import errno
import grp
import hashlib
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

# The line protocol below. The server announces it, and the tracker refuses a
# server whose walker speaks another (the copy on the host is updated by
# hand, the tracker by a deploy).
PROTOCOL = 1

# Die on the first write after the SSH session is gone (the container was
# restarted, say). Python ignores SIGPIPE by default, and the BrokenPipeError
# would only end the thread that hit it, leaving the walker behind on the host.
signal.signal(signal.SIGPIPE, signal.SIG_DFL)

stdin = sys.stdin.buffer
job = json.loads(stdin.readline())
ROOT = os.fsencode(os.path.normpath(job["root"]))  # no "..", for the check below
# The server says which trees it may be asked about; over SSH, the login's
# own permissions are the limit.
ALLOWED = os.environ.get("GADGET_WALKER_ROOTS")
if ALLOWED is not None and not any(
        ROOT == os.fsencode(r.rstrip("/")) or ROOT.startswith(os.fsencode(r.rstrip("/")) + b"/")
        for r in ALLOWED.split(":") if r):
    sys.stderr.write("walker: %s is not under %s\n" % (job["root"], ALLOWED))
    sys.exit(2)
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
counts = {"checked": 0, "listed": 0, "restatted": 0, "changed": 0, "gone": 0, "files": 0,
          "unreadable_dirs": 0, "stat_errors": 0}
counts_lock = threading.Lock()
owners = set()  # (uid, gid) pairs seen, for the names at the end
root_dev = os.lstat(ROOT).st_dev


def name(b):
    return b.replace(b"\\", b"\\\\").replace(b"\x01", b"\\x01").decode("utf-8", "backslashreplace")


def unname(s):
    if "\\" not in s:
        return s.encode()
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
    if known[:3] == [st.st_ino, st.st_ctime_ns, st.st_mtime_ns]:
        Dir(rel, path, st, known[3]).restat(known[4])
    else:
        Dir(rel, path, st).list()


class Dir:
    """One directory being looked at: its entries are statted in chunks,
    possibly by several threads, and the line is written when the last chunk
    is done."""

    def __init__(self, rel, path, st, digest=None):
        self.rel, self.path = rel, path
        self.usage = {(st.st_uid, st.st_gid): [0, st.st_blocks * 512, st.st_size]}
        self.links, self.subdirs, self.names = [], [], []
        self.digest, self.listed = digest, False
        self.rec = {"p": name(rel), "i": st.st_ino, "u": st.st_uid, "g": st.st_gid,
                    "m": st.st_mtime_ns, "c": st.st_ctime_ns}
        self.files = self.stat_errors = 0
        self.chunks = 1  # the listing itself counts as one until it is done
        self.lock = threading.Lock()

    def list(self):
        self.listed = True
        try:
            names = os.listdir(self.path)
        except OSError as e:
            self.rec["e"] = errno.errorcode.get(e.errno, str(e.errno))
            names = []
        self.spread(names)

    def restat(self, names):
        """Unchanged: stat the files it had, without listing it."""
        self.spread([unname(n) for n in names])

    def spread(self, names):
        chunks = [names[i:i + CHUNK] for i in range(0, len(names), CHUNK)]
        with self.lock:
            self.chunks += len(chunks)
        for c in chunks:
            work.put((self.stat, (c,)))
        self.done()

    def stat(self, names):
        usage, links, subdirs, counted, files, errors = {}, [], [], [], 0, 0
        prefix = self.path + b"/"
        for n in names:
            try:
                s = os.lstat(prefix + n)
            except OSError:
                errors += 1
                continue
            mode = s.st_mode
            if stat.S_ISDIR(mode):
                # Only seen in a listing: a name sent as a file is a
                # directory now only if the parent changed since, which the
                # next scan sees.
                if self.listed and s.st_dev == root_dev:
                    subdirs.append(name(n))
                continue
            if stat.S_ISLNK(mode):
                continue
            if self.listed:
                counted.append(name(n))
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
            self.names += counted
            self.files += files
            self.stat_errors += errors
        self.done()

    def done(self):
        with self.lock:
            self.chunks -= 1
            if self.chunks:
                return
        self.rec["f"] = sorted([k[0], k[1], *v] for k, v in self.usage.items())
        self.rec["h"] = sorted(self.links)
        self.rec["x"] = hashlib.blake2b(json.dumps([self.rec["f"], self.rec["h"]]).encode(),
                                        digest_size=8).hexdigest()
        if self.listed:
            self.rec["d"] = self.subdirs
            self.rec["n"] = self.names
            emit_json(self.rec)
        elif self.rec["x"] == self.digest:
            emit(b"\n")
        else:
            emit_json(self.rec)
        with counts_lock:
            if self.listed:
                counts["listed"] += 1
            else:
                counts["restatted"] += 1
                counts["changed"] += self.rec["x"] != self.digest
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
