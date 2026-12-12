# Querying the web logs and the metrics from an AI assistant (MCP)

The web server logs this VM collects (README.md, "Logs") can be queried by
an AI assistant such as claude.ai, ChatGPT or Claude Code, through an MCP
server (`gadget-monitor-mcp-logs`, VictoriaLogs' own `mcp-victorialogs`).
Its tools only read: they run LogsQL queries, count records and list field
values. Nothing can be changed or deleted through it.

The metrics (the host checks, README.md, "Current checks") have a server of
their own, at `/mcp-metrics` with a separate token. Sections 1-3 are about
the logs server; ["The metrics server"](#the-metrics-server) says what
differs for the metrics one.

**What the assistant will see.** Raw log records: client IP addresses, user
agents and requested paths, for every service that sends logs, for the
last 365 days. Whoever holds the token can read all of it, and so can the AI
service you connect. Use aggregates (counts, top paths, status codes) in
anything you share, as `LOGS.md` asks, and don't paste records, IPs or user
agents into issues, PRs or chats with other people.

## 1. Get the token

The token is a 64-digit hex string in a file on shire that only the service
account can read. On the gadget VM (or any host that mounts
`/service/shire`), as someone who can become `astro-gadget`:

```bash
sudo -u astro-gadget cat /service/shire/gadget-monitor/secrets/logs-mcp-token
```

The server's address is then either of:

| For | URL | Token goes |
|---|---|---|
| claude.ai, ChatGPT (connectors that take only a URL) | `https://gadget.astro.washington.edu/mcp/<token>` | in the URL |
| Claude Code, MCP Inspector, scripts | `https://gadget.astro.washington.edu/mcp` | in a header, `Authorization: Bearer <token>` |

Treat the URL with the token in it as a password: anyone who has it can
query the logs. Anything else under `/mcp`, a wrong token included, gets
`404`.

## 2. Connect your assistant

The menus below are the ones these products had when this was written; they
move around, but the idea stays the same: add a **remote MCP server** (also
called a custom connector) by URL, with **no authentication** (no OAuth).

**claude.ai** (Pro, Max, Team or Enterprise): Settings → Connectors → Add
custom connector. Name it `gadget logs`, paste the URL with the token in it,
leave the advanced (OAuth) settings empty, and Add. In a chat, turn it on
from the tools menu. On Team and Enterprise plans an owner may have to add
the connector for the organization first.

**ChatGPT** (plans that allow custom connectors, with developer mode on):
Settings → Connectors (or Apps) → Create. Paste the URL with the token in
it, choose no authentication, and confirm you trust it. Then pick it in a
chat's tools.

**Claude Code**, on any machine:

```bash
claude mcp add --transport http gadget-logs https://gadget.astro.washington.edu/mcp \
    --header "Authorization: Bearer $(cat ~/gadget-logs-token)"
```

(Keep the token in a file of your own, mode 600, rather than in your shell
history.) On the gadget VM itself, a session started in a checkout of this
repo already has the server as `victorialogs`, through `.mcp.json` and the
loopback port `127.0.0.1:8081`, without a token.

**Testing by hand** (`initialize`, the first call any client makes):

```bash
curl -s -H 'Accept: application/json, text/event-stream' -H 'Content-Type: application/json' \
    -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"curl","version":"1"}}}' \
    "https://gadget.astro.washington.edu/mcp/$(cat ~/gadget-logs-token)"
```

It answers with `"serverInfo":{"name":"VictoriaLogs",...}`.

## 3. Ask

Good first questions: "Which services send logs?", "Top 20 paths for
service X over the last 30 days, live traffic only", "How many distinct
clients per day did X have this month?", "Which 404s on X are most common,
and where are they linked from?". The assistant writes LogsQL; `LOGS.md`
has the fields, the filters to use (`source:live`, `-parse_error:*`) and
tested queries it can start from. Pointing it at that file helps.

## The metrics server

`gadget-monitor-mcp-metrics` is VictoriaMetrics' own `mcp-victoriametrics`,
on the metrics database. Everything above applies, with these differences:

| | Logs | Metrics |
|---|---|---|
| URL with the token | `https://gadget.astro.washington.edu/mcp/<token>` | `https://gadget.astro.washington.edu/mcp-metrics/<token>` |
| URL for a Bearer header | `.../mcp` | `.../mcp-metrics` |
| Token on shire | `secrets/logs-mcp-token` | `secrets/metrics-mcp-token` |
| On this VM, no token (`.mcp.json`) | `victorialogs`, `127.0.0.1:8081` | `victoriametrics`, `127.0.0.1:8082` |
| Query language | LogsQL (`LOGS.md`) | PromQL / MetricsQL |

```bash
sudo -u astro-gadget cat /service/shire/gadget-monitor/secrets/metrics-mcp-token
claude mcp add --transport http gadget-metrics https://gadget.astro.washington.edu/mcp-metrics \
    --header "Authorization: Bearer $(cat ~/gadget-metrics-token)"
```

Each token opens only its own server: the logs token gets `404` on
`/mcp-metrics`, and the other way round.

**What the assistant will see.** Every series in the metrics database, for
the last year: the host checks, the collector's own health, the service VMs'
probes, and per-user CPU, memory and GPU use by username (the `users` and
`users_gpu` checks). No client IPs. This is no more than an anonymous
visitor to Grafana can already query through Grafana's API (only the Users
dashboard is admin-only, not the data behind it), which is why it has its
own token and can be handed out more widely than the logs one. Still keep
per-user numbers out of what you share.

**Its tools** (v1.21.0) all only read: `query` and `query_range` (PromQL /
MetricsQL), `metrics`, `labels`, `label_values`, `series`,
`metrics_metadata`, `tsdb_status` (series counts), `active_queries`,
`top_queries`, `metric_statistics`, `explain_query`, `prettify_query`, and
`documentation` (VictoriaMetrics' docs, bundled in the image). The ones that
need vmalert (`alerts`, `rules`), and the server's default-off ones
(`export` of raw samples, `flags`, `test_rules` and the relabel, retention
and downsampling debuggers), are switched off in `compose.yaml`. No tool
imports or deletes data.

**Ask.** The metric names and labels are in README.md, "Current checks";
pointing the assistant at that table helps. Some questions, with a query
for each that was tested against the live data (every series has a `host`
label):

| Question | Query the assistant can start from |
|---|---|
| Which hosts came closest to running out of memory this week? | `max_over_time((1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)[7d:5m])` |
| How long do NFS calls to shire take, per host? | `rate(gadget_nfs_rtt_seconds_total{fs="shire",op=~"READ\|WRITE\|GETATTR"}[1h]) / rate(gadget_nfs_ops_total{fs="shire",op=~"READ\|WRITE\|GETATTR"}[1h])` |
| Most processes stuck in D state today? | `max_over_time(gadget_processes{state="D"}[1d])` |
| Who used the most CPU today? | `topk(5, sum by (user) (rate(gadget_user_cpu_seconds_total[1d])))` |
| Is every check running? | `min by (host) (gadget_check_success)` |

## Changing or revoking a token

There is one token per server, shared by everyone who uses it. To change one
(someone left, or it was pasted somewhere it shouldn't be), write a new one
and restart the router; for the metrics server, use `metrics-mcp-token`:

```bash
sudo -u astro-gadget sh -c 'umask 077; head -c 32 /dev/urandom | od -An -tx1 | tr -d " \n" \
    > /service/shire/gadget-monitor/secrets/logs-mcp-token'
podman restart gadget-monitor-router
```

The router reads the tokens once, at start. Everyone then needs the new
URL or header. If a file is missing or isn't 32 to 128 hex digits, the
router logs a warning and that path (`/mcp` or `/mcp-metrics`) refuses
everyone.

## How it works

`router` (`router/httpd.conf`) passes `/mcp/<token>`, or `/mcp` with the
right Bearer header, to the MCP server's `/mcp` endpoint (MCP's "streamable
HTTP" transport) on the compose network, without the token; `/mcp-metrics`
likewise goes to the metrics server. The MCP servers query VictoriaLogs and
VictoriaMetrics on the compose network; neither database is reachable from
outside. The tokens are plaintext on shire so that people who can become
the service account can read them and hand them on; the router keeps them
only in memory (`/dev/shm`), as with the other secrets (SECRETS.md).

The router's request log goes to the systemd journal (LOGS.md), so it never
writes a token. For every path starting with `/mcp` (`/mcp-metrics`
included) it logs the path with the token masked (`/mcp/<redacted>`,
`/mcp-metrics/<redacted>`) and no query string; mod_proxy's error
messages, which would name the path, are switched off there; and any such
path that isn't an MCP route gets a 404 from the router itself, never
reaching Grafana (which logs the paths it doesn't find). So when a server
is down, the router's log shows the 500, 502 or 503 and, for a timeout,
proxy_http's
`AH01102` line, but not mod_proxy's usual explanation.
