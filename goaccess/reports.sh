#!/bin/bash
# GoAccess traffic reports, one static HTML page per service, built from the
# access logs in VictoriaLogs (README.md, "Logs").
#
#   reports.sh loop           what the container runs: every 10 minutes, add
#                             new records to each report; at 03:30 Pacific,
#                             rebuild every report from scratch
#   rebuild <service>         rebuild one report now, through podman exec
#
# Each service has a GoAccess database (state/<service>/db) and a cursor, the
# end of the last window added (state/<service>/cursor). An update feeds the
# records from the cursor to 2 minutes ago, in time order. Records that
# arrive with an earlier time (a backfill, a delayed delivery) only reach the
# report at the next rebuild, which replays all of retention a day at a time.
# Test records (source:test) and lines the sender couldn't parse are left
# out; client IPs are anonymized.
set -uo pipefail

VL="${GADGET_VL_URL:-http://victorialogs:9428}"
STATE=/srv/goaccess/state
REPORTS=/srv/goaccess/reports
INTERVAL_S=600
LAG_S=120
RETENTION_DAYS=365
REBUILD_AT=0330                    # HHMM, Pacific
FILTER='logtype:access source:in(live, legacy) -parse_error:*'

log() { echo "$(date -u +%FT%TZ) reports: $*" >&2; }
query() { curl -sf --max-time 600 "$VL/select/logsql/query" --data-urlencode "query=$1"; }
ts() { date -u -d "$1" +%Y-%m-%dT%H:%M:%SZ; }

services() {
    query "_time:${RETENTION_DAYS}d $FILTER | uniq by (service)" | jq -r .service \
        | grep -E '^[a-z][a-z0-9-]{0,39}$'
}

# feed SERVICE START END: add the records in [START, END) to the service's
# database and rewrite its report. Fails, adding nothing, if the query fails.
feed() {
    local svc="$1" dir="$STATE/$1"
    mkdir -p "$dir/db" "$REPORTS/$svc"
    query "_time:[$2, $3) service:$svc $FILTER | sort by (_time) | fields _msg" > "$dir/window.json" \
        || { log "$svc: query for $2..$3 failed"; return 1; }
    jq -r ._msg "$dir/window.json" \
        | goaccess - --log-format=COMBINED --persist --restore --db-path="$dir/db" \
              --anonymize-ip --no-progress --html-report-title="$svc" -o "$dir/index.html" \
        || { log "$svc: goaccess failed on $2..$3"; return 1; }
    cp "$dir/index.html" "$REPORTS/$svc/index.html.new" && mv -f "$REPORTS/$svc/index.html.new" "$REPORTS/$svc/index.html"
}

# A rebuild and an update of the same service never run at once.
locked() {
    mkdir -p "$STATE/$2"
    (flock 9 && "$1" "$2") 9> "$STATE/$2/lock"
}

update_one() {
    local svc="$1" cursor end
    if ! cursor=$(cat "$STATE/$svc/cursor" 2>/dev/null); then
        rebuild_one "$svc"
        return
    fi
    end=$(ts "-$LAG_S seconds")
    feed "$svc" "$cursor" "$end" && echo "$end" > "$STATE/$svc/cursor"
}

rebuild_one() {
    local svc="$1" first day next end n=0
    log "$svc: rebuilding"
    first=$(query "_time:${RETENTION_DAYS}d service:$svc $FILTER | stats min(_time) as first" | jq -r .first) \
        || { log "$svc: can't find its oldest record"; return 1; }
    [[ "$first" == 2* ]] || { log "$svc: no records to rebuild from"; return 1; }
    rm -rf "$STATE/$svc/db" "$STATE/$svc/cursor"
    end=$(ts "-$LAG_S seconds")
    day=$(date -u -d "$first" +%Y-%m-%dT00:00:00Z)
    while [[ "$day" < "$end" ]]; do
        next=$(ts "$day + 1 day")
        [[ "$next" < "$end" ]] || next="$end"
        feed "$svc" "$day" "$next" || return 1
        day="$next"
        n=$((n + 1))
    done
    echo "$end" > "$STATE/$svc/cursor"
    log "$svc: rebuilt from $first ($n days)"
}

write_index() {
    local f svc
    {
        echo '<!doctype html><html><head><meta charset="utf-8"><title>Web traffic reports</title>'
        echo '<style>body{font-family:sans-serif;margin:2em}td{padding:.2em 1em .2em 0}</style></head><body>'
        echo '<h1>Web traffic reports</h1><p>One GoAccess report per service, from its Apache access log.'
        echo 'Updated every 10 minutes; late records appear after the nightly rebuild. Client IPs are anonymized.</p>'
        echo '<table><tr><th align="left">Service</th><th align="left">Last updated (UTC)</th></tr>'
        for f in "$REPORTS"/*/index.html; do
            [ -f "$f" ] || continue
            svc=$(basename "$(dirname "$f")")
            echo "<tr><td><a href=\"$svc/\">$svc</a></td><td>$(date -u -r "$f" '+%F %H:%M')</td></tr>"
        done
        echo '</table></body></html>'
    } > "$REPORTS/index.html.new" && mv -f "$REPORTS/index.html.new" "$REPORTS/index.html"
}

run_all() {   # run_all update_one|rebuild_one
    local svc list
    list=$(services) || { log "can't list services (VictoriaLogs down?)"; return; }
    for svc in $list; do
        locked "$1" "$svc"
    done
    write_index
}

cmd=$(basename "$0")
if [ "$cmd" != rebuild ]; then
    cmd="${1:-}"
    shift
fi
case "$cmd" in
rebuild)
    [ -n "${1:-}" ] || { echo "usage: rebuild <service>" >&2; exit 2; }
    locked rebuild_one "$1" && write_index ;;
loop)
    mkdir -p "$STATE" "$REPORTS"
    while true; do
        today=$(TZ=America/Los_Angeles date +%F)
        if [ "$(TZ=America/Los_Angeles date +%H%M)" -ge "$REBUILD_AT" ] \
           && [ "$(cat "$STATE/last-rebuild" 2>/dev/null)" != "$today" ]; then
            run_all rebuild_one
            echo "$today" > "$STATE/last-rebuild"
        else
            run_all update_one
        fi
        now=$(date +%s)
        sleep $(( INTERVAL_S - now % INTERVAL_S ))
    done ;;
*)
    sed -n '5,8s/^# *//p' "$0" >&2
    exit 2 ;;
esac
