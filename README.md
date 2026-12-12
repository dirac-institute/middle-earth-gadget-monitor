# gadget-monitor

Monitoring for the `arnor` and `gondor` JupyterHub/compute hosts on UW DiRAC
infrastructure, and for `shire`, the NFS server they share. Small check scripts run on the targets over persistent SSH
sessions every 5 minutes; results go into VictoriaMetrics and are graphed in
Grafana. Everything runs in containers on one VM and deploys with:

```bash
sudo ./init.sh
podman compose up -d --build
```

The dashboards are at the VM's URL (the VM's reverse proxy terminates TLS and
forwards to `127.0.0.1:8080`). Anyone can view; there is one `admin` account
whose password is on shire (see `SECRETS.md`). The service VMs also send their
Apache logs here, for traffic reports and queries (see "Logs" below).

## Documents

| File | What it covers |
|---|---|
| `DEPLOY.md` | Deploying, updating, backups and restore, verifying, troubleshooting |
| `SECRETS.md` | The SSH key, Grafana password and log credentials on `/service/shire`, and who can read them |
| `LOGS.md` | Querying the service VMs' web logs (LogsQL, MCP, Grafana), and the interface contract with the service VMs |
| `MCP.md` | Connecting an AI assistant (claude.ai, ChatGPT, Claude Code) to the logs and the metrics |
| `PLAN.md` | Design: why the pieces are shaped the way they are, and the size budget |
| `CLAUDE.md` | Notes for coding agents: testing against the live stack, what never to deploy live, GitHub rules |
| `monitoring/README.md` | The service VM monitor container (a VM's CPU, memory and disks), and how to add it to another service's repo |
| `nightly/README.md` | Nightly agent that works open issues into PRs, one session per issue: setup, watching a session (`claude attach`), logs |

## How it works

```
 arnor, gondor, shire               this VM (podman compose)
 ┌──────────────┐   one SSH session   ┌───────────┐  import  ┌─────────────────┐
 │ remote agent │◄═══════════════════►│ collector ├─────────►│ victoriametrics │◄── grafana ◄── front :8080
 │ (python3)    │   per host, kept    └───────────┘          └────────▲────────┘
 └──────────────┘   open; checks sent                          snapshot │
                    each cycle                                 ┌────────┴─┐
                                                               │  backup  ├──► /service/shire
                                                               └──────────┘
```

- The **collector** keeps one SSH session per host open permanently. The
  session runs a small Python **agent** (`agent/agent.py`), sent over stdin at
  connect time, so nothing is installed on the targets. Each cycle the
  collector sends the due check scripts to the agent, which runs them with a
  timeout and returns their output. A normal cycle opens no new SSH
  connection and never touches the NFS home directory on the targets.
- **VictoriaMetrics** stores the data on the VM's local disk
  (`/local/gadget-monitor`) for one year (see PLAN.md, "Retention").
- **Backups** go to `/service/shire/gadget-monitor/backup` every hour (plus a
  daily copy of the metrics), and `init.sh` restores from them on a new VM.
  The web logs in VictoriaLogs are backed up there too, one copy per day.
- **Grafana** has provisioned "Hosts overview", "Websites", "Postgres",
  "Globus", "JupyterHub", "Service VMs", "Gadget collector internals" and
  "Gadget metrics storage" dashboards. Hosts overview is the landing page and shows
  only the hosts; whether the monitor itself is working (check status, SSH
  sessions, backups) is on Gadget collector internals, linked from its
  toolbar. Grafana is reached through **front**, an httpd front door that
  also takes in the service VMs' logs (see "Logs").
- The **disk tracker** (`disk_tracker/`, its own container) is a companion
  rather than a probe: once a day it walks a big shared directory tree
  (`/astro/store/shire`) and writes a SQLite database of space by
  directory and owner. See "Disk tracker" below.

## Adding a check

A check is one file in `checks/`. It runs on every host in
`config/hosts.toml`, unless the check has a `# hosts:` line (then only on
those hosts) or a host lists its `checks` explicitly.

```bash
#!/bin/bash
# interval: 300
# timeout: 30
# hosts: gondor          (optional; omit to run on every host)
# One-line description of what this measures.
awk '...' /proc/something
```

Rules:

1. **Print Prometheus text format** on stdout: `metric_name{label="value"} 123`,
   one sample per line. Comments (`#`) and blank lines are ignored. Do not
   print timestamps; the agent records when the check started.
2. **Don't set `host` or `check` labels.** The collector adds them, and drops
   lines that try.
3. **Never use unbounded values as labels**: no PIDs, job or session IDs.
   Every distinct label combination is a new series stored for a year, and
   series count is the main threat to the size budget. More than 500 lines
   per run are dropped. The one deliberate exception is `user` in the `users`
   checks: it is bounded by the hosts' accounts (~800), not by time.
4. **Be cheap and safe on a struggling host.** Prefer reading `/proc` and
   `/sys` to running tools. Don't touch NFS unless that is what the check is
   testing, and then give it a short timeout. Checks run unprivileged as
   astro-gadget, from `/`, with a minimal environment (`PATH`, `LC_ALL=C`).
5. **Exit 0** on success. A non-zero exit is recorded as an error and the
   output is discarded.
6. **Use the counter pattern for rates.** Report raw counters (like
   `gadget_cpu_seconds_total`) and compute rates in Grafana, rather than
   sampling twice inside the check.
7. **Name things consistently.** Use the `node_exporter` name when the meaning
   is identical (`node_load1`); otherwise prefix with `gadget_` and put the
   unit in the name (`_bytes`, `_seconds`, `_total` for counters).

To try a check by hand from the VM:

```bash
podman exec -i gadget-monitor-collector ssh -T -F /dev/null -i /dev/shm/gadget-ssh-key \
    -o UserKnownHostsFile=/srv/config/known_hosts \
    astro-gadget@arnor.astro.washington.edu 'bash -s' < checks/mycheck.sh
```

On shire the login is `astro-gadgetmon@shire.astro.washington.edu` (the
host's `user` in `config/hosts.toml`). shire runs only the checks listed for
it there, so add a new check to that list if it applies to shire too.

Then rebuild the collector (see "Updating" in `DEPLOY.md`) and add a panel.
The dashboard is generated by `grafana/gen_hosts_overview.py`. Edit that and
regenerate the JSON, or build the panel in the UI, export it, and fold it
back into the generator.

Graphs of a capacity (memory, swap, GPU memory, disk space, inodes) show
used as a solid line against the total as a dashed line of the same color,
in data units rather than percent, so the resource runs out where the two
lines meet. Used is total minus whatever free figure the source gives
(MemAvailable, the space users can still write, ...). Stat tiles can still
show a percent.

## Checking a dashboard

Two tools in `tools/` answer "does this panel show what I expect?" from the
VM, without a browser. Both read the live Grafana on `127.0.0.1:8080` as the
anonymous viewer; add `--admin` for the Admin folder (the password is read
from shire with `sudo -u astro-gadget`). Deploy the dashboard first: they
show what Grafana is serving, not the JSON in your checkout.

**Start with `tools/panel_data.py`.** It runs each panel's own queries
through Grafana, as the browser would, and prints one line per series:

```console
$ tools/panel_data.py gadget-hosts-overview "load average" --from now-1h --var host=gondor
Hosts overview (gadget-hosts-overview), now-1h to now; host=gondor

[8] Load average (timeseries)
  A 'gondor 1m' {check="load", host="gondor"}: 13 pts, 13 non-null, min 3.28 max 3.93 last 3.28
  B 'gondor 5m' {check="load", host="gondor"}: 13 pts, 13 non-null, min 3.44 max 3.69 last 3.44
```

The title filter is a case-insensitive substring; leave it out for every
panel. Template variables default to the dashboard's (All); repeated panels
are listed once per value; collapsed rows are included. Variables are written
into queries the way Grafana writes them (All as the variable's `allValue`,
values of a multi-value variable regex-escaped, even a single one) and the
panel's minimum interval is applied, so a query that comes up empty in
Grafana comes up empty here too. `NO DATA` is what a
viewer sees as "No data", and query errors print as `ERROR`. Stat and table
panels show `(instant)` for their current-value query. It is stdlib Python
and takes well under a second.

**Then, if layout matters, `tools/screenshot.sh`** writes a PNG of one panel
(`d-solo` page, 1000x500) or the whole dashboard (kiosk mode, as tall as the
dashboard) in Pacific time, and prints how often "No data" is shown:

```bash
tools/screenshot.sh gadget-hosts-overview "GPU util" --from now-6h
tools/screenshot.sh gadget-hosts-overview 16 --var host=gondor   # a repeated panel, by id
tools/screenshot.sh gadget-hosts-overview                        # everything
```

The panel argument is an id or a unique piece of the title; run it with no
arguments for all options. It runs headless Chromium in a throwaway
container (`localhost/gadget-monitor-tools/screenshot`, ~2.5 GB, built from
`tools/screenshot/` on first use) and takes a few seconds. Collapsed rows
stay collapsed on the full page, and tables only show the rows that fit;
screenshot those panels by id.

**For agents:** read the PNG with the Read tool. A full dashboard image costs
far more context than a panel, so look at it through a subagent: give it the
path and specific questions ("which panels show No data, a spinner or an
error?", "are both hosts' lines visible in X?") and have it answer in a few
lines. On the Admin dashboard, tell it not to repeat usernames.

## Current checks

| Check | Metrics |
|---|---|
| `cpu` | `gadget_cpu_seconds_total{mode}` (all cores combined), `gadget_cpu_count` |
| `load` | `node_load1`, `node_load5`, `node_load15` |
| `memory` | `node_memory_{MemTotal,MemFree,MemAvailable,SwapTotal,SwapFree}_bytes` |
| `gpu` (gondor only, every minute) | `gadget_gpu_memory_{total,free}_bytes{gpu}`, `gadget_gpu_utilization_percent{gpu}`, `gadget_gpu_utilization_max_percent{gpu}`, `gadget_gpu_processes{gpu}` |
| `nfs` | `gadget_nfs_{ops,queue_seconds,rtt_seconds,execute_seconds}_total{fs,op}`, `gadget_nfs_volumes{fs}`, `gadget_nfs_rpc_{calls,retransmissions}_total` |
| `procs` (every minute) | `gadget_processes{state}`, `gadget_nfs_state_manager_threads` |
| `rdma` | `node_infiniband_state_id{device,port}`, `node_infiniband_physical_state_id{device,port}`, `gadget_rdma_hw_counter_total{device,port,counter}` |
| `vmstat` | `node_vmstat_{allocstall_*,pgscan_direct,pgsteal_direct,pgscan_kswapd,pgsteal_kswapd,oom_kill}` |
| `users` | `gadget_user_cpu_seconds_total{user}`, `gadget_user_memory_bytes{user}`, `gadget_user_processes{user}` |
| `jupyterhub` | `gadget_jupyterhub_processes{process}` (see "JupyterHubs") |
| `nfsd` (shire only, every minute) | `gadget_nfsd_ops_total{op}`, `gadget_nfsd_rpc_{calls,bad_calls}_total`, `gadget_nfsd_requests_total{transport}`, `gadget_nfsd_tcp_connections_total`, `gadget_nfsd_{read,write}_bytes_total`, `gadget_nfsd_threads{state}`, `gadget_nfsd_threads_configured`, `gadget_nfsd_{packets_arrived,threads_woken,threads_timedout}_total` (see "NFS server") |
| `nfsd_delegations` (shire only, every minute) | `gadget_nfsd_delegations{fs,type}`, `gadget_nfsd_delegations_breaking{fs}`, `gadget_nfsd_delegated_files_shared{fs}` |
| `nfsd_clients` (shire only, every minute) | `gadget_nfsd_client_{read_bytes,write_bytes,stale_filehandles}_total{fs,export,client}`, `gadget_nfsd_client_connections{client,transport}` |
| `nfs_disks` (shire only) | `node_disk_*{device,fs,level}` (node_exporter names), `gadget_xfs_{log_forces,log_force_sleeps,log_writes,log_space_waits,inode_cache_misses,read_calls,write_calls}_total{fs}`, `node_filesystem_{size,avail}_bytes{fs}`, `node_filesystem_files{,_free}{fs}` |
| `disk_space` | `node_filesystem_{size,avail}_bytes{mountpoint}` for `/` and `/local` |
| `users_gpu` (gondor only, every minute) | `gadget_user_gpu_memory_bytes{user}`, `gadget_user_gpu_percent{user}` |
| `conda` (arnor and gondor; see "Conda probe") | `gadget_conda_seconds{env,stage,package}`, `gadget_conda_success{env}` |

**`gpu`** makes one `nvidia-smi -q` call. GPU utilization is bursty and the
driver keeps no cumulative busy counter, so the check reports the average and
peak of the driver's own samples over the ~14 s before each run; running every
minute covers about a quarter of the time. Memory-bandwidth utilization,
power, temperature, throttling and ECC are available from the same call but
deliberately not collected.

**`nfs`** reads the kernel's NFS client counters from `/proc/self/mountstats`
(cumulative since mount; reading them never touches the network). `fs` is
`helios` (every helios mount summed: home directories and apps share one
filesystem), `shire` or `shiren` (separate storage on the same server). Other
NFS servers are ignored. Mounts sharing a superblock report identical
numbers, so each superblock is counted once; `gadget_nfs_volumes` is how many
were summed. `op` is READ, WRITE, GETATTR, LOOKUP, ACCESS, OPEN (including
OPEN_NOATTR), CLOSE, DELEGRETURN, TEST_STATEID, FREE_STATEID or OTHER. The
last three named are NFSv4 state management, kept apart because they
dominated the November 2026 outage (see `procs` below). Times:
- `queue`: waiting in the client before the call was sent;
- `rtt`: sent until the reply arrived;
- `execute`: the whole call.

Average per call over an interval is `rate(..._seconds_total) / rate(gadget_nfs_ops_total)`.
A call is only counted when it finishes, so a hung server shows as a gap in
these graphs rather than a spike. `gadget_nfs_rpc_*` are the client-wide
totals from `/proc/net/rpc/nfs`, for every NFS server.

**`procs`**, **`rdma`** and **`vmstat`** were added after the November 2026
NFS outage (#28), in which Jupyter kernels hung in uninterruptible sleep, a
client looped on NFSv4 state recovery and the RoCE links to shire lost
packets. Each reads `/proc` or `/sys` only and needs no root:
- `procs` counts processes (not threads) by the first letter of their state
  (always R, S, D and Z; others when present), and the NFSv4 client's
  `<server address>-manager` kernel threads. A manager thread exists only
  while the client recovers state from a server, so normally the count is
  0; one at sample after sample means recovery is looping. It runs every
  minute to catch that.
- `rdma` reports every RDMA port's state (`node_infiniband_*_id`, the
  kernel's numbers: state 4 is ACTIVE, physical state 3 is Disabled) and
  thirteen of the adapter's hardware counters: eight errors
  (packet_seq_err, out_of_sequence, local_ack_timeout_err, roce_adp_retrans,
  roce_slow_restart_cnps, req_remote_access_errors, req_cqe_error and
  resp_cqe_error, on Hosts overview) and five for congestion and receive
  drops (np_cnp_sent, rp_cnp_handled, np_ecn_marked_roce_packets,
  out_of_buffer and duplicate_request, on NFS server). `mlx5_1` on arnor and gondor is not cabled and shows as
  Disabled. shire has a single bonded port, `mlx5_bond_0`.
- `vmstat` is direct reclaim (allocations that had to stop and free memory
  themselves), pages scanned and reclaimed, and OOM kills, cumulative since
  boot.

Not collected: the NFS inode cache size (`/proc/slabinfo` and
`/sys/kernel/slab` are root-only), and RECALL_ANY callbacks from `dmesg`
(readable, but the kernel log is a ring buffer, so a count of matching lines
is neither a gauge nor a counter).

**`disk_space`** reads the size and the space ordinary users can still
write (`stat -f`, a superblock read) for `/` and `/local`, the local system
disk on every host. A path that isn't its own local mount is skipped. Hosts
overview has one graph per filesystem in the **Disk space** row. shire's
exported filesystems are not here: `nfs_disks` reports those (with an `fs`
label rather than `mountpoint`, under the same metric names), on the NFS
server dashboard. Inodes are not collected: the system disks are XFS, which
allocates inodes as it needs them.

**`users`** reads systemd's per-user cgroups
(`/sys/fs/cgroup/user.slice/user-<uid>.slice`), which hold every login and
every JupyterHub server. CPU is the cgroup's own counter, so it includes
processes that exited between samples; it restarts from zero when a user's
last process ends. Memory is anonymous memory plus swap (not file cache).
Processes excludes the lingering systemd user manager. **`users_gpu`** sums
each user's processes from `nvidia-smi --query-compute-apps` (memory) and one
`nvidia-smi pmon` sample (busy %; a user busy on both GPUs can reach 200).
Both skip root, jhub-admin, the monitor's own logins (astro-gadget, and
astro-gadgetmon on shire) and uids below 1000.

What counts as "logged in" and "active" is defined once, in
`grafana/user_usage.py`, and applied at query time:
- **Logged in** in a 5-minute interval: at least one process.
- **Active** in an interval: 2+ CPU cores on average, 5+ GiB RAM held, a GPU
  5%+ busy, or 1+ GiB of GPU memory held.
- A user counts for a day or week (Pacific, weeks start Monday) if any
  interval in it qualifies.

The **Users** row on Hosts overview shows the daily and weekly counts. The
**Users (admin)** dashboard has per-user usage over any time range, counting
only active intervals. It lives in the **Admin** folder, which the Grafana
entrypoint restricts to admins on every start. The raw per-user series are
still queryable by anyone who can reach Grafana's query API; that was judged
acceptable, but no per-user ranking is shown publicly.

**Login probe** (built into the collector, not a file in `checks/`): every
5 minutes, and every 15 after repeated timeouts, the collector opens a
brand-new interactive SSH login to each host (except those with
`login_probe = false` in `config/hosts.toml`: shire, which users don't log
in to). It types a command and times
how long the login takes to become usable. The results are
`gadget_ssh_login_seconds{stage}` with stages `connect` (DNS and TCP), `auth`
(key exchange and authentication; this reads `authorized_keys` from the NFS
home directory), `shell` (session, login shell and profile until the command
runs) and `total`. A login that hangs records only the stages it finished,
and shows as `check="ssh_login"` timing out after 60 s.

**Conda probe** (#43; the `conda` check): every 5 minutes, on arnor and
gondor, how long a user waits to get a conda environment's Python going, on
each of three storage locations: shire
(`/astro/store/shire/@Service/gadget/conda-probe`), shiren
(`/astro/store/shiren/gadget/conda-probe`) and astro-gadget's home directory on
helios (`/astro/users/astro-gadget/conda-probe`). Each location has its own
Miniconda with the same environment, `gadget-probe`, built from
`conda/environment.yml` (conda-forge only). In a clean shell, one location
after another, the probe times:
- `activate`: `source .../etc/profile.d/conda.sh` and `conda activate`, which
  runs conda's own Python from that location;
- `python`: starting the environment's `python3` until it prints (its
  `sys.prefix`, which proves it is the environment's);
- `import`: importing each package in `PACKAGES` in `checks/conda.sh`
  (`numpy`, `pandas`, `astropy`, `torch`, `lsdb`, in that order), one
  interpreter, timed per package (`package` label). Each time is what that
  package adds on top of those before it: pandas is timed without numpy,
  which is already loaded;
- `total`: all of the above, recorded only when every stage succeeded.

`gadget_conda_success{env}` is 1 when a location got through every stage
within `ENV_TIMEOUT` (60 s); a location that hangs records only the stages it
finished. It is an ordinary check, run through the persistent session, so it
does not log in afresh and never includes the login time. The locations
(`ENVS`) and packages are set at the top of `checks/conda.sh`. Results are on
Hosts overview, "Python and conda startup": the total per host and location,
then one panel per location with each package's import time on every host
(package by color, gondor dashed).

Before each location, the probe drops the files it is about to read from the
host's page cache (`posix_fadvise(DONTNEED)`, unprivileged), so every run
reads them from the NFS server again, as a user's first import would. Without
that, arnor and gondor (over 1 TB of RAM each) keep the ~840 MB cached and the
probe times only local memory. The NFS server's own cache is left alone: the
probe is meant to show client-side trouble, and a struggling server still
shows. The list of files (about 6,500 per location: what conda, python3 and
the imports load) is built by the probe itself, in `/tmp` on each host, on its
first run and again whenever `conda/setup.sh` changes the environment.
Evicting it takes about a second; each run reads up to ~840 MB per location
from the servers (torch is most of it).

The environments are built by `init.sh`, which runs `conda/setup.sh` over SSH
on arnor, as astro-gadget, once per location (the paths exist only on the
targets, and a conda install can't be copied: its own path is written into
it). The script installs Miniconda (a pinned installer, downloaded over HTTPS
and not checksummed, so bumping the version is a one-line change) if it is
missing, creates the environment if it is missing, and updates it when
`conda/environment.yml` has changed; otherwise it changes nothing. To add a
package to the probe: add it to `conda/environment.yml` and to `PACKAGES`
(after its dependencies), run `sudo ./init.sh`, then rebuild the collector and
regenerate the Hosts overview dashboard (it colors packages from a list of
five slots in `gen_hosts_overview.py`; a sixth package needs a color there).
To add a location: add a `name=dir` line to `ENVS` in `checks/conda.sh` (the
timeout line needs about 65 s more per location), run `init.sh`, rebuild the
collector and regenerate the Hosts overview dashboard (it has an import panel
per location). To rebuild one location by hand:

```bash
podman exec -i gadget-monitor-collector ssh -T -F /dev/null -i /dev/shm/gadget-ssh-key \
    -o UserKnownHostsFile=/srv/config/known_hosts astro-gadget@arnor.astro.washington.edu \
    "bash -s -- /astro/store/shiren/gadget/conda-probe $(base64 -w0 conda/environment.yml)" < conda/setup.sh
```

(delete `miniconda3` in that directory first for a clean install). Each
location takes about 4 GB in 215,000 files.

## NFS server

shire is the NFS server for `/data/shire` (fs `shire`: `/data`, one 1.4 PB
volume behind a MegaRAID controller) and `/nvme/shiren` (fs `shiren`:
`/nvme`, RAID0 over two NVMe drives). Four checks run there as the
unprivileged `astro-gadgetmon` (#37), and the **NFS server (shire)**
dashboard shows them, with the two filesystems kept apart wherever the
kernel allows:
- `nfsd` (every minute): the server's request counters from
  `/proc/net/rpc/nfsd` and `/proc/fs/nfsd/pool_stats`, and nfsd threads by
  state. NFSv4 operations are named for a fixed set (including
  TEST_STATEID, FREE_STATEID and DELEGRETURN, for the delegation storms),
  the rest are OTHER. The kernel keeps these for the whole server, not per
  export. Requests by transport are RDMA (everything but UDP and TCP) and
  TCP (the service VMs).
- `nfsd_delegations` (every minute): delegations held and being recalled
  per filesystem, from `/proc/locks`, where nfsd lists each delegation as a
  lease with its device and inode.
- `nfsd_clients` (every minute): bytes and stale file handles per export
  and client (`/proc/fs/nfsd/export_stats`; each entry restarts from zero
  when the export cache refreshes it), and connections per client (RDMA
  from `rdma res show cm_id`, TCP to port 2049). `client` is the short host
  name.
- `nfs_disks`: `/proc/diskstats` for each filesystem's device (and the NVMe
  drives under shiren's md array, `level="member"`), XFS's per-filesystem
  journal and inode cache counters, and space and inodes.

Which client is behind a storm: per-client NFS state
(`/proc/fs/nfsd/clients`) is root-only. The dashboard compares each
monitored client's own TEST_STATEID and DELEGRETURN rate to shire and
shiren (the `nfs` check on arnor and gondor) with the server's total; the
difference is every other client together.

Not available without root: per-client delegations and revoked state,
nfsd's callback and recall trace events, the kernel's nfsd object counts,
and the drives behind the MegaRAID volume. The kernel keeps no server-side
latency or per-export operation counts at all; latency is only on the
clients' side (Hosts overview, NFS rows).

## Websites

The collector also fetches each URL in `config/websites.toml` from this VM
(not from arnor or gondor) every minute. To watch another site, add its URL
to that list and rebuild the collector (see "Updating" in `DEPLOY.md`); the
**Websites** dashboard picks it up with no change. The `site` label is the
URL without `https://` and the trailing slash.

A probe is a plain `GET` that follows up to 5 redirects and verifies the
certificate. It counts as up only if the final answer is 200 OK and the whole
page arrives within 15 s. For each site:

| Metric | Meaning |
|---|---|
| `gadget_website_up{site}` | 1 if up |
| `gadget_website_status{site,status}` | 1 for this probe's outcome: ok, http_error (not 200, or too many redirects), timeout, dns_error, connect_error, tls_error (including a certificate that doesn't verify) or error (broken response) |
| `gadget_website_http_status{site}` | Final HTTP status code; 0 if there was no response |
| `gadget_website_seconds{site,stage}` | Time per stage, summed over redirects: `dns`, `connect`, `tls`, `response` (request sent until headers), `body`, and `total` (also recorded, up to the failure, when a probe fails) |
| `gadget_website_cert_expiry_timestamp_seconds{site}` | When the certificate served expires |

Each site is about 16 series, sampled every minute: roughly 8.4 million
samples (about 10 MB) per site over a year.

## JupyterHubs

The collector asks each hub in `config/jupyterhubs.toml` for its API root
(`<url>hub/api`) from this VM every minute. That needs no token, and the hub
process itself answers `{"version": "..."}`, so a good answer means the
whole path a user takes (the host's Apache, configurable-http-proxy, the
hub) is working. It does not test starting a server or a kernel: that needs
an API token the hubs don't have yet (#1). The probe uses the website
probe's fetch, with its stages and statuses, plus one: a 200 that isn't the
hub's answer counts as `error`.

| Metric | Meaning |
|---|---|
| `gadget_jupyterhub_up{hub}` | 1 if the hub answered with its version |
| `gadget_jupyterhub_status{hub,status}` | 1 for this probe's outcome, as for websites |
| `gadget_jupyterhub_http_status{hub}` | Final HTTP status code; 0 if there was no response |
| `gadget_jupyterhub_seconds{hub,stage}` | Time per stage, as for websites |
| `gadget_jupyterhub_cert_expiry_timestamp_seconds{hub}` | When the host's certificate expires |
| `gadget_jupyterhub_info{hub,version}` | 1, with the version the hub reported |

The `jupyterhub` check runs on each host every 5 minutes and counts
processes by command line: `gadget_jupyterhub_processes{process}` for `hub`,
`proxy` (configurable-http-proxy) and `singleuser` (one per user with a
server running, busy or idle). The **JupyterHub** dashboard shows the probe
and, for the host of the same name, the check, so when a hub stops
answering it says which piece is gone.

Each hub is about 17 series from the probe and 3 from the check: roughly
9 million samples (about 12 MB) per hub over a year.

## PostgreSQL servers

The collector also probes each PostgreSQL server in `config/postgres.toml`
from this VM every minute. The servers are VMs deployed from
[middle-earth-postgres](https://github.com/dirac-institute/middle-earth-postgres),
which runs a metrics endpoint (`pg-monitor`, port 9187) that does the
database-side work: it queries PostgreSQL and the backup repository in the
background and serves the latest results, so the collector needs no database
credentials. To watch another server, add it to the config and rebuild the
collector; the **Postgres** dashboard picks it up with no change.

Each probe does three things in parallel, each with a 15 s timeout:

| Metric | Meaning |
|---|---|
| `gadget_postgres_vm_up{server}` | 1 if the VM answers on its SSH port (a refused connection counts: the VM answered) |
| `gadget_postgres_port_up{server}` | 1 if a TCP connection to PostgreSQL's port succeeds from this VM |
| `gadget_postgres_connect_seconds{server}` | How long that connection took |
| `gadget_postgres_exporter_up{server}` | 1 if the metrics endpoint answered 200 |
| `gadget_postgres_exporter_status{server,status}` | 1 for this probe's outcome: ok, http_error, timeout, connect_error or error |
| `gadget_postgres_scrape_seconds{server}` | How long the endpoint took to answer |
| `gadget_postgres_lines_{emitted,dropped}{server}` | Lines imported from the endpoint, and lines dropped |

Then everything the endpoint serves (`pg_*`, `pgbackrest_*`, `pgmon_*`; see
`MONITORING.md` in middle-earth-postgres) is imported with a `server` label.
Imported lines follow the check rules: malformed lines, lines that set
`server`, `host` or `check`, names outside the allowed prefixes, and anything
past 1,000 lines are dropped and counted. A server may send its own
namespaced metrics (from `monitor/custom/` in its repo) if their prefix is
listed under `prefixes` for it in the config.

`pg_up` (from the endpoint) says whether PostgreSQL itself could be queried;
it is only known while the endpoint answers. The endpoint collects every
60 s and serves its latest result, so `pg_up` (and every `pg_*` value) can lag
by up to a minute: when PostgreSQL stops, `gadget_postgres_port_up` drops on
the next probe and `pg_up` one probe later. In a new server's first minutes the rate panels
read high, as on Gadget metrics storage: VictoriaMetrics counts each
counter's first sample as an increase from zero.

A server with three databases is about 110 series, sampled every minute:
roughly 160,000 samples (a little over 200 KB) a day per server.

## Globus Connect Server

The collector also asks each Globus Connect Server (GCS v5) node in
`config/globus.toml` (rohan1-3) whether it is healthy, from this VM every
minute. A node runs Apache on port 443 in front of the GCS Manager API, whose
`GET /api/info` needs no credentials and answers `{"code": "success", ...}`
only while the Manager behind Apache works. Apache serves it only on the
endpoint's Globus-issued domain (`*.data.globus.org`, or `*.gaccess.io` for
newer installs), which resolves to every node of the endpoint. So the probe
connects to each node's own address and sends the domain as TLS SNI and
`Host`, verifying the certificate against it. Each probe ends in one state:

| State | Meaning |
|---|---|
| `healthy` | `/api/info` answered 200 with code `success` |
| `unhealthy` | The HTTPS port answered, but not that: an error status (a 502 with the Manager down), a certificate that doesn't verify, a hang after connecting, a broken answer |
| `unreachable` | No answer on the port: refused, timed out, no route, or DNS failure |
| `unknown` | No `domain` in the config for the node: the port answered, but without the domain there is nothing to ask |

| Metric | Meaning |
|---|---|
| `gadget_globus_up{server}` | 1 if healthy |
| `gadget_globus_state{server,state}` | 1 for this probe's state (above) |
| `gadget_globus_http_status{server}` | HTTP status of the answer; 0 if there was none |
| `gadget_globus_seconds{server,stage}` | Time per stage: `connect`, `tls`, `response`, and `total` (also recorded, up to the failure, when a probe fails) |
| `gadget_globus_cert_expiry_timestamp_seconds{server}` | When the certificate served for the domain expires (only with a domain) |
| `gadget_globus_manager_info{server,version}` | 1, with the GCS Manager version from `/api/info` (only when healthy; a new series per upgrade) |

The **Globus** dashboard picks up a node added to the config with no change.
The collector log has the reason for each failed probe. Only the Manager is
tested, not transfers: GridFTP's data ports (50000-51000) aren't open to
this VM. Each node is about 12 series, sampled every minute: a little over
6 million samples (about 8 MB) a year.

## Service VMs

The collector also polls the CPU, memory, disks and load of each VM in
`config/service_vms.toml`, starting with this one, every minute. Each VM runs
the **service VM monitor** from `monitoring/`: a small container, the same on
every VM, that serves those numbers on port 9110. `monitoring/` is
self-contained so it can be copied into any service repo built from
[middle-earth-service-example](https://github.com/dirac-institute/middle-earth-service-example);
`monitoring/README.md` has the steps and the list of metrics (`service_vm_*`).
Once a VM serves them, add it to the config and rebuild the collector; the
**Service VMs** dashboard picks it up with no change.

Everything the endpoint serves is imported with a `service_vm` label, filtered
the way PostgreSQL endpoints are: malformed lines, lines that set `service_vm`,
`host` or `check`, names not starting with `service_vm_`, and anything past 500
lines are dropped and counted. The collector's own metrics per VM:

| Metric | Meaning |
|---|---|
| `gadget_service_vm_up{service_vm}` | 1 if the endpoint answered 200 |
| `gadget_service_vm_status{service_vm,status}` | 1 for this poll's outcome: ok, http_error, timeout, connect_error or error |
| `gadget_service_vm_scrape_seconds{service_vm}` | How long the endpoint took to answer |
| `gadget_service_vm_lines_{emitted,dropped}{service_vm}` | Lines imported from the endpoint, and lines dropped |

A VM with two filesystems and one disk is 46 series, sampled every minute:
about 24 million samples (roughly 35 MB) a year per VM.

## Logs

The service VMs send their Apache access and error logs here. Each VM runs a
`logship` container (from
[middle-earth-service-example](https://github.com/dirac-institute/middle-earth-service-example))
that parses the lines and posts them as JSON records; this VM stores them for
365 days and serves them three ways. The two sides meet only at the
**interface contract** at the end of `LOGS.md` (C1-C12): endpoint, auth,
record schema, responses.

```
 service VM                            this VM
 ┌─────────┐ POST /insert/jsonline     ┌───────┐        ┌──────────────┐
 │ logship ├──── (Basic auth) ────────►│ front ├───────►│ victorialogs │◄── goaccess ──► /reports/
 └─────────┘   via the VM's proxy      │ :8080 │        └──────▲───────┘◄── grafana (Logs org)
                                       └─┬─┬───┘               └────────── mcp-logs (MCP.md)
                                         │ └──► grafana (everything else)
                                         └──► mcp-logs (/mcp/<token>, AI assistants)
```

- **front** (`front/httpd.conf`, Apache httpd) is the only thing on
  `127.0.0.1:8080`. `POST /insert/jsonline` with a valid sender password goes
  to VictoriaLogs, with the stream, time and message fields set here and the
  client's query string thrown away (C4). Bodies over 8 MiB get `413`, other
  methods `405`, and every other `/insert` or `/select` path `404`, so
  VictoriaLogs is never otherwise reachable from outside. `/reports/` serves
  the GoAccess reports, `/mcp/<token>` the logs MCP server and
  `/mcp-metrics/<token>` the metrics one; everything else goes to Grafana,
  WebSockets included. `front/httpd.conf` is commented for readers who
  don't know Apache's configuration language.
- **victorialogs** (`gadget-monitor-vl`) keeps the records on
  `/local/gadget-monitor/vl`: 365 days, capped at 6 GiB (the oldest days go
  first at the cap). Records timestamped more than 365 days back or 2 days
  ahead are dropped and counted (C9). The backup container copies each day
  to shire every hour that day changed (DEPLOY.md, "Backups"); the service
  VMs also keep 30 days of raw logs to replay from.
- **goaccess** (`goaccess/reports.sh`) keeps one GoAccess report per
  service. Every 10 minutes it adds the records since its last run, up to 2
  minutes ago; at 03:30 Pacific it rebuilds every report from all of
  retention, which is when late records (a backfill, a delayed delivery)
  show up. Test records and unparsed lines are left out, and client IPs are
  anonymized. To rebuild one now:
  `podman exec gadget-monitor-goaccess rebuild <service>`.
- **Grafana**: raw records carry client IPs, so the VictoriaLogs datasource
  is in a second organization, **Logs**, that anonymous viewers never reach.
  Log in as admin and switch organization to use Explore on it. The Grafana
  entrypoint creates the organization and datasource on every start.
- **mcp-logs** (`gadget-monitor-mcp-logs`) is VictoriaLogs' MCP server, for
  AI assistants: from anywhere through front with a token (`MCP.md` says how
  to connect claude.ai, ChatGPT or Claude Code), and on `127.0.0.1:8081`
  without one for agents on this VM. `LOGS.md` has the query recipes.
- **mcp-metrics** (`gadget-monitor-mcp-metrics`) is the same for the metrics
  database (VictoriaMetrics' `mcp-victoriametrics`), on front's
  `/mcp-metrics/<token>` with a token of its own and on `127.0.0.1:8082`
  (`MCP.md`, "The metrics server").

**Who may send, read the reports, or use the MCP servers.** Four files in
`/service/shire/gadget-monitor/secrets/` (mode 600, owned by astro-gadget;
SECRETS.md):
- `logs-ingest.htpasswd`: one bcrypt entry per service. Services keep the
  plaintext password themselves; this VM keeps only the hash.
- `logs-reports-password`: plaintext, for user `reports` on `/reports/`.
- `logs-mcp-token`: plaintext, for the logs MCP server (`MCP.md`).
- `metrics-mcp-token`: plaintext, for the metrics MCP server (`MCP.md`).

The three people-facing ones are plaintext so anyone who can become the
service account can read them and pass them on:

```bash
sudo -u astro-gadget cat /service/shire/gadget-monitor/secrets/logs-reports-password  # user: reports
sudo -u astro-gadget cat /service/shire/gadget-monitor/secrets/logs-mcp-token
sudo -u astro-gadget cat /service/shire/gadget-monitor/secrets/metrics-mcp-token
```

`init.sh` creates them if missing. The front door reads all four at start
and keeps them in memory (the passwords hashed), so a change needs
`podman restart gadget-monitor-front`. To register a service (C10):

```bash
sudo tools/logs_ingest_user.sh add <service>     # prints its password once
sudo tools/logs_ingest_user.sh remove <service>  # revokes it
```

`<service>` is its `name` in `config/service_vms.toml`. Hand the password
over out of band (never in git, a PR or an issue); the owner puts it in
`/service/shire/<service>/secrets/logship-ingest-password` and runs
`logship check`. Confirm the test record with `_time:15m service:<service>
source:test` (`LOGS.md`). Nothing else needs configuring: the reports,
Grafana and the freshness panels pick up a new service by themselves.

**Is it working.** Every 5 minutes the collector (`collector/logs.py`) asks
VictoriaLogs about itself; the **Logs pipeline** row on Gadget collector
internals graphs it:

| Metric | Meaning |
|---|---|
| `gadget_logs_last_record_timestamp_seconds{service,logtype}` | Time of the newest live record, over the last 7 days |
| `gadget_logs_records_5m{service,logtype}` | Live records in the last 5 minutes |
| `gadget_vl_rows_ingested_total` | Records stored (counter; resets when VictoriaLogs restarts) |
| `gadget_vl_rows_dropped_total{reason}` | Records dropped: `too_old`, `too_new` (outside C9's window), `too_many_fields`, `too_long_line`; `invalid_request` counts requests with a line that isn't JSON |
| `gadget_vl_data_bytes`, `gadget_vl_disk_limit_bytes` | VictoriaLogs' size on disk, and its cap |
| `gadget_logs_probe_success` | 1 if VictoriaLogs answered |

That is 4 series per service, and 8 more in all.

**Testing** the gadget side needs no service VM: `tests/contract_test.sh`
posts `tests/contract-v1.ndjson` (the C11 record and edge cases) through the
front door and checks the responses and what VictoriaLogs stored.

## Collector metrics

The collector also records, for every host and check (including `ssh_login`):
- `gadget_check_success`;
- `gadget_check_status{status}`, where status is ok, error, timeout,
  skipped_running, unreachable or lost;
- `gadget_check_duration_seconds`;
- `gadget_check_lines_{emitted,dropped}`.

And for every host:
- `gadget_ssh_connected`;
- `gadget_ssh_reconnects_total`;
- `gadget_clock_skew_seconds`.

The backup container records `gadget_backup_*` and `gadget_storage_bytes`.

## Gadget metrics storage

The collector also watches its own database. Every 5 minutes it reads
VictoriaMetrics' `/metrics` and the free space on `/local` (mounted
read-only into the collector at `/srv/local`; nothing is read from it):

| Metric | Meaning |
|---|---|
| `gadget_vm_data_bytes` | Database size on disk, samples and series index |
| `gadget_vm_stored_samples` | Samples on disk |
| `gadget_vm_samples_added_total` | Samples written (counter; resets when VictoriaMetrics restarts) |
| `gadget_vm_retention_seconds` | `-retentionPeriod`, as set in `compose.yaml` |
| `gadget_local_disk_{size,free}_bytes` | Size of the `/local` partition, and the space still free on it |

The **Gadget metrics storage** dashboard plots the database against the
partition (and the backup's 4.5 GiB cap) and projects where it is heading,
assuming data keeps arriving at the last day's rate and costs what it costs
now per sample:
- **growth per day** = bytes per stored sample × samples written in the
  last day;
- **steady state** = growth per day × (retention + 31 days), since
  VictoriaMetrics drops old data a whole month at a time;
- if the steady state fits in the database's space (its size plus the free
  space on `/local`), the dashboard shows the steady state; otherwise it
  shows the date the free space runs out. While the database is younger than
  the retention period this is the same as showing the date only if it is
  less than a year away.

The projection is computed in Grafana (`grafana/gen_metrics_storage.py`), not
stored. Bytes per sample shrinks as VictoriaMetrics merges data into larger
parts, so the projection tends to err high. The samples-per-day rate is the
last day's increase divided by the time it actually covers (not `rate()`,
which VictoriaMetrics divides by the whole window), so the tiles are right
from the second sample on. In the probe's first day ever, the graphs read
high: in range queries VictoriaMetrics counts the counter's first sample as
an increase from zero. That goes away once the series is a day old.

## Disk tracker

`gadget-monitor-disk-tracker` answers "where is the space on the big shared
disks, and whose is it?" for each target in `config/disk_tracker.toml` (a
host and a directory; today shire's `/astro/store/shire`). About every 24
hours it logs in with the collector's key and runs `disk_tracker/walker.py`
on the host (sent over stdin, like the agent, or run by the walker server
below; `nice 19`, `ionice` best-effort
7).

**One database per target**, `<name>.sqlite` in
`/service/shire/gadget-monitor/disk-tracker` (a big tree's database doesn't
fit on the VM's 16 GB `/local`), with one schema, updated in place. A scan
is done in parts, each one transaction: the root directory alone, then each
directory directly under the root with everything below it (a **unit**:
`aheinze`, `rstrau`, ... on shire), in key order, then the totals of the
whole tree. Each part runs the walker in its own SSH session, applies its
answers as they arrive, commits, and checkpoints the WAL into the database
file. The units still to do are in the `pending` table, so a scan that
fails or is stopped (by a deploy, say) loses only the unit it was in: the
next start carries on from there, right away. That matters for the first
scan of shire, which takes days on a cold cache. The database is in WAL
mode so that the thread that feeds the walker can read the directories as
they were before the part, from a second connection, while the part
changes them.

**Readers on any host.** The directory is readable by everyone, and the
database file is `664`: only the service user and group can write to it.
At startup the container copies `query.py` next to the databases, so anyone
on a host that mounts shire can run it (Python 3.9 and its standard library
are enough). It opens the database **immutable**: SQLite ignores the WAL and
takes no locks, which suits NFS. So it reads the database file as the last
checkpoint left it: while a scan runs, the units it has finished are new,
with their totals, and the others are as the last scan left them (missing,
during a first scan). The root's total adds up the units as they are;
`owners` and hard links shared between units are brought up to date only
at the end. `query.py info` lists the units still to go, and the other
commands say when a scan is under way. A checkpoint rewrites pages of the
file in place, so a query that overlaps one may mix before and after:
`query.py` notices that the file changed while it ran and says to run it
again.

**Scans are incremental.** The container sends the walker every directory
it knows: its path, the inode, ctime and mtime seen last time, the names of
the files in it, and a digest of what they added up to. The walker's pool
of threads (32 by default) `stat`s each directory.
- **Unchanged** (no entry created, removed or renamed): it isn't listed
  again, but its files are lstatted by name, so a file that grew, shrank
  or changed owner in place is seen. If they add up to the same digest,
  the answer is an empty line and nothing is written.
- **Changed or new:** it is listed and every entry lstatted (a large one
  in chunks of 2000 names, so it spreads over the pool). Subdirectories
  the database doesn't know go back to the walker as new.
- **Gone:** its whole subtree is deleted.

The answer for a directory is the files directly in it by owner, the
hard-linked ones, and for a listing the names of its files and
subdirectories. The first scan finds every directory new and lists
everything. Using ctime as well as mtime catches the copies (`rsync -a`,
`cp -a`, `tar`) that set a directory's mtime back.

On `/astro/store/shire/ecbellm` (76,000 directories, 3.8 million files)
the first scan took 196 s and the next one 35 s, lstatting every file
(about 120,000 files a second; statting only the directories took 4 s).
The database is about 550 bytes per directory, names of files included
(ecbellm 41 MB, `stream_team` 133 MB for 236,000 directories): the path is
the key in `dirs`, `usage` and `names`, so deep trees cost more.

Ask it with `query.py` next to the database. Its default database is the
only `.sqlite` file in its own directory:

```bash
Q=/astro/store/shire/@Service/gadget/data/gadget-monitor/disk-tracker/query.py  # arnor, gondor, shire, ...
Q=/service/shire/gadget-monitor/disk-tracker/query.py                         # the gadget VM
Q="podman exec gadget-monitor-disk-tracker python3 /srv/disk_tracker/query.py"  # in the container
$Q info                                   # when the last scan ran, how long, totals
$Q du /astro/store/shire/ecbellm          # the total under a directory
$Q du /astro/store/shire --depth 2        # and its subdirectories', two levels down
$Q owners /astro/store/shire/ecbellm      # space by user under a directory
$Q owners --groups                        # by user:group, whole tree
$Q user ecbellm /astro/store/shire/aheinze   # one user's space there, by group
```

Every total is of the whole tree under a directory. `du --depth N` prints
the subdirectories' totals, biggest first, each followed by its own
subdirectories down to depth N; under each directory broken down, a
`(directly in ...)` line for the files in it makes the lines one level down
add up to its total. Sizes are allocated space, as `du` counts it
(`st_blocks`); `--apparent` gives file sizes instead. Any SQLite client
can read the database too: open it as `file:PATH?immutable=1`, as
`query.py` does. Opened any other way from another host, SQLite would try
to use the WAL and its locks over NFS.

**Schema.** Directories are keyed by their path under the root, with
`\x01` for each `/`: the root is `''`, `a/b` is `'\x01a\x01b'`. In key
order a directory comes right before everything under it, so a subtree is
one key range, `key >= K AND key < K || '\x02'`, in every table keyed by
directory. Names that aren't UTF-8 are written `\xNN`, a backslash `\\`.

| Table | Rows | Holds |
|---|---|---|
| `dirs` | one per directory | `ino`, `uid`, `gid`, `mtime`, `ctime` (ns), `error` (e.g. `EACCES`), the walker's `digest`, and totals for the whole subtree: `bytes`, `apparent_bytes`, `files`, `subdirs`, `unreadable` |
| `names` | one per directory with files | the names of the files directly in it (zlib'd JSON), for the next scan |
| `usage` | one per directory and owner | `files`, `bytes`, `apparent_bytes` directly in that directory (plus the directory's own blocks), keyed `(dir, uid, gid)`; files with several hard links are in `links` instead |
| `links` | one per hard-linked file and directory | `ino`, owner and size; `counted = 1` on the copy that counts |
| `direct` (view) | | `usage` plus the counted `links`: everything counted directly in a directory |
| `owners` | one per owner | `direct` summed over the whole tree |
| `users`, `groups` | | names, as the host resolves them |
| `scan` | key/value | the last scan that finished: target, root, start and end times, walk and totals seconds, and what its walk did: directories checked, listed, restatted (unchanged, files lstatted), changed (restatted with a different digest) and gone, files lstatted, listings that failed, stat errors. `address` and `root` are written when a first scan starts |
| `progress`, `pending` | key/value; one per unit | the scan under way, if any: its start and counts so far; the units it has still to walk |

The three questions it is built for:
- **a directory's total:** its `dirs` row;
- **an owner's total:** `owners`;
- **an owner's total under a directory:** `SELECT uid, gid, sum(bytes)
  FROM direct WHERE dir >= :k AND dir < :k || char(2) GROUP BY uid, gid`,
  one range scan of the primary keys of `usage` and `links`.

`dirs` totals and `owners` are derived: at the end of each unit, one pass
over its range of `dirs` and `usage` in key order recomputes its totals,
and the root's row adds up the units; at the end of the scan the same pass
over the whole tree recomputes everything, `owners` included. Each writes
only the rows that changed.

**What is counted.** Regular files and anything else that isn't a
directory or symlink, plus each directory's own blocks. Symlinks are not
followed and not counted: what they point to is counted where it lives, if
that is under the root. Mount points are not crossed. A file with several
hard links is counted once, in whichever of its directories sorts first, so
a subtree holding several links to the same data counts it once. Over SSH
the walker runs as the login user (`astro-gadgetmon` on shire, not root), so
a directory it can't list is recorded with its error and its contents are
missing from every total; `unreadable` on each `dirs` row says how many
such directories a subtree has, and `query.py` prints it. The walker server
(next) fixes that (#57).

### Walker server

`via = "server"` in `config/disk_tracker.toml` has the tracker reach the
walker through a small server on the host instead of SSH
(`disk_tracker/server/`). It runs on shire, in a container started by
root, with every capability dropped but `CAP_DAC_READ_SEARCH`: it can list
any directory and lstat any file, but not write, and the tree is mounted
read-only. The walker itself is the same file, built into the image, and
the lines it reads and writes are the same as over SSH; the server only
adds a handshake and runs one walker per connection (two at most at once,
niced like the SSH one). A target can go back to SSH by dropping `via`.

- **Key.** `disk-walker-key` in the secrets directory on shire (hex,
  `astro-gadget`, mode 600, made by `init.sh`). Both sides read that same
  file: the tracker over NFS, the server locally (its capability lets root
  read it). The server sends a random nonce and the tracker answers with
  its HMAC-SHA256 under the key, so the key never crosses the network. The
  answers themselves (paths, sizes, owners) do, unencrypted, as they would
  to anyone allowed to list the tree. To change the key, write a new one:
  both read it at each connection.
- **Limits.** The server answers only for the trees in
  `GADGET_WALKER_ROOTS` (`/astro/store/shire`), and the walker refuses any
  other root. Only metadata leaves it; it never opens a file.
- **Names.** The image is Rocky 9 like shire, with `sssd-client`, and shares
  the host's `/etc/passwd`, `/etc/group`, `nsswitch.conf` and sssd socket,
  so users and groups resolve as on the host.
- **Versions.** The walker on shire changes only when someone rebuilds the
  server there, so the server announces the walker's `PROTOCOL` and the
  tracker refuses a mismatch with a message saying to rebuild. Bump it in
  `walker.py` when the lines change.

**Setting it up on shire** (root, with IT):

1. Install podman and `podman-compose` (or `podman compose` with a provider).
2. Open TCP 9120 to the gadget VM only, e.g. `firewall-cmd --permanent
   --zone=public --add-rich-rule='rule family=ipv4 source
   address=<the VM's address>/32 port port=9120 protocol=tcp accept'`, then
   `firewall-cmd --reload`.
3. From a checkout of this repository: `cd disk_tracker/server && podman
   compose up -d --build`. `podman logs gadget-disk-walker` says `walker
   protocol 1, roots /astro/store/shire, port 9120`. `restart: always` and
   podman's restart service bring it back after a reboot
   (`systemctl enable podman-restart.service`).
4. On the gadget VM, set `via = "server"` for shire in
   `config/disk_tracker.toml` and deploy. The server's log then has a
   `walker exited 0` line per unit of the next scan, and `query.py info`
   afterwards shows `walk_unreadable_dirs` near 0: a directory recorded as
   unreadable is tried again on every scan, as if new.

After a change to `walker.py`, rebuild on shire (step 3) before or with
the deploy. If the tracker can't connect, the scan fails and is retried
hourly; a wrong key shows as `wrong key` in the server's log.

**Metrics**, per target (`target` label), pushed to VictoriaMetrics after
each scan: `gadget_disk_tracker_scan_running`, `_scan_success`,
`_last_success_timestamp_seconds`, `_scan_seconds`, `_walk_seconds`,
`_scan_elapsed_seconds` (also pushed every 5 minutes while a scan runs,
counted from its start across restarts, so each scan draws a ramp whose top
is its duration), `_scan_dirs_answered` (likewise: directories done so far,
whose rate is the **Disk scan rate** panel, for tuning `threads`),
`_dirs`, `_dirs_listed` (listed by this scan: changed or new),
`_dirs_changed` (not listed, but files in them changed in place),
`_files`, `_bytes`,
`_unreadable_dirs`, `_stat_errors`; the **Disk tracker** row of Gadget
collector internals shows them. A failed scan is retried after an hour,
from the unit it failed in. A restart of the container (any deploy) stops a
scan in progress, and it carries on at once from the unit it was in.

## Local development

`dev-startup.sh` runs the stack with Docker on a laptop, keeping state under
`./dev-data/`. Without a copy of the SSH key in `dev-data/ssh-key`, the
collector just reports every host as unreachable. That is still enough to
work on dashboards and the backup scripts.
