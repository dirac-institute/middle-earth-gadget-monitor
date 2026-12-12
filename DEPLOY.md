# Deploying gadget-monitor

Target: a Rocky VM on UW DiRAC infrastructure with `/service/shire` mounted
and a separate local partition on `/local`. The VM's reverse proxy handles TLS
and forwards to `127.0.0.1:8080`.

## First deployment

```bash
git clone <this repo> /root/middle-earth-gadget-monitor
cd /root/middle-earth-gadget-monitor
sudo ./init.sh            # see "Seeding local state" below
podman compose up -d --build
```

On the very first deployment there is no backup yet, so `init.sh` stops and
asks for `--fresh`:

```bash
sudo ./init.sh --fresh
```

Then verify:

```bash
podman ps                                   # eleven gadget-monitor-* containers, Up
podman logs gadget-monitor-collector        # "<host>: agent up ..." for arnor, gondor, shire
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/api/health   # 200, through the SAML gate
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8083/   # 200, router without the gate
```

Open the site, check that the **Hosts overview** dashboard shows data for
every host, and that the **Last backup** tile on **Gadget collector
internals** shows an age under an hour.

## What each piece does

| File | Role |
|---|---|
| `service.conf` | Service account name, uid and gid (astro-gadget). The single source of truth; everything else reads it via `.env` |
| `init.sh` | Host-level setup only: podman (and making its restart service wait for NFS at boot), the service account, SSH hardening, `/local` and shire directories, the Grafana admin password, `.env`, seeding/restoring local state, and (over SSH on arnor) the conda probe's environments |
| `compose.yaml` | The eleven containers and their mounts |
| `systemd/podman-restart.service.d/` | systemd drop-in that `init.sh` copies to `/etc/systemd/system/`, so the containers start only after the NFS mounts at boot (see "Boot order") |
| `collector/` | Collector image: `collector.py` (VictoriaMetrics writer, SSH key, startup) and one module per kind of probe: `ssh_checks.py` (persistent SSH sessions, check scheduler), `ssh_login.py` (login probe), `websites.py` (website probe), `postgres.py` (PostgreSQL servers), `jupyterhub.py` (JupyterHubs), `service_vms.py` (service VM resources), `metrics_storage.py` (metrics database size and free space on `/local`), `logs.py` (log freshness per service, VictoriaLogs' counters); plus the agent, checks and config copied in |
| `agent/agent.py` | Remote agent, sent to each target over the SSH session. Python 3.9, stdlib only |
| `checks/*.sh` | One check per file (see README.md, "Adding a check") |
| `config/hosts.toml` | Hosts to monitor |
| `config/websites.toml` | Websites the collector fetches from this VM (see README.md, "Websites") |
| `config/postgres.toml` | PostgreSQL servers the collector probes from this VM (see README.md, "PostgreSQL servers") |
| `config/jupyterhubs.toml` | JupyterHubs the collector probes from this VM (see README.md, "JupyterHubs") |
| `config/service_vms.toml` | Service VMs whose monitor the collector polls (see README.md, "Service VMs") |
| `conda/` | Conda probe: `environment.yml`, `setup.sh` (builds a location, run by `init.sh`); the probe itself is `checks/conda.sh` |
| `config/known_hosts` | Pinned SSH host keys for the targets |
| `grafana/` | Grafana image: provisioned datasource and dashboards, entrypoint that syncs the admin password and makes the Logs organization, VictoriaLogs datasource plugin, dashboard generators (`gen_hosts_overview.py`, `gen_websites.py`, `gen_postgres.py`, `gen_jupyterhub.py`, `gen_service_vms.py`, `gen_collector_internals.py`, `gen_metrics_storage.py`, `gen_nfs_server.py`, `gen_users.py`, sharing `user_usage.py`) |
| `monitoring/` | Service VM monitor image and its compose settings (`monitoring/compose.yaml`, pulled into `compose.yaml` with `extends`): this VM's CPU, memory and disks on port 9110. The same folder goes into other service repos; see `monitoring/README.md` |
| `disk_tracker/` | Disk tracker image: `tracker.py` (daily incremental scan into one SQLite database per target, metrics), `walker.py` (sent to the host: stats the directories it is sent, lists the changed ones and lstats the files of the others; Python 3.9, stdlib only), `query.py` (asks a database); `server/` (the walker server, run as root on shire itself, not part of this stack); config in `config/disk_tracker.toml`. See README.md, "Disk tracker" |
| `router/` | Router image (httpd): `httpd.conf` routes Grafana, log ingestion and the reports; `entrypoint.sh` reads the log credentials off shire into its tmpfs |
| `goaccess/` | GoAccess image: `reports.sh`, the per-service report loop and `rebuild` |
| `LOGS.md`, `MCP.md`, `.mcp.json` | Querying the logs (and the contract with the service VMs); connecting AI assistants to the logs and metrics MCP servers; the two servers registered for Claude Code |
| `tests/` | `contract_test.sh` and its fixture: the log pipeline against the contract |
| `saml/` | SAML gate image: UW NetID login and per-path rules (`rules.conf`), in front of the router. All of who may see what, NetIDs included, is in `rules.conf`. See `saml/README.md` |
| `backup/` | Backup image: `backup-loop.sh` (scheduler), `backup-once.sh`, `restore.sh`, vmbackup/vmrestore binaries |
| `dev-startup.sh` | Local development with Docker |
| `tools/` | Checking dashboards from the VM: `panel_data.py` (what each panel would draw, as text), `screenshot.sh` (PNG of a panel or dashboard); `logs_ingest_user.sh` (log senders), `saml_sp_key.sh` (the SAML gate's key, once). Not deployed; see README.md, "Checking a dashboard", and `saml/README.md` |

## Containers

| Container | Image | Data | Network |
|---|---|---|---|
| `gadget-monitor-vm` | `victoriametrics/victoria-metrics` (pinned) | `/local/gadget-monitor/vm` | compose network only |
| `gadget-monitor-router` | built from `router/` (httpd) | none (log credentials read into its tmpfs at start) | from the gate; `127.0.0.1:8083` for tools on this VM |
| `gadget-monitor-vl` | `victoriametrics/victoria-logs` (pinned) | `/local/gadget-monitor/vl` | compose network only |
| `gadget-monitor-grafana` | built from `grafana/` | `/local/gadget-monitor/grafana` | compose network (through the gate and the router) |
| `gadget-monitor-goaccess` | built from `goaccess/` | `/local/gadget-monitor/goaccess` | compose network |
| `gadget-monitor-saml` | built from `saml/` | none (its SP key is copied to `/dev/shm` at start) | `127.0.0.1:8080`, the way in |
| `gadget-monitor-mcp-logs` | `victoriametrics/mcp-victorialogs` (pinned) | none | `127.0.0.1:8081` |
| `gadget-monitor-mcp-metrics` | `victoriametrics/mcp-victoriametrics` (pinned) | none | `127.0.0.1:8082` |
| `gadget-monitor-collector` | built from `collector/Dockerfile` | none (the SSH key is copied to its tmpfs at start) | outbound SSH |
| `gadget-monitor-backup` | built from `backup/` | `/local/gadget-monitor`, shire `backup/` | compose network |
| `gadget-monitor-disk-tracker` | built from `disk_tracker/Dockerfile` | shire `disk-tracker/` | outbound SSH (or to the walker server on shire, port 9120), compose network |
| `gadget-monitor-service-vm` | built from `monitoring/` | none (the VM's `/` read-only at `/host`) | port 9110 on every interface |

All eleven run as astro-gadget (uid 1734450). That is required to read the
secrets and write the backups on shire, which is exported with
`root_squash`.

## Updating

After pulling changes (new checks, dashboard edits, code changes):

```bash
git pull
sudo ./init.sh                                  # safe to re-run; refreshes .env
podman compose up -d --build --force-recreate
```

**`--force-recreate` matters.** podman-compose rebuilds the images with
`--build` but does not replace running containers whose image changed unless
you also pass `--force-recreate`.

The database and Grafana state live on `/local`, so recreating containers
loses nothing. Restarting the collector reconnects to every host within a
second or two. The agents from the old sessions exit when their session
closes.

## Storage and size budget

| What | Where | Bound |
|---|---|---|
| Live database | `/local/gadget-monitor/vm` | One year retention; series caps (20k per hour, 50k per day). The backup refuses to copy anything if it grows past 4.5 GiB |
| Grafana state | `/local/gadget-monitor/grafana` | small |
| Web logs | `/local/gadget-monitor/vl` | 365 days, capped at 6 GiB (oldest days dropped) |
| Backups | `/service/shire/gadget-monitor/backup/{latest,daily,vl}` | 2 × the live database, plus about 1 × the logs. The logs aren't copied if that would pass 9.5 GB |
| Disk tracker databases | `/service/shire/gadget-monitor/disk-tracker` (nothing on `/local`) | Per target, one database, `<name>.sqlite`, updated in place by each scan (about 550 bytes per directory, file names included; deleting it makes the next scan list everything again). During a scan its WAL file beside it grows with what the scan changes: as big as the database during the first scan, small after (README.md, "Disk tracker"). Outside the 10 GB budget (PLAN.md) |

Today the database is a few MB. Growth comes from the number of distinct
series, not from depth of history (see README.md, "Adding a check"). The
**Storage** tile on the dashboard shows both sizes, and the **Gadget metrics
storage** dashboard shows the database against the `/local` partition, with
a projection of when it would fill (README.md, "Gadget metrics storage").

## Backups

The backup container runs `backup-once.sh` every hour at minute 7:

1. It refuses unless `/local/gadget-monitor/.seeded` exists, and refuses if
   the database is over 4.5 GiB.
2. `vmbackup` takes an instant snapshot and copies only the changed files to
   `backup/latest/vm`.
3. `grafana.db` is copied consistently with SQLite `.backup`.
4. `BACKUP_COMPLETE` is written last. It is removed before a copy starts, so
   a half-written copy is never mistaken for a good one.
5. Once a day the same thing goes to `backup/daily/`, which gives one day of
   rollback if the live database is damaged.
6. The web logs: each VictoriaLogs day partition that changed since its last
   copy (today's, or an older one after a backfill) is snapshotted and
   `rsync`ed to `backup/vl/YYYYMMDD/`, with its own `BACKUP_COMPLETE`. Days
   VictoriaLogs has dropped (retention or its size cap) are removed from
   shire. This runs even if the metrics backup failed, and is refused if the
   logs plus the metrics backups would pass 9.5 GB. The **logs** value on
   **Last backup** shows its age.

A run that is still going (for example on a hung shire) causes the next one
to be skipped, and each run has a 45-minute timeout. Status is reported every
5 minutes as `gadget_backup_*` metrics.

To back up by hand:

```bash
podman exec gadget-monitor-backup /usr/local/bin/backup-once.sh
```

## Seeding local state and restoring

`init.sh` decides what to do based on `/local/gadget-monitor`:

| Local state | Backup on shire | `init.sh` does |
|---|---|---|
| has `.seeded` | any | nothing (normal re-run) |
| empty | `latest/BACKUP_COMPLETE` exists | restores it and the logs' complete days, and writes `.seeded` |
| empty | nothing at all | stops; re-run with `--fresh` for a first deployment |
| empty | something, but `latest` incomplete | stops; try `--restore-from=daily` |
| empty | shire unreachable | stops; never starts fresh by accident |
| has data, no `.seeded` | any | stops; needs a person to look |

`.seeded` is the safety catch. Without it, a new VM that came up empty would
back up an empty database over the good history.

**New VM, or the VM's disk was lost.** Clone the repo and run `init.sh`
(it restores `latest` automatically), then `podman compose up -d --build`.
At most about an hour of data is lost.

**Damaged local database:**

```bash
podman compose down
mv /local/gadget-monitor /local/gadget-monitor.broken
sudo ./init.sh                       # or --restore-from=daily
podman compose up -d
```

**Damaged logs only** (VictoriaLogs won't start, or its data is gone, while
the metrics are fine): restore just the logs, with only VictoriaLogs stopped.
`restore.sh vl` copies every complete day from `backup/vl` and skips a day
whose copy was interrupted.

```bash
podman stop gadget-monitor-vl
mv /local/gadget-monitor/vl /local/gadget-monitor/vl.broken
sudo install -d -m 0750 -o astro-gadget -g astro-gadget /local/gadget-monitor/vl
podman run --rm --user "$(id -u astro-gadget):$(id -g astro-gadget)" \
    -v /local/gadget-monitor:/data:z \
    -v /service/shire/gadget-monitor/backup:/shire:ro \
    localhost/gadget-monitor/backup:latest /usr/local/bin/restore.sh vl
podman start gadget-monitor-vl
```

Logs that arrived after the last hourly copy are lost from VictoriaLogs; the
service VMs still have their last 30 days of raw files, which `logship
backfill` can send again (LOGS.md).

## Verifying a deployment

1. `podman ps`: eleven containers `Up`. Run it again a minute later and check
   the uptimes haven't reset.
2. `podman logs gadget-monitor-collector`: `agent up` for every host, with
   no repeated `connect failed`.
3. Dashboards: **Hosts overview** has data for every host; on **Gadget
   collector internals** every check is `OK` and every SSH session
   `Connected`. **Websites** shows every site `Up`, or a reason under
   "Failures by reason" that matches what a browser sees. **JupyterHub**
   shows both hubs `Up`, and the hub and proxy `Running` on both hosts.
   **Service VMs** shows the monitor `Up` for every VM in
   `config/service_vms.toml`.
4. On a target, `ps -u astro-gadget -f` (on shire, `ps -u astro-gadgetmon -f`)
   should show exactly one
   `python3 -I -u -c import sys;...` agent. On shire, while a disk tracker
   scan runs, there is one more (`...'disk-tracker-walker'...`, niced) and no
   other.
5. **Last backup** (Gadget collector internals) shows under an hour after the first `:07`.
6. `podman logs gadget-monitor-disk-tracker` lists the targets and, unless
   a scan finished less than a day ago, says `scanning` (or `carrying on`
   with one a restart stopped), then `done in` for each unit. The first
   scan of shire takes days, later ones much less; when it finishes the log says
   `done in`, and `query.py info`
   (README.md, "Disk tracker") shows it. `query.py` is copied to
   `/service/shire/gadget-monitor/disk-tracker/` at startup, with the
   database beside it mode `664`.
7. `podman logs gadget-monitor-saml` counts the rules, and
   `podman logs gadget-monitor-grafana` has no WARNING. Opening the site
   gets UW's login page, then Grafana as its anonymous Viewer;
   `/?orgId=2` opens the Logs organization as your NetID if you are on its
   rules in `saml/rules.conf`, and 403 if not. The same goes for
   `/reports/` and the Users (admin) dashboard.
8. Logs: `podman logs gadget-monitor-grafana` also says `Logs organization
   (id N) has the VictoriaLogs datasource`, and `podman logs
   gadget-monitor-router` counts the senders and says `/mcp` and
   `/mcp-metrics` are open (otherwise a WARNING names the secret it
   couldn't read). `https://<host>/mcp` and `https://<host>/mcp-metrics`
   answer 404 without their tokens; with them, the `initialize` call in
   `MCP.md` answers (`VictoriaLogs`, `VictoriaMetrics`). With a
   temporary sender, `tests/contract_test.sh` passes (CLAUDE.md, "Testing").
   On Gadget collector internals, **Logs probe** is `OK`.
9. Reboot the VM. Afterwards `podman ps` shows all eleven containers again,
   because `podman-restart.service` is enabled by `init.sh`, and
   `journalctl -b` shows the NFS mounts mounted before `podman-restart`
   started (see "Boot order" below).

## Boot order

`restart: unless-stopped` only brings the containers back after a reboot
because `init.sh` enables `podman-restart.service`. By default that unit
waits only for the network, not for NFS. Six containers (router, grafana, saml,
collector, backup, disk-tracker) bind-mount paths on `/service/shire`. If
one starts before the share is mounted, it fails; that fails the whole
`podman-restart.service`, and systemd then kills the other containers'
`conmon`, so podman loses track of them too. The monitoring would be down
with nothing to raise an alarm. This happened on middle-earth-gpu after a
reboot on 2026-11-19.

So `init.sh` installs the repo's
`systemd/podman-restart.service.d/10-wait-for-network-mounts.conf` as a
drop-in at
`/etc/systemd/system/podman-restart.service.d/10-wait-for-network-mounts.conf`.
It orders the unit after `remote-fs.target`, which systemd reaches once every
network mount in `/etc/fstab` is mounted, so it covers `/service/shire` and
any other share without listing them. It is `Wants=`, not `Requires=`: if a
mount fails, podman still tries to start the containers, as it would without
the drop-in. `init.sh` stops if `systemctl show -p After
podman-restart.service` doesn't list `remote-fs.target` afterwards. To change
it, edit the file in the repo and re-run `init.sh`, not the copy under `/etc`.

systemd leaves `nofail` and `noauto` fstab entries out of `remote-fs.target`,
and doesn't know about shares mounted by autofs or by hand, so boot won't wait
for those.

If containers are missing after a boot, check
`systemctl status podman-restart.service` and `journalctl -b -u podman-restart`.
`journalctl -b` should show the NFS mounts (`service-shire.mount` and any
others) mounted, and `Reached target remote-fs.target`, before
`Starting podman-restart.service`.

## Troubleshooting

| Symptom | Look at |
|---|---|
| A host shows SSH `Down` | `podman logs gadget-monitor-collector`. "Host key verification failed" means the target's host key changed; update `config/known_hosts` once you're sure it's legitimate. "Permission denied" means the key or account on the target. Timeouts are network problems |
| A check is `FAIL` | Open **Gadget collector internals → Check outcome by reason**. `error`: run the check by hand (README.md). `timeout`: the check is too slow, or something it touches is hanging. `skipped_running`: a previous run is stuck and can't be killed, which almost always means hung NFS on the target |
| `ssh_login` slow or `FAIL` | The **Login stages** panel shows where the time goes. Slow `auth` usually means the directory service (LDAP/sssd) or the NFS home directory (`authorized_keys` lives there). Slow `shell` points at the home directory or login scripts. The persistent sessions keep collecting the other checks either way |
| NFS queue wait high | **NFS queue wait by operation** shows which calls are waiting. High WRITE queue wait alone usually means a large write burst (the client is throttling itself); everything rising together points at the server or network. Check **Round-trip time** too. NFS graphs going blank while `nfs` stays OK means no calls finished on that filesystem: idle, or hung |
| Gaps without failures | The collector itself was down: `podman ps`, `podman logs` |
| **Last backup** growing (Gadget collector internals) | `podman logs gadget-monitor-backup`. `REFUSED` explains itself; otherwise check that shire is mounted and writable by astro-gadget |
| UW's login page says the site isn't known, or the gate's log shows a signature error | The site isn't registered with UW's IdP yet, or UW changed its certificate: `saml/README.md`, "Registering with UW". Meanwhile `http://127.0.0.1:8083` on this VM has everything without a login |
| A Grafana page is broken or empty, often after a Grafana upgrade, and the gate's log shows 403 for a path | Every path is listed in `saml/rules.conf` and the rest is denied, so a path Grafana started using isn't on the list yet. Add it to a Grafana rule there and run `podman compose up -d --build saml` |
| Someone gets 403 on the Logs organization, the reports or the Users (admin) dashboard | Their NetID isn't on that rule in `saml/rules.conf`; the gate's log shows the 403 and the user. Add it there and run `podman compose up -d --build saml` |
| The Logs organization opens as the main one, or Grafana's log says `organization ID does not exist` | The Logs organization isn't number 2, which `GF_USERS_AUTO_ASSIGN_ORG_ID` in `compose.yaml` and the `org=2` rules assume; Grafana's log has a WARNING saying which number it is. Change both to that number |
| A service's **Time since last log record** keeps climbing | The service stopped sending. On its VM, `podman logs` of its logship container: `401` means its password (`tools/logs_ingest_user.sh list` here, its secret file there); connection errors, this VM or its proxy. Here, `podman logs gadget-monitor-router` shows each POST and its status |
| Records sent but not in VictoriaLogs | **Log rows ingested and dropped** says why: `too_old`/`too_new` timestamps outside the window, `invalid_request` a line that isn't JSON. `podman logs gadget-monitor-vl` names the offending line |
| A GoAccess report is stale | `podman logs gadget-monitor-goaccess`. Late records only appear after the 03:30 rebuild; `podman exec gadget-monitor-goaccess rebuild <service>` rebuilds now |
| Can't log in as admin | Log in at `/login` (through the gate, after your NetID) as `admin`. The password is re-applied from shire on every Grafana start: `sudo -u astro-gadget cat /service/shire/gadget-monitor/secrets/grafana-admin-password` |

## VM infrastructure notes

- **SELinux** is currently permissive. Local mounts are labelled with `:z`,
  so switching to enforcing should work for those. The shire mounts are NFS
  and can't be relabelled: if enforcing, run `setsebool -P virt_use_nfs 1`.
- **The service account** is in `/etc/passwd` on this VM, and is an LDAP
  account with an NFS home on the targets. The persistent-session design
  exists because of that NFS home (see PLAN.md).
- **If shire hangs while containers are starting** (for example at boot),
  the containers that mount it (router, grafana, collector, backup,
  disk-tracker) can't start
  until it recovers. Once running, only the backup container touches shire.
