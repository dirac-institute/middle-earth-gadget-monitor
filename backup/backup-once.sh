#!/bin/bash
# One backup run: local state in /data -> /shire/latest (and /shire/daily once
# a day). Sourced with --lib, it only defines the helper functions used by
# backup-loop.sh.
#
# Layout written on shire (each copy is self-contained):
#   <kind>/vm/                 vmbackup output, updated incrementally
#   <kind>/grafana.db          consistent SQLite copy
#   <kind>/BACKUP_COMPLETE     written last; removed before a copy starts
#   vl/YYYYMMDD/               one VictoriaLogs day partition (datadb, indexdb)
#   vl/YYYYMMDD/BACKUP_COMPLETE  the partition's fingerprint, written last
set -uo pipefail

VM_URL="${GADGET_VM_URL:?GADGET_VM_URL must be set}"
VL_URL="${GADGET_VL_URL:-}"
STATE=/data/.backup-state
# Hard cap from the 10 GB shire budget: latest + daily <= 9 GB plus grafana.db.
LOCAL_LIMIT_BYTES="${LOCAL_LIMIT_BYTES:-4831838208}"   # 4.5 GiB
# The logs get what the metrics backups leave of the 10 GB, less a margin
# for grafana.db and for partitions that grow during a run.
SHIRE_LIMIT_BYTES="${SHIRE_LIMIT_BYTES:-9500000000}"
# VictoriaLogs' -retention.maxDiskSpaceUsageBytes (compose.yaml). Above 90 %
# of it, the oldest days are being dropped for space, not for age.
VL_CAP_BYTES="${VL_CAP_BYTES:-6442450944}"             # 6 GiB
VL_RETENTION_DAYS="${VL_RETENTION_DAYS:-365}"
# VictoriaLogs reports snapshot paths under its own -storageDataPath.
VL_STORAGE=/storage
DAILY_EVERY_S=$((24 * 3600 - 600))

log() { echo "$(date -u +%FT%TZ) backup: $*" >&2; }

state_get() { [ -f "$STATE" ] && sed -n "s/^$1=//p" "$STATE" | tail -1; }
state_set() {
    local tmp="$STATE.tmp"
    { [ -f "$STATE" ] && grep -v "^$1=" "$STATE"; echo "$1=$2"; } > "$tmp"
    mv -f "$tmp" "$STATE"
}

push_metrics() {
    curl -fsS --max-time 10 --data-binary @- "$VM_URL/api/v1/import/prometheus" \
        || log "could not push metrics to $VM_URL"
}

# Emitted every 5 minutes so dashboards always have a recent value.
report_status() {
    local vm_bytes
    vm_bytes="$(du -sb /data/vm 2>/dev/null | cut -f1)"
    {
        echo "gadget_storage_bytes{location=\"local_vm\"} ${vm_bytes:-0}"
        echo "gadget_storage_limit_bytes{location=\"local_vm\"} $LOCAL_LIMIT_BYTES"
        local v
        v="$(state_get shire_bytes)";             [ -n "$v" ] && echo "gadget_storage_bytes{location=\"shire_backup\"} $v"
        v="$(state_get last_success_latest)";     [ -n "$v" ] && echo "gadget_backup_last_success_timestamp_seconds{kind=\"latest\"} $v"
        v="$(state_get last_success_daily)";      [ -n "$v" ] && echo "gadget_backup_last_success_timestamp_seconds{kind=\"daily\"} $v"
        v="$(state_get last_duration_s)";         [ -n "$v" ] && echo "gadget_backup_duration_seconds $v"
        for r in ok failed refused_unseeded refused_oversize; do
            [ "$(state_get last_result)" = "$r" ] && echo "gadget_backup_last_result{result=\"$r\"} 1" \
                                                  || echo "gadget_backup_last_result{result=\"$r\"} 0"
        done
        if [ -n "$VL_URL" ]; then
            v="$(state_get last_success_vl)";     [ -n "$v" ] && echo "gadget_backup_last_success_timestamp_seconds{kind=\"vl\"} $v"
            v="$(state_get vl_partitions)";       [ -n "$v" ] && echo "gadget_backup_vl_partitions $v"
            for r in ok failed refused_oversize; do
                [ "$(state_get last_result_vl)" = "$r" ] && echo "gadget_backup_vl_last_result{result=\"$r\"} 1" \
                                                         || echo "gadget_backup_vl_last_result{result=\"$r\"} 0"
            done
        fi
    } | push_metrics
}

