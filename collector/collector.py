"""gadget-monitor collector.

Runs the probes and pushes everything they measure to VictoriaMetrics. Each
kind of probe lives in its own module:

  ssh_checks  scheduled checks (checks/*.sh) over one persistent SSH session
              per host, and that session's health metrics
  ssh_login   times a fresh interactive SSH login to each host
  websites    fetches each URL in config/websites.toml from this VM
  postgres    liveness and metrics of each server in config/postgres.toml
  globus      health of each Globus Connect Server node in config/globus.toml
  jupyterhub  whether each hub in config/jupyterhubs.toml answers, and how fast
  service_vms CPU, memory and disks of each VM in config/service_vms.toml
  storage     the size of the metrics database and the disk it lives on
  logs        whether each service VM is still sending web server logs, and
              the size of the logs database

This module holds what they share: the VictoriaMetrics writer, the SSH key and
ssh client arguments, and main(), which starts them all.
"""

import asyncio
import logging
import os
import time
import tomllib
import urllib.request
from pathlib import Path

SRV = Path("/srv")
HOSTS_FILE = SRV / "config" / "hosts.toml"
KNOWN_HOSTS = SRV / "config" / "known_hosts"
KEY_SRC = Path("/run/secrets/ssh-key")
KEY_COPY = Path("/dev/shm/gadget-ssh-key")
VM_URL = os.environ["GADGET_VM_URL"]

HOST_OFFSET_S = 10
MAX_BUFFERED_LINES = 200_000

log = logging.getLogger("collector")


def ssh_args(host, *extra):
    """Common ssh client arguments: our key only, pinned host keys, no prompts."""
    return [
        "ssh", "-F", "/dev/null",
        "-i", str(KEY_COPY),
        "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={KNOWN_HOSTS}",
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", "ConnectTimeout=30",
        *extra,
        f"{host.user}@{host.address}",
    ]


def fmt_labels(labels):
    inner = ",".join(f'{k}="{v}"' for k, v in labels.items())
    return "{" + inner + "}" if inner else ""


class Writer:
    """Buffers import lines and pushes them to VictoriaMetrics, retrying."""

    def __init__(self):
        self.buf = []
        self.wake = asyncio.Event()

    def add(self, lines):
        self.buf.extend(lines)
        if len(self.buf) > MAX_BUFFERED_LINES:
            drop = len(self.buf) - MAX_BUFFERED_LINES
            log.warning("write buffer full; dropping %d oldest lines", drop)
            del self.buf[:drop]
        self.wake.set()

    def metric(self, name, labels, value, ts_ms=None):
        ts_ms = ts_ms or int(time.time() * 1000)
        self.add([f"{name}{fmt_labels(labels)} {value} {ts_ms}"])

    @staticmethod
    def _post(body):
        req = urllib.request.Request(f"{VM_URL}/api/v1/import/prometheus", data=body, method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()

    async def run(self):
        while True:
            await self.wake.wait()
            self.wake.clear()
            while self.buf:
                batch = self.buf[:10_000]
                try:
                    await asyncio.to_thread(self._post, ("\n".join(batch) + "\n").encode())
                except Exception as e:
                    log.warning("push to VictoriaMetrics failed (%s); retrying in 10s", e)
                    await asyncio.sleep(10)
                    continue
                del self.buf[:len(batch)]

async def install_key():
    """Copy the key off NFS once, so reconnects never depend on shire."""
    while True:
        try:
            data = await asyncio.wait_for(asyncio.to_thread(KEY_SRC.read_bytes), 30)
            break
        except Exception as e:
            log.error("cannot read SSH key %s (%s); retrying in 60s", KEY_SRC, e)
            await asyncio.sleep(60)
    fd = os.open(KEY_COPY, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


async def main():
    # Imported here, not at the top: they import from this module.
    import globus
    import jupyterhub
    import logs
    import metrics_storage
    import postgres
    import service_vms
    import ssh_checks
    import ssh_login
    import websites

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    checks = ssh_checks.load_checks()
    cfg = tomllib.loads(HOSTS_FILE.read_text())
    writer = Writer()
    hosts = [ssh_checks.Host(h, cfg["user"], checks, i * HOST_OFFSET_S, writer)
             for i, h in enumerate(cfg["host"])]
    log.info("checks: %s", ", ".join(f"{c.name}({c.interval}s)" for c in checks.values()))
    log.info("hosts: %s", ", ".join(h.name for h in hosts))
    sites = websites.load_websites(writer)
    log.info("websites: %s", ", ".join(s.site for s in sites))
    pg_servers = postgres.load_postgres(writer)
    log.info("postgres servers: %s", ", ".join(s.name for s in pg_servers))
    globus_nodes = globus.load_globus(writer)
    log.info("globus nodes: %s", ", ".join(s.name for s in globus_nodes))
    hubs = jupyterhub.load_jupyterhubs(writer)
    log.info("jupyterhubs: %s", ", ".join(h.name for h in hubs))
    vms = service_vms.load_service_vms(writer)
    log.info("service VMs: %s", ", ".join(m.name for m in vms))
    tasks = [asyncio.create_task(writer.run())]
    # Websites, postgres servers, globus nodes, hubs and service VMs don't
    # need the SSH key; start them before waiting on shire for it.
    tasks += [asyncio.create_task(s.probe_loop())
              for s in sites + pg_servers + globus_nodes + hubs + vms]
    tasks.append(asyncio.create_task(metrics_storage.metrics_storage_loop(writer)))
    tasks.append(asyncio.create_task(logs.logs_loop(writer)))
    await install_key()
    for h in hosts:
        for loop in (h.connection_loop, h.ping_loop, h.status_loop, h.schedule_loop):
            tasks.append(asyncio.create_task(loop()))
        if h.login_probe:
            tasks.append(asyncio.create_task(ssh_login.login_probe_loop(h)))
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    # Run as a script, this file is __main__; the probe modules import it as
    # "collector". Import it under that name too, so there is one copy.
    import collector
    asyncio.run(collector.main())
