"""Logs pipeline probe: is each service VM still sending its web server logs,
and how full is VictoriaLogs.

Every few minutes, asks VictoriaLogs (LogsQL stats) when each service's
newest live record was and how many arrived in the last 5 minutes, and reads
its own /metrics: rows ingested and dropped, data size, and the disk cap. A
service that stops shipping shows up as a freshness that stops advancing on
Gadget collector internals. See README.md, "Logs".
"""

import asyncio
import json
import logging
import math
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime

from metrics_storage import parse_metrics

VL_URL = os.environ.get("GADGET_VL_URL", "http://victorialogs:9428")
LOGS_INTERVAL_S = 300
LOGS_OFFSET_S = 105                        # clear of the other probes
FRESHNESS_WINDOW = "7d"                    # services silent longer than this drop off
SERVICE_RE = re.compile(r"[a-z][a-z0-9-]{0,39}")

# VictoriaLogs' drop counters, by the reason label used here. An invalid JSON
# line counts its request in vl_http_errors_total, not a row.
DROP_REASONS = {
    ("vl_rows_dropped_total", 'reason="too_small_timestamp"'): "too_old",
    ("vl_rows_dropped_total", 'reason="too_big_timestamp"'): "too_new",
    ("vl_rows_dropped_total", 'reason="too_many_fields"'): "too_many_fields",
    ("vl_too_long_lines_skipped_total", ""): "too_long_line",
    ("vl_http_errors_total", 'path="/insert/jsonline"'): "invalid_request",
}
SIZE_UNITS = {"": 1, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12,
              "KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "TiB": 2**40}

log = logging.getLogger("collector")


def logsql(query):
    """Blocking. Runs a LogsQL query; returns its rows as dicts."""
    body = urllib.parse.urlencode({"query": query}).encode()
    with urllib.request.urlopen(f"{VL_URL}/select/logsql/query", data=body, timeout=60) as resp:
        return [json.loads(line) for line in resp.read().decode().splitlines() if line.strip()]


def parse_size(value):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGT]i?B)?", value)
    return float(m[1]) * SIZE_UNITS[m[2] or ""] if m else None


def read_logs():
    """Blocking; run it in a thread. Returns Prometheus import lines (no timestamps)."""
    out = []
    last = logsql(f"_time:{FRESHNESS_WINDOW} source:live | stats by (service, logtype) max(_time) as last")
    recent = {(r["service"], r["logtype"]): int(r["n"]) for r in
              logsql("_time:5m source:live | stats by (service, logtype) count() as n")}
    for r in last:
        # Labels are stored for a year: only names the contract allows (C5).
        if not (SERVICE_RE.fullmatch(r["service"]) and r["logtype"] in ("access", "error")):
            continue
        lb = f'{{service="{r["service"]}",logtype="{r["logtype"]}"}}'
        ts = datetime.fromisoformat(r["last"]).timestamp()
        out.append(f"gadget_logs_last_record_timestamp_seconds{lb} {ts:.3f}")
        out.append(f"gadget_logs_records_5m{lb} {recent.get((r['service'], r['logtype']), 0)}")

    with urllib.request.urlopen(f"{VL_URL}/metrics", timeout=30) as resp:
        text = resp.read().decode()
    vl = parse_metrics(text)
    out.append(f"gadget_vl_rows_ingested_total {sum(v for (n, _), v in vl.items() if n == 'vl_rows_ingested_total'):.0f}")
    for (name, lb), reason in DROP_REASONS.items():
        out.append(f'gadget_vl_rows_dropped_total{{reason="{reason}"}} {vl.get((name, "{" + lb + "}" if lb else ""), 0):.0f}')
    out.append(f"gadget_vl_data_bytes {sum(v for (n, _), v in vl.items() if n == 'vl_data_size_bytes'):.0f}")
    m = re.search(r'^flag\{name="retention.maxDiskSpaceUsageBytes", value="([^"]*)"', text, re.M)
    cap = m and parse_size(m[1])
    if cap:
        out.append(f"gadget_vl_disk_limit_bytes {cap:.0f}")
    return out


async def logs_loop(writer):
    while True:
        now = time.time()
        await asyncio.sleep(math.floor((now - LOGS_OFFSET_S) / LOGS_INTERVAL_S + 1)
                            * LOGS_INTERVAL_S + LOGS_OFFSET_S - now)
        ts_ms = int(time.time() * 1000)
        try:
            lines = await asyncio.wait_for(asyncio.to_thread(read_logs), 120)
            ok = 1
        except Exception as e:
            log.warning("logs probe failed: %r", e)
            lines, ok = [], 0
        writer.add([f"{line} {ts_ms}" for line in lines + [f"gadget_logs_probe_success {ok}"]])