backup_to() {
    local kind="$1" dst="/shire/$1"
    log "starting $kind"
    mkdir -p "$dst" || return 1
    rm -f "$dst/BACKUP_COMPLETE" || return 1
    vmbackup -loggerLevel=WARN \
        -storageDataPath=/data/vm \
        -snapshot.createURL="$VM_URL/snapshot/create" \
        -dst="fs://$dst/vm" || return 1
    if [ -f /data/grafana/grafana.db ]; then
        # .backup gives a consistent copy while Grafana is running. Write it
        # on local tmp first so SQLite never takes locks on NFS.
        rm -f /tmp/grafana.db
        sqlite3 /data/grafana/grafana.db ".backup '/tmp/grafana.db'" || return 1
        cp /tmp/grafana.db "$dst/grafana.db.tmp" && mv -f "$dst/grafana.db.tmp" "$dst/grafana.db" || return 1
        rm -f /tmp/grafana.db
    fi
    date -u +%FT%TZ > "$dst/BACKUP_COMPLETE" || return 1
    state_set "last_success_$kind" "$(date +%s)"
    log "finished $kind"
}

# Fingerprint of a live partition: its two parts.json name every part on
# disk, and change whenever a part is added or merged away.
vl_fingerprint() {
    cat "$1/datadb/parts.json" "$1/indexdb/parts.json" 2>/dev/null | md5sum | cut -d' ' -f1
}

vl_post() { curl -fsS --max-time 60 -X POST "$VL_URL$1"; }

# Copies one day partition from an instant snapshot. Parts are immutable
# files, so rsync sends only the parts made since the last copy. The
# fingerprint is the snapshot's: creating it flushes logs still in memory,
# so it can hold more than the live listing showed a moment before.
vl_copy_partition() {
    local day="$1" dst="/shire/vl/$1" snap
    snap="$(vl_post "/internal/partition/snapshot/create?partition_prefix=$day" | tr -d '[]" \n')" || return 1
    case "$snap" in
        "$VL_STORAGE/partitions/$day/snapshots/"*) ;;
        *) log "vl $day: unexpected snapshot path '$snap'"; return 1 ;;
    esac
    local rc=0 src="/data/vl${snap#"$VL_STORAGE"}"
    mkdir -p "$dst" && rm -f "$dst/BACKUP_COMPLETE" \
        && rsync -rt --delete --exclude=/BACKUP_COMPLETE "$src/" "$dst/" \
        && vl_fingerprint "$src" > "$dst/BACKUP_COMPLETE" || rc=1
    vl_post "/internal/partition/snapshot/delete?path=$snap" >/dev/null \
        || log "vl $day: could not delete snapshot $snap"
    return "$rc"
}

