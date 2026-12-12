# Web server logs

The service VMs ship their Apache access and error logs to this VM, which
stores them in VictoriaLogs for 365 days (README.md, "Logs", has how the
pieces fit). This file is the reference for querying them, by hand or as an
agent, followed by the interface contract with the service VMs.

**Logs contain client IP addresses, user agents and request paths.** Never
put individual records, IPs or user agents into issues, PRs, commit messages
or anything else that leaves this VM; only aggregates (counts, top paths,
status codes).

## What a record looks like

Each record has the fields in contract C5 below. VictoriaLogs adds:

- `_time`: the record's `timestamp`;
- `_msg`: the original log line (`message`);
- `_stream`: `{logtype, service, source}`, the three stream fields. Filter on
  them first: they are indexed, so queries that name them are fast.

All values are stored as strings (`status:404` works; numeric comparisons
like `status:>=500` work too). Useful filters:

| Filter | Meaning |
|---|---|
| `service:<name>` | One service, by its name in `config/service_vms.toml` |
| `logtype:access` / `logtype:error` | Which Apache log |
| `source:live` | The running service. `legacy` is backfill, `test` connectivity checks: leave both out of traffic figures |
| `-parse_error:*` | Leave out lines the sender couldn't parse |

## Querying

**Through the MCP server** (`gadget-monitor-mcp-logs`). On this VM it is at
`http://127.0.0.1:8081/mcp`, and `.mcp.json` registers it for Claude Code
sessions started in a checkout of this repo, as `victorialogs`. From
anywhere else (claude.ai, ChatGPT, Claude Code on a laptop) it is at
`https://gadget.astro.washington.edu/mcp/<token>`; `MCP.md` says how to get
the token and connect. Its tools only read:
`query` runs LogsQL, `hits`, `stats_query` and `stats_query_range` count,
`field_values` and `streams` list values. Most take `start` and `end`
(RFC 3339).

**Over HTTP**, from a container on the compose network (port 9428 is not
published to the host), in the style CLAUDE.md uses for VictoriaMetrics:

```bash
podman exec gadget-monitor-collector python3 -c "import sys,urllib.request,urllib.parse; print(urllib.request.urlopen('http://victorialogs:9428/select/logsql/query?query='+urllib.parse.quote(sys.argv[1])).read().decode())" '_time:7d | uniq by (service)'
```

The answer is one JSON object per line. **In Grafana**, log in as admin
(your NetID must be on the Logs organization's rules in
`saml/rules.conf`), switch to the **Logs** organization (top left) and use
Explore with the
VictoriaLogs datasource. Anonymous viewers never see it.

Examples, checked against VictoriaLogs v1.54.0. Replace `<s>` with a service
name:

| Question | LogsQL |
|---|---|
| Which services are sending | `_time:7d \| uniq by (service)` |
| Top paths, last 30 days | `_time:30d service:<s> logtype:access source:live -parse_error:* \| stats by (path) count() hits \| sort by (hits desc) \| limit 20` |
| Distinct clients per day | `_time:30d service:<s> logtype:access source:live \| stats by (_time:1d) count_uniq(client_ip) clients` |
| Broken links, and where they're linked from | `_time:30d service:<s> logtype:access source:live status:404 \| stats by (path, referrer) count() hits \| sort by (hits desc)` |
| Responses by status | `_time:30d service:<s> logtype:access source:live \| stats by (status) count() hits` |
| Error log levels over time | `_time:7d service:<s> logtype:error source:live \| stats by (_time:1h, level) count() n` |
| Lines the sender couldn't parse | `_time:1d service:<s> parse_error:* \| stats by (parse_error) count() n` |
| Did a connectivity check arrive (C11) | `_time:15m service:<s> source:test` |

LogsQL reference: <https://docs.victoriametrics.com/victorialogs/logsql/>.

## Where Apache logs are kept

Every place a service's Apache log lines, or anything made from them, stay
on disk. Raw lines build up in two places only: the service VM's own log
files (30 days) and VictoriaLogs on this VM (365 days, 6 GiB).

**On each service VM** (the logship plan, #62; the contract doesn't fix
these, so check the service repo for the current values):

| What | Where | Holds | Bounded by |
|---|---|---|---|
| Apache's own log files, the record of truth | `/var/log/<service account>/apache/{access,error}.YYYY-MM-DD.log` (`LOG_DIR`), one pair per UTC day | Raw lines, unparsed, real client IPs | logship deletes files older than `LOGSHIP_KEEP_DAYS` (30) |
| logship's disk buffer | `LOGSHIP_STATE_DIR` (`/var/lib/logship` in the container) | Parsed records not yet accepted by this VM, plus Vector's read positions | 1 GiB; fills only while this VM is unreachable, then blocks |
| Backfill rejects and scratch copies | wherever the operator ran the backfill | Legacy lines that failed to parse, and the copied legacy files | By hand |

