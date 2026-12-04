#!/bin/bash
# ok and fail always succeed, so "test && ok || fail" is if-then-else here.
# shellcheck disable=SC2015
#
# Test the gadget side of the log pipeline against interface contract v1
# (README.md, "Logs"): post tests/contract-v1.ndjson and edge cases through
# the front door, then look at what VictoriaLogs stored.
#
#   INGEST_PASSWORD=... tests/contract_test.sh
#
# INGEST_PASSWORD is the password of ingest user "example" (add it with
# tools/logs_ingest_user.sh add example, remove it again afterwards).
# FRONT (default http://127.0.0.1:8083, front without the SAML gate; with
# http://127.0.0.1:8080, through the gate, only the Grafana checks fail,
# since they need a login) is the front door, and QUERY_IN
# (default gadget-monitor-collector) a container on the compose network with
# python3, from which VictoriaLogs is queried. Prints one line per check and
# exits non-zero if any failed. The records it sends are source:test or
# service:example, so they never show up as a real service's traffic.
set -uo pipefail

FRONT="${FRONT:-http://127.0.0.1:8083}"
QUERY_IN="${QUERY_IN:-gadget-monitor-collector}"
PW="${INGEST_PASSWORD:?set INGEST_PASSWORD to the password of ingest user example}"
HERE="$(cd "$(dirname "$0")" && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
failed=0

ok()   { echo "PASS $*"; }
fail() { echo "FAIL $*"; failed=1; }
expect() {   # expect WANT DESCRIPTION CURL-ARGS...: checks the HTTP status
    local want="$1" what="$2" got
    shift 2
    got=$(curl -s -o "$TMP/body" -w '%{http_code}' "$@")
    [ "$got" = "$want" ] && ok "$what ($got)" || fail "$what: want $want, got $got $(head -c 200 "$TMP/body")"
}
auth() { printf 'user = "example:%s"\n' "$PW"; }
post() {   # post FILE [CURL-ARGS...]: post as example, print the status
    local f="$1"
    shift
    auth | curl -s -o "$TMP/body" -w '%{http_code}' -K - -H 'Content-Type: application/x-ndjson' \
        --data-binary @"$f" "$@"
}
vl() {   # vl PATH QUERY: GET from VictoriaLogs inside the compose network
    podman exec "$QUERY_IN" python3 -c 'import sys, urllib.request, urllib.parse
print(urllib.request.urlopen("http://victorialogs:9428" + sys.argv[1] + urllib.parse.quote(sys.argv[2])).read().decode())' "$1" "$2"
}
dropped() { vl /metrics "" | sed -n 's/^vl_rows_dropped_total{reason="too_small_timestamp"} //p'; }

# A unique timestamp (microseconds) identifies this run's records.
now=$(date -u +%Y-%m-%dT%H:%M:%S.%6NZ)
yesterday=$(date -u -d "@$(( $(date +%s) - 86400 ))" +%Y-%m-%dT%H:%M:%SZ)
clf() { date -u -d "$1" '+%d/%b/%Y:%H:%M:%S +0000'; }
sed -e "s/@NOW@/$now/g" -e "s|@NOW_CLF@|$(clf "${now%.*}Z")|g" \
    -e "s/@NOW_ERR@/$(date -u -d "${now%.*}Z" '+%a %b %d %H:%M:%S.000000 %Y')/g" \
    -e "s/@YESTERDAY@/$yesterday/g" -e "s|@YESTERDAY_CLF@|$(clf "$yesterday")|g" \
    "$HERE/contract-v1.ndjson" > "$TMP/fixture.ndjson"
head -1 "$TMP/fixture.ndjson" > "$TMP/c11.ndjson"

