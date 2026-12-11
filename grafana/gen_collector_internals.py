#!/usr/bin/env python3
"""Generates grafana/dashboards/collector-internals.json (the source of truth for it).

    python3 grafana/gen_collector_internals.py > grafana/dashboards/collector-internals.json

Is gadget-monitor itself working: did each check run, are the SSH sessions
up, are backups current. Moved off Hosts overview (issue #32), which is the
landing page and should show the hosts, not the monitor. Colors match Hosts
overview (fixed per host, dark theme).
"""
import json, sys

DS = {"type": "prometheus", "uid": "victoriametrics"}
HOST_COLORS = {"arnor": "#3987e5", "gondor": "#d95926", "shire": "#008300"}  # as on Hosts overview
GOOD, WARN, CRIT = "#0ca30c", "#fab219", "#d03b3b"
pid = 0

def target(expr, legend, ref="A", instant=False):
    # Not both: a stat panel shows every frame, so range + instant doubles each value.
    return {"datasource": DS, "expr": expr, "legendFormat": legend, "refId": ref,
            "range": not instant, "instant": instant}

def host_overrides():
    return [{"matcher": {"id": "byRegexp", "options": f"/^{h}/"},
             "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": c}}]}
            for h, c in HOST_COLORS.items()]

def panel(kind, title, grid, targets, desc="", unit=None, overrides=None, custom=None, options=None, **defaults):
    global pid
    pid += 1
    fc = {"defaults": {**({"unit": unit} if unit else {}), **defaults}, "overrides": overrides or []}
    if custom is not None:
        fc["defaults"]["custom"] = custom
    return {"id": pid, "type": kind, "title": title, "description": desc, "datasource": DS,
            "gridPos": dict(zip("xywh", grid)), "targets": targets, "fieldConfig": fc,
            "options": options or {}}

def ts(title, grid, targets, desc, unit):
    return panel("timeseries", title, grid, targets, desc, unit, host_overrides(),
                 {"drawStyle": "line", "lineWidth": 2, "fillOpacity": 0, "showPoints": "never",
                  "spanNulls": 600000, "axisSoftMin": 0},
                 {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                  "tooltip": {"mode": "multi", "sort": "desc"}})

