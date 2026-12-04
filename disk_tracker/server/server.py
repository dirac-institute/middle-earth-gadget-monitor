"""disk-tracker walker server: runs the walker on the file server itself.

The walker (walker.py) normally runs over SSH as astro-gadgetmon, which can't
list private directories (#57). This server runs on the host instead (shire),
in a container started as root with only CAP_DAC_READ_SEARCH: it can list
any directory and lstat any file, but not write anything, and the tree is
mounted read-only. The tracker reaches it over TCP instead of SSH; the lines
after the handshake are exactly what SSH would carry.

Handshake, so the key never crosses the network:
  server: gadget-disk-walker <protocol> <nonce, hex>
  client: HMAC-SHA256(key, nonce), hex
A wrong answer closes the connection. Otherwise the server runs the walker
with the connection as its stdin and stdout, niced, and closes it when the
walker exits. The key is a file (hex) that only astro-gadget and root can
read: on shire it is the same file the tracker reads over NFS.

Environment: GADGET_WALKER_KEY (key file), GADGET_WALKER_ROOTS (the trees
it may be asked about, ":"-separated), GADGET_WALKER_PORT (default 9120),
GADGET_WALKER_MAX (walkers at once, default 2). Python 3.9, stdlib only.
"""

import hashlib
import hmac
import os
import re
import secrets
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time

WALKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "walker.py")
KEY_FILE = os.environ.get("GADGET_WALKER_KEY", "/run/secrets/walker-key")
PORT = int(os.environ.get("GADGET_WALKER_PORT", "9120"))
ROOTS = os.environ["GADGET_WALKER_ROOTS"]
PROTOCOL = int(re.search(r"^PROTOCOL = (\d+)$", open(WALKER).read(), re.M).group(1))
slots = threading.BoundedSemaphore(int(os.environ.get("GADGET_WALKER_MAX", "2")))


def log(msg):
    sys.stdout.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stdout.flush()


def key():
    """Read at each connection, so a new key needs no restart."""
    with open(KEY_FILE) as f:
        return bytes.fromhex(f.read().strip())


def readline(sock):
    """One short line, a byte at a time: a buffered read could take the start
    of what follows, which is the walker's."""
    line = b""
    while len(line) < 200:
        c = sock.recv(1)
        if not c or c == b"\n":
            break
        line += c
    return line.strip()


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        sock, peer = self.request, self.client_address[0]
        sock.settimeout(30)
        nonce = secrets.token_hex(16)
        try:
            sock.sendall(("gadget-disk-walker %d %s\n" % (PROTOCOL, nonce)).encode())
            answer = readline(sock).decode("ascii", "replace")
            want = hmac.new(key(), nonce.encode(), hashlib.sha256).hexdigest()
        except (OSError, ValueError) as e:
            log("%s: handshake failed: %s" % (peer, e))
            return
        if not hmac.compare_digest(answer, want):
            log("%s: wrong key" % peer)
            return
        sock.settimeout(None)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        with slots:  # a scan is one unit at a time; more would only load the disks
            t0 = time.monotonic()
            # ionice/nice as over SSH: the host is a file server with users on it.
            proc = subprocess.Popen(
                ["ionice", "-c", "2", "-n", "7", "nice", "-n", "19", sys.executable, "-I", "-u", WALKER],
                stdin=sock.fileno(), stdout=sock.fileno(),
                env={"GADGET_WALKER_ROOTS": ROOTS, "PATH": "/usr/bin:/bin"})
            rc = proc.wait()
        log("%s: walker exited %d after %.0fs" % (peer, rc, time.monotonic() - t0))


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    # PID 1 in its container gets no default action for SIGTERM.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    key()  # fail at start, not at the first scan, if the key can't be read
    log("walker protocol %d, roots %s, port %d" % (PROTOCOL, ROOTS, PORT))
    Server(("", PORT), Handler).serve_forever()
