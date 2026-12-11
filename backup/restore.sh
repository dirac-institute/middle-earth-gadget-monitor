#!/bin/bash
# Restore local state from a shire backup. Run by init.sh with the stack
# stopped:  restore.sh latest|daily
# or, with only VictoriaLogs stopped, to restore just the logs:  restore.sh vl
#
# Expects /data (local state, empty vm/ and grafana/) and /shire (backups,
# read-only). Writes /data/.seeded on success, which allows backups to run.
# The logs come from /shire/vl, the same for latest and daily.
set -euo pipefail

kind="${1:?usage: restore.sh latest|daily|vl}"
src="/shire/$kind"

# Copies every complete day partition; a partition whose copy was
# interrupted has no BACKUP_COMPLETE and is left out.
restore_vl() {
    [ -d /shire/vl ] || { echo "no logs backup at /shire/vl; skipping logs"; return 0; }
    mkdir -p /data/vl/partitions
    [ -z "$(find /data/vl/partitions -mindepth 1 -print -quit)" ] || { echo "/data/vl/partitions is not empty" >&2; exit 1; }
    local d n=0 skipped=0
    for d in /shire/vl/[0-9]*; do
        [ -d "$d" ] || continue
        if [ ! -f "$d/BACKUP_COMPLETE" ]; then
            echo "logs: ${d##*/} is incomplete; skipped" >&2
            skipped=$((skipped + 1)); continue
        fi
        cp -r "$d" "/data/vl/partitions/${d##*/}"
        rm -f "/data/vl/partitions/${d##*/}/BACKUP_COMPLETE"
        n=$((n + 1))
    done
    echo "logs: restored $n day partition(s), skipped $skipped"
}

if [ "$kind" = vl ]; then
    restore_vl
    exit 0
fi

[ -f "$src/BACKUP_COMPLETE" ] || { echo "no complete backup at $src" >&2; exit 1; }
[ -z "$(find /data/vm /data/grafana -mindepth 1 -print -quit)" ] || { echo "/data/vm or /data/grafana is not empty" >&2; exit 1; }

vmrestore -loggerLevel=WARN -src="fs://$src/vm" -storageDataPath=/data/vm
if [ -f "$src/grafana.db" ]; then
    install -m 0640 "$src/grafana.db" /data/grafana/grafana.db
fi
restore_vl
echo "restored $kind backup of $(cat "$src/BACKUP_COMPLETE") at $(date -u +%FT%TZ)" > /data/.seeded
cat /data/.seeded