# VictoriaLogs: each day partition whose parts changed since its last copy
# (today's every hour; an older day after a backfill or a merge).
backup_vl() {
    local parts=/data/vl/partitions
    [ -d "$parts" ] || { log "vl: no $parts yet; nothing to back up"; return 0; }
    # Snapshots left behind by a run that was killed.
    vl_post "/internal/partition/snapshot/delete_stale?max_age=1h" >/dev/null \
        || { state_set last_result_vl failed; return 1; }

    local vm_bytes vl_bytes
    vm_bytes="$(du -sbc /shire/latest /shire/daily 2>/dev/null | tail -1 | cut -f1)"
    vl_bytes="$(du -sb --exclude=snapshots "$parts" | cut -f1)"
    if [ $(( vm_bytes + vl_bytes )) -gt "$SHIRE_LIMIT_BYTES" ]; then
        log "REFUSED vl: $vl_bytes bytes of logs on top of $vm_bytes of metrics backups is over $SHIRE_LIMIT_BYTES"
        state_set last_result_vl refused_oversize
        return 1
    fi

    mkdir -p /shire/vl || { state_set last_result_vl failed; return 1; }
    local d day oldest="" rc=0 copied=0
    for d in "$parts"/[0-9]*; do
        [ -d "$d" ] || continue
        day="${d##*/}"
        [ -n "$oldest" ] || oldest="$day"
        [ "$(cat "/shire/vl/$day/BACKUP_COMPLETE" 2>/dev/null)" = "$(vl_fingerprint "$d")" ] && continue
        if vl_copy_partition "$day"; then
            copied=$((copied + 1))
        else
            log "vl $day: copy failed"; rc=1
        fi
    done

    # Drop the days VictoriaLogs has dropped: past retention, or the oldest
    # ones while it is at its disk cap. Never just because they are missing
    # locally: after a lost /local they are the only copy.
    local cutoff
    cutoff="$(date -u -d "@$(( $(date +%s) - (VL_RETENTION_DAYS + 1) * 86400 ))" +%Y%m%d)"
    if [ -n "$oldest" ] && [ "$vl_bytes" -gt $(( VL_CAP_BYTES * 9 / 10 )) ] && [ "$oldest" -gt "$cutoff" ]; then
        cutoff="$oldest"
    fi
    for d in /shire/vl/[0-9]*; do
        if [ ! -d "$d" ] || [ "${d##*/}" -ge "$cutoff" ]; then continue; fi
        log "vl ${d##*/}: dropped locally, removing its backup"
        rm -rf "$d" || rc=1
    done

    state_set vl_partitions "$(find /shire/vl -mindepth 2 -maxdepth 2 -name BACKUP_COMPLETE | wc -l)"
    if [ "$rc" -eq 0 ]; then
        state_set last_success_vl "$(date +%s)"
        state_set last_result_vl ok
        log "vl: copied $copied changed partition(s)"
    else
        state_set last_result_vl failed
    fi
    return "$rc"
}

backup_metrics() {
    local size
    size="$(du -sb /data/vm | cut -f1)"
    if [ "$size" -gt "$LOCAL_LIMIT_BYTES" ]; then
        log "REFUSED: local database is $size bytes, over the $LOCAL_LIMIT_BYTES limit"
        state_set last_result refused_oversize
        return 1
    fi

    local rc=0
    backup_to latest || rc=1
    if [ "$rc" -eq 0 ]; then
        local last_daily
        last_daily="$(state_get last_success_daily)"
        if [ -z "$last_daily" ] || [ $(( $(date +%s) - last_daily )) -ge "$DAILY_EVERY_S" ]; then
            backup_to daily || rc=1
        fi
    fi
    if [ "$rc" -eq 0 ]; then state_set last_result ok; else state_set last_result failed; log "FAILED"; fi
    return "$rc"
}

main() {
    if [ ! -e /data/.seeded ]; then
        log "REFUSED: /data/.seeded missing; run init.sh (restore or --fresh) first"
        state_set last_result refused_unseeded
        return 1
    fi

    local start rc=0
    start="$(date +%s)"
    # Independent: a refused or failed metrics backup doesn't stop the logs'.
    backup_metrics || rc=1
    if [ -n "$VL_URL" ]; then backup_vl || { rc=1; log "vl FAILED"; }; fi
    state_set last_duration_s $(( $(date +%s) - start ))
    state_set shire_bytes "$(du -sb /shire | cut -f1)"
    return "$rc"
}

if [ "${1:-}" != "--lib" ]; then
    # The lock lives here, not in the loop, so a manual run
    # (podman exec ... backup-once.sh) can never overlap a scheduled one.
    exec 9>/tmp/backup.lock
    flock -n 9 || { log "another backup is running; skipping"; exit 0; }
    main
    rc=$?
    report_status
    exit "$rc"
fi
