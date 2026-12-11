# Querying the web logs from an AI assistant (MCP)

The web server logs this VM collects (README.md, "Logs") can be queried by
an AI assistant such as claude.ai, ChatGPT or Claude Code, through an MCP
server (`gadget-monitor-mcp-logs`, VictoriaLogs' own `mcp-victorialogs`).
Its tools only read: they run LogsQL queries, count records and list field
values. Nothing can be changed or deleted through it.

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

## Changing or revoking the token

There is one token, shared by everyone who uses the server. To change it
(someone left, or it was pasted somewhere it shouldn't be):

```bash
sudo -u astro-gadget sh -c 'umask 077; head -c 32 /dev/urandom | od -An -tx1 | tr -d " \n" \
    > /service/shire/gadget-monitor/secrets/logs-mcp-token'
podman restart gadget-monitor-router
```

The router reads the token once, at start. Everyone then needs the new
URL or header. If the file is missing or isn't 32 to 128 hex digits, the
router logs a warning and `/mcp` refuses everyone.

## How it works

`router` (`router/httpd.conf`) passes `/mcp/<token>`, or `/mcp` with the
right Bearer header, to the MCP server's `/mcp` endpoint (MCP's "streamable
HTTP" transport) on the compose network, without the token. The MCP server
queries VictoriaLogs on the compose network; VictoriaLogs itself is never
reachable from outside. The token is plaintext on shire so that people who
can become the service account can read it and hand it on; the router keeps it
only in memory (`/dev/shm`), as with the other secrets (SECRETS.md).

The router's request log goes to the systemd journal (LOGS.md), so it never
writes a token. For every path starting with `/mcp` it logs the path with
the token masked (`/mcp/<redacted>`) and no query string; mod_proxy's error
messages, which would name the path, are switched off there; and any such
path that isn't an MCP route gets a 404 from the router itself, never reaching
Grafana (which logs the paths it doesn't find). So when the server is down,
router's log shows the 500, 502 or 503 and, for a timeout, proxy_http's
`AH01102` line, but not mod_proxy's usual explanation.
