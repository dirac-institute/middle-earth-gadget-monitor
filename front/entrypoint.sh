#!/bin/sh
# Copy the htpasswd files off shire once, at start. /service/shire is
# hard-mounted and mod_authn_file reads its file on every request, so serving
# them from shire would let a shire outage hang ingestion and the reports. A
# credential change therefore takes effect when this container restarts
# (tools/logs_ingest_user.sh does that). A file that can't be read is left
# empty, which refuses everyone on its paths.
set -eu

SRC=/run/secrets/front
DST=/dev/shm/front
mkdir -p "$DST"
for f in logs-ingest.htpasswd logs-reports.htpasswd; do
    if timeout 20 cat "$SRC/$f" > "$DST/$f.tmp" 2>/dev/null; then
        echo "gadget: $f: $(grep -c : "$DST/$f.tmp" || true) user(s)"
    else
        : > "$DST/$f.tmp"
        echo "gadget: WARNING $SRC/$f unreadable; nobody can use its paths" >&2
    fi
    mv -f "$DST/$f.tmp" "$DST/$f"
done

exec "$@"