def row(title, y):
    global pid
    pid += 1
    return {"id": pid, "type": "row", "title": title, "collapsed": False,
            "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []}

def state_timeline(title, grid, targets, desc, on, off):
    return panel("state-timeline", title, grid, targets, desc, None, None,
                 {"lineWidth": 0, "fillOpacity": 80},
                 {"showValue": "never", "mergeValues": True, "rowHeight": 0.8,
                  "legend": {"showLegend": False}, "tooltip": {"mode": "single"}},
                 mappings=[{"type": "value", "options": {
                     "1": {"text": on, "color": GOOD, "index": 0},
                     "0": {"text": off, "color": CRIT, "index": 1}}}],
                 color={"mode": "thresholds"},
                 thresholds={"mode": "absolute", "steps": [{"color": CRIT, "value": None}, {"color": GOOD, "value": 1}]})

def stat(title, grid, targets, desc, unit, steps, decimals=None, mappings=None):
    d = {"color": {"mode": "thresholds"}, "thresholds": {"mode": "absolute", "steps": steps}}
    if mappings: d["mappings"] = mappings
    if decimals is not None: d["decimals"] = decimals
    return panel("stat", title, grid, targets, desc, unit, None, None,
                 {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                  "colorMode": "value", "graphMode": "none", "textMode": "value_and_name",
                  "justifyMode": "auto", "orientation": "horizontal"}, **d)

H = 'host=~"$host"'
panels = [
    row("Health", 0),
    state_timeline("Check status", (0, 1, 16, 12),
        [target(f'max by (host, check) (gadget_check_success{{{H}}})', "{{host}} / {{check}}")],
        "Did each check run and exit successfully? FAIL covers errors, timeouts, skipped (still stuck from last run), and host unreachable. 'Check outcome by reason' below says which.",
        "OK", "FAIL"),
    state_timeline("SSH session", (16, 1, 8, 4),
        [target(f'max by (host) (gadget_ssh_connected{{{H}}})', "{{host}}")],
        "Whether the collector's persistent SSH session (and remote agent) is up.", "Connected", "Down"),
    stat("Last backup", (16, 5, 8, 4),
        [target('time() - max(gadget_backup_last_success_timestamp_seconds{kind="latest"})', "hourly", instant=True),
         target('time() - max(gadget_backup_last_success_timestamp_seconds{kind="daily"})', "daily", "B", instant=True),
         target('time() - max(gadget_backup_last_success_timestamp_seconds{kind="vl"})', "logs", "C", instant=True)],
        "Age of the newest complete backup on /service/shire. Hourly (metrics) and logs (VictoriaLogs, also hourly) should stay under ~1h; daily under ~1d. A logs backup refused for size shows as gadget_backup_vl_last_result{result=\"refused_oversize\"}.",
        "s", [{"color": GOOD, "value": None}, {"color": WARN, "value": 2 * 3600}, {"color": CRIT, "value": 26 * 3600}]),
    stat("Storage", (16, 9, 8, 4),
        [target('max(gadget_storage_bytes{location="local_vm"})', "local DB", instant=True),
         target('max(gadget_storage_bytes{location="shire_backup"})', "shire backups", "B", instant=True)],
        "Local database (limit 4.5 GiB; backups refuse above it) and total backup size on shire, metrics and logs (hard budget 10 GB). 'Gadget metrics storage' has the trend.",
        "bytes", [{"color": GOOD, "value": None}, {"color": WARN, "value": 4e9}, {"color": CRIT, "value": 4.8e9}], decimals=1),
    row("Checks and sessions", 13),
    ts("Check duration", (0, 14, 12, 8),
       [target(f'gadget_check_duration_seconds{{{H}}}', "{{host}} / {{check}}")],
       "Wall time of each check on the target.", "s"),
    ts("Check outcome by reason", (12, 14, 12, 8),
       [target(f'sum by (host, status) (gadget_check_status{{{H}, status!="ok"}})', "{{host}} {{status}}")],
       "Number of checks per host in each non-OK state: error, timeout, skipped_running (previous run still stuck), unreachable (no session), lost (session died mid-check).",
       "short"),
    ts("Clock skew", (0, 22, 8, 8),
       [target(f'gadget_clock_skew_seconds{{{H}}}', "{{host}}")],
       "Target clock minus collector clock, from ping round trips. Check timestamps use the target's clock.",
       "s"),
    ts("SSH reconnects", (8, 22, 8, 8),
       [target(f'increase(gadget_ssh_reconnects_total{{{H}}}[1h])', "{{host}}")],
       "Session drops per hour. Should be 0 in normal operation.", "short"),
    ts("Lines dropped", (16, 22, 8, 8),
       [target(f'gadget_check_lines_dropped{{{H}}} > 0', "{{host}} / {{check}}")],
       "Malformed or excess (>500) output lines discarded by the collector. Empty is good.",
       "short"),
    # Web server logs from the service VMs (README.md, "Logs").
    row("Logs pipeline", 30),
    ts("Time since last log record", (0, 31, 8, 8),
       [target('time() - max by (service, logtype) (gadget_logs_last_record_timestamp_seconds)', "{{service}} {{logtype}}")],
       "Age of each service's newest live record in VictoriaLogs. A line that keeps climbing is a service that stopped "
       "sending (or a quiet site: error logs can be silent for days). Services silent for over 7 days drop off.",
       "s"),
    ts("Log records per 5 minutes", (8, 31, 8, 8),
       [target('max by (service, logtype) (gadget_logs_records_5m)', "{{service}} {{logtype}}")],
       "Live records received for each service in the 5 minutes before each probe.", "short"),
    ts("Log rows ingested and dropped", (16, 31, 8, 8),
       [target('sum(increase(gadget_vl_rows_ingested_total[1h]))', "ingested"),
        target('sum by (reason) (increase(gadget_vl_rows_dropped_total[1h])) > 0', "dropped: {{reason}}", "B")],
       "Per hour. Dropped: too_old/too_new are outside the accepted window (365 days back, 2 days ahead); "
       "too_long_line over VictoriaLogs' line limit; invalid_request counts requests with a line that isn't JSON.",
       "short"),
    ts("Logs database size", (0, 39, 12, 8),
       [target('max(gadget_vl_data_bytes)', "VictoriaLogs data"),
        target('max(gadget_vl_disk_limit_bytes)', "cap (oldest days dropped above it)", "B")],
       "Size of VictoriaLogs on /local against its -retention.maxDiskSpaceUsageBytes cap. At the cap it silently "
       "drops the oldest days, so history gets shorter than 365 days.",
       "bytes"),
    state_timeline("Logs probe", (12, 39, 12, 8),
        [target('max(gadget_logs_probe_success)', "VictoriaLogs")],
        "Whether the collector could query VictoriaLogs.", "OK", "FAIL"),
    # The disk tracker writes once per scan (daily), hence last_over_time.
    row("Disk tracker", 47),
    stat("Last disk scan", (0, 48, 6, 4),
        [target('time() - last_over_time(gadget_disk_tracker_last_success_timestamp_seconds[8d])', "{{target}}", instant=True)],
        "Age of the newest complete disk-tracker scan of each target (README.md, 'Disk tracker'). Scans start about a day apart and take hours.",
        "s", [{"color": GOOD, "value": None}, {"color": WARN, "value": 2 * 86400}, {"color": CRIT, "value": 3 * 86400}]),
    stat("Disk scan running", (6, 48, 6, 4),
        [target('last_over_time(gadget_disk_tracker_scan_running[8d])', "{{target}}", instant=True)],
        "Whether a scan is in progress now. A deploy or restart stops a running scan; the container carries on with it when it starts, losing only the directory under the root it was in.",
        None, [{"color": "text", "value": None}], mappings=[{"type": "value", "options": {
            "1": {"text": "Scanning", "index": 0}, "0": {"text": "Idle", "index": 1}}}]),
    stat("Disk scan duration", (12, 48, 6, 4),
        [target('last_over_time(gadget_disk_tracker_scan_seconds[8d])', "{{target}}", instant=True)],
        "Wall time of the last complete scan: walking the tree on the host, then building the database.",
        "s", [{"color": "text", "value": None}]),
    stat("Unreadable directories", (18, 48, 6, 4),
        [target('last_over_time(gadget_disk_tracker_unreadable_dirs[8d])', "{{target}}", instant=True)],
        "Directories the scan's login could not list in the last scan. What is in them is missing from every total.",
        "short", [{"color": "text", "value": None}]),
    ts("Disk scan elapsed time", (0, 52, 12, 8),
       [target('gadget_disk_tracker_scan_elapsed_seconds', "{{target}}")],
       "How long the running scan has taken so far, pushed every 5 minutes, counted from its start even across restarts. Each scan draws a ramp; its top is the scan's duration. A flat stretch is a scan stopped (a deploy) or failed and retried.",
       "s"),
    ts("Disk scan rate", (12, 52, 12, 8),
       [target('rate(gadget_disk_tracker_scan_dirs_answered[20m])', "{{target}}")],
       "Directories the walker answers per second during a scan, averaged over 20 minutes: what to watch when changing its threads in config/disk_tracker.toml. Cold metadata on the host's disks is much slower than a warm cache.",
       "short"),
]

dash = {
    "uid": "gadget-collector-internals",
    "title": "Gadget collector internals",
    "description": "Whether gadget-monitor itself is working: check runs, SSH sessions to each host, backups, the logs pipeline.",
    "tags": ["gadget-monitor"],
    "schemaVersion": 41,
    "editable": False,
    "graphTooltip": 1,
    "refresh": "5m",
    "time": {"from": "now-24h", "to": "now"},
    "timepicker": {},
    "timezone": "browser",
    "templating": {"list": [{
        "name": "host", "label": "Host", "type": "query", "datasource": DS,
        "query": {"query": "label_values(gadget_ssh_connected, host)", "refId": "host"},
        "definition": "label_values(gadget_ssh_connected, host)",
        "refresh": 2, "multi": True, "includeAll": True, "allValue": ".*",
        "current": {"selected": True, "text": ["All"], "value": ["$__all"]}, "sort": 1}]},
    "panels": panels,
}
json.dump(dash, sys.stdout, indent=2)
print()