**On this VM** (this repo):

| What | Where | Holds | Bounded by |
|---|---|---|---|
| VictoriaLogs | `/local/gadget-monitor/vl` | Every record: the raw line (`_msg`) and its parsed fields, client IPs included | 365 days, or 6 GiB, whichever comes first (oldest days dropped) |
| Its backup | `/service/shire/gadget-monitor/backup/vl/YYYYMMDD` | The same, one directory per day, copied hourly by the backup container | Follows VictoriaLogs: a day is removed once VictoriaLogs has dropped it (past 365 days, or at the 6 GiB cap) |
| GoAccess state and reports | `/local/gadget-monitor/goaccess/{state,reports}` | Aggregates per service (counts by path, status, day, browser...), IPs anonymized to /24. No raw lines | Rebuilt from VictoriaLogs every night, so it covers what VictoriaLogs holds; a few MB per service |
| The router's request log | the systemd journal (podman's `journald` log driver), `podman logs gadget-monitor-router` | One line per request to this VM: ingest POSTs (service name, status, size), report and Grafana requests (MCP paths with the token masked, MCP.md). Not the log records themselves | journald's own limits, shared with the rest of the system |
| The VM's reverse proxy (not in this repo) | `/var/log/httpd/access_log*`, root only | One line per request through `https://gadget.astro.washington.edu/`, real client IPs. Not the records in the bodies | logrotate: weekly, 4 weeks kept (about 30-60 MB a week now) |

Nothing else keeps them: Grafana and the MCP server query VictoriaLogs and
store no results, and ingestion has no spool on this side (a request is
either stored or refused). What an AI assistant connected through the MCP
server reads ends up in that service's chat history, outside this VM.

## Interface contract v1

This section is word-for-word identical in the service VM plan and the gadget VM plan. Neither side may rely on anything about the other that is not written here.

### C1. Endpoint

Clients send `POST https://gadget.astro.washington.edu/insert/jsonline`. The gadget VM's reverse proxy terminates TLS and forwards to `127.0.0.1:8080`, where the SAML gate passes this path, without a login, to the gadget's router. Only `POST` is accepted on this path. Clients send no query string; the router discards any it receives.

### C2. Authentication

HTTP Basic auth. The username is the service name (the `service` field, C5). The password is random, at least 32 characters, and issued per service by the gadget admin (C10). Missing or wrong credentials get `401`. In v1 the gadget does not check that each record's `service` matches the username; clients must keep them equal.

### C3. Request body

One JSON object per line (NDJSON), UTF-8, lines separated by `\n`, no enclosing array. Clients send `Content-Type: application/x-ndjson` and may send `Content-Encoding: gzip`. A request body, as sent, is at most 8 MiB; larger bodies get `413`. Clients should send at most 4 MiB uncompressed or 10,000 records per request, and flush at least every 10 s.

### C4. How the gadget stores records

The gadget stores each record in VictoriaLogs with `_time` taken from `timestamp`, `_msg` taken from `message`, and stream fields `service`, `logtype` and `source`. All other fields are stored as sent. The gadget sets this server-side; clients do not.

### C5. Record schema

Clients send exactly these fields and no others. Optional fields are omitted when they have no value: never `""`, `null` or `"-"`. Integers are JSON numbers.

| Field | Type | When present | Meaning |
| --- | --- | --- | --- |
| `timestamp` | string, RFC 3339 with offset | always | When Apache logged the event, from the log line itself (exception: C6) |
| `message` | string | always | The original log line exactly as Apache wrote it, no trailing newline (exception: C7) |
| `service` | string, `^[a-z][a-z0-9-]{0,39}$` | always | Stable service name, the same as its `name` in the gadget monitor's `config/service_vms.toml` |
| `logtype` | `access` or `error` | always | Which Apache log the line came from |
| `source` | `live`, `legacy` or `test` | always | Running service, backfill, or connectivity check (C11) |
| `vm` | string | always | FQDN of the VM that shipped the record |
| `log_file` | string | always | Basename of the source file, or the backfill's `--name` |
| `client_ip` | string | access, parsed | From `%a`: the real client after `mod_remoteip` |
| `method` | string | access, parsed | Request method |
| `path` | string | access, parsed | Request target as logged, query string included |
| `protocol` | string | access, parsed | For example `HTTP/1.1` |
| `status` | integer | access, parsed | Final status (`%>s`) |
| `bytes` | integer | access, parsed, not `-` | Response body bytes (`%b`) |
| `referrer` | string | access, parsed, not `-` | `Referer` header |
| `user_agent` | string | access, parsed, not `-` | `User-Agent` header |
| `user` | string | access, parsed, not `-` | Authenticated user (`%u`) |
| `level` | string | error, parsed | Apache error level, for example `error` or `notice` |
| `module` | string | error, parsed | Apache module, for example `core` |
| `parse_error` | string | parse failed | Short reason; parsed fields are then absent |