# --- the front door (C1-C3, C8) ---
expect 401 "POST without credentials" -X POST --data-binary @"$TMP/c11.ndjson" "$FRONT/insert/jsonline"
expect 401 "POST with a wrong password" -u example:wrong --data-binary @"$TMP/c11.ndjson" "$FRONT/insert/jsonline"
expect 405 "GET /insert/jsonline" "$FRONT/insert/jsonline"
head -c $((9 * 1024 * 1024)) /dev/zero | tr '\0' 'x' > "$TMP/big"
got=$(post "$TMP/big" "$FRONT/insert/jsonline")
[ "$got" = 413 ] && ok "9 MiB body ($got)" || fail "9 MiB body: want 413, got $got"
for p in /select/logsql/query /select/vmui/ /insert/elasticsearch/_bulk /insert/loki/api/v1/push /insert/jsonline/x; do
    expect 404 "GET $p" "$FRONT$p"
done
expect 404 "POST /insert/elasticsearch/_bulk" -X POST -u "example:$PW" --data-binary @"$TMP/c11.ndjson" "$FRONT/insert/elasticsearch/_bulk"
expect 200 "Grafana home page through the front door" "$FRONT/"
expect 200 "Grafana API through the front door" "$FRONT/api/health"
code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 -H 'Connection: Upgrade' -H 'Upgrade: websocket' \
    -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' \
    -H "Origin: $FRONT" "$FRONT/api/live/ws")
[ "$code" = 101 ] && ok "Grafana Live WebSocket through the front door ($code)" || fail "Grafana Live WebSocket: got $code"

# --- posting records (C3, C4, C9) ---
before=$(dropped)
got=$(post "$TMP/fixture.ndjson" "$FRONT/insert/jsonline?_stream_fields=vm&_time_field=nope")
[[ "$got" == 2?? ]] && ok "fixture, with a client query string ($got)" || fail "fixture: got $got $(head -c 200 "$TMP/body")"
gz_ts=$(date -u +%Y-%m-%dT%H:%M:%S.%6NZ)
sed "s/$now/$gz_ts/" "$TMP/c11.ndjson" | gzip > "$TMP/c11.gz"
got=$(post "$TMP/c11.gz" -H 'Content-Encoding: gzip' "$FRONT/insert/jsonline")
[[ "$got" == 2?? ]] && ok "gzip body ($got)" || fail "gzip body: got $got"
sed "s/$now/$(date -u -d '-400 days' +%FT%TZ)/" "$TMP/c11.ndjson" > "$TMP/old.ndjson"
got=$(post "$TMP/old.ndjson" "$FRONT/insert/jsonline")
[[ "$got" == 2?? ]] && ok "record 400 days old accepted at the door ($got)" || fail "old record: got $got"
sleep 3

# --- what VictoriaLogs stored (C4, C9) ---
q() { vl "/select/logsql/query?query=" "$1"; }
range="_time:[$now, $now]"
n=$(q "$range service:example" | grep -c .)
[ "$n" = 6 ] && ok "all 6 of the fixture's current records stored" || fail "stored $n of the fixture's 6 current records"
rec=$(q "$range service:example source:test")
echo "$rec" | grep -q "\"_time\":\"${now%Z}" && ok "_time is the record's timestamp" || fail "_time: $rec"
echo "$rec" | grep -q '"_stream":"{logtype=\\"access\\",service=\\"example\\",source=\\"test\\"}"' \
    && ok "_stream is exactly service, logtype, source (client query string ignored)" || fail "_stream: $rec"
echo "$rec" | grep -q '"_msg":"192.0.2.1 - - \[' && ok "_msg is the message" || fail "_msg: $rec"
echo "$rec" | grep -q '"timestamp"\|"message"' && fail "timestamp/message kept as fields: $rec" || ok "timestamp and message not duplicated as fields"
n=$(q "_time:[$yesterday, $yesterday] service:example source:legacy" | grep -c .)
[ "$n" -ge 1 ] && ok "legacy record from yesterday stored" || fail "legacy record from yesterday missing"
n=$(q "_time:[$gz_ts, $gz_ts] service:example" | grep -c .)
[ "$n" = 1 ] && ok "gzip record stored" || fail "gzip record: $n stored"
after=$(dropped)
[ "${after:-0}" -gt "${before:-0}" ] && ok "400-day-old record dropped and counted ($before -> $after)" \
    || fail "too_small_timestamp counter didn't rise ($before -> $after)"

exit $failed