Lines longer than 16 KiB are dropped by the client and counted locally, never truncated.

### C6. Parse failures

A **live** line that fails to parse is still sent, with the always-present fields, `parse_error`, and `timestamp` set to when logship read it. A **legacy** line that fails to parse, or whose time cannot be read, is not sent; the backfill run counts it. A legacy line without a trustworthy time would otherwise land at "now".

### C7. Apache access log format

Access log lines are exactly Apache's combined format with `%a` as the client address:

```
LogFormat "%a %l %u %t \"%r\" %>s %b \"%{Referer}i\" \"%{User-Agent}i\"" combined_remoteip
```

The gadget parses access `message` values with GoAccess's `COMBINED` format, so changing this format is a contract change. The one permitted rewrite: backfill of legacy common-format lines appends `  "-" "-" ` to `message` so it parses as combined. Error log lines are Apache 2.4's default `ErrorLogFormat`; the gadget does not parse error `message` values. Containers run with `TZ=UTC`.

### C8. Responses and delivery

| Response | Meaning | Client action |
| --- | --- | --- |
| `2xx` | Accepted | Done. VictoriaLogs skips individual invalid JSON lines and still answers `2xx`, so clients must only send valid JSON |
| `401` | Bad credentials | Log an error, keep buffering, retry slowly |
| `413` | Body too large | Split the batch |
| `429`, `5xx`, timeout, connection error | Gadget unavailable | Retry with exponential backoff up to 5 min, buffering on disk |

Delivery is at-least-once: a retry can duplicate records, and v1 has no deduplication key. Arrival order is not guaranteed; records may arrive minutes or days late. Normally a live line is queryable on the gadget within 60 s of Apache writing it.

### C9. Accepted time window

The gadget keeps records whose `timestamp` lies between now minus the retention period and now plus 2 days. Records outside that window are dropped silently by VictoriaLogs and counted on the gadget. The retention period is 365 days, pending the records-schedule decision; the gadget plan owns the number.

### C10. Registering a service

| Step | Who | Action |
| --- | --- | --- |
| 1 | Service owner | Picks `service` (its `service_vms.toml` name) and asks the gadget admin for ingest credentials |
| 2 | Gadget admin | Generates a password and adds a bcrypt entry for user `service` to the gadget's ingest htpasswd file on shire, then reloads the router |
| 3 | Gadget admin | Passes the password to the owner out of band: never in git, a PR or an issue |
| 4 | Service owner | Writes it to `/service/shire/<service>/secrets/logship-ingest-password`, mode `0600`, owned by the service account |
| 5 | Service owner | Deploys logship and runs the connectivity check (C11) |
| 6 | Gadget admin | Confirms the test record arrived. Nothing else is configured: reports and queries pick up new `service` values automatically |

Revoking access is removing the htpasswd entry and reloading the router.

### C11. Connectivity check

The client side runs `logship check`, which sends one record with `source` set to `test` and the current time, and expects `2xx`. The gadget side confirms with the LogsQL query `_time:15m service:<name> source:test`. The same check by hand, with the current time substituted:

```
curl -fsS -u "example:$(cat /service/shire/example/secrets/logship-ingest-password)" \
  -H 'Content-Type: application/x-ndjson' --data-binary @- \
  https://gadget.astro.washington.edu/insert/jsonline <<'EOF'
{"timestamp":"2026-12-01T12:00:00Z","message":"192.0.2.1 - - [01/Dec/2026:12:00:00 +0000] \"GET /logship-check HTTP/1.1\" 200 0 \"-\" \"logship-check\"","service":"example","logtype":"access","source":"test","vm":"example.astro.washington.edu","log_file":"check","client_ip":"192.0.2.1","method":"GET","path":"/logship-check","protocol":"HTTP/1.1","status":200,"bytes":0,"user_agent":"logship-check"}
EOF
```

### C12. Changing the contract

This is version v1. A change edits this section in both plans in the same change and bumps the version. Adding an optional field is v1.1; clients send it only once the gadget plan lists it. Removing or renaming a field, or changing a format, is v2 and needs a coordinated deploy.

