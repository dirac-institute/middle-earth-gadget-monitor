#!/bin/bash
# Grant or revoke a service VM's right to send logs (contract C10).
#
#   sudo tools/logs_ingest_user.sh add <service>      # prints a new password once
#   sudo tools/logs_ingest_user.sh remove <service>
#   sudo tools/logs_ingest_user.sh list
#
# <service> is the service's name in config/service_vms.toml, which is also
# the `service` field of every record it sends. The bcrypt entries live in
# logs-ingest.htpasswd in the secrets directory on shire (mode 600, owned by
# the service account); the router copies that file at start, so this
# restarts it (a second or two of 503s on Grafana). Hand the password to the
# service's owner out of band: never in git, a PR or an issue.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# SVC_USER and GADGET_SHIRE_DIR, as init.sh wrote them.
# shellcheck source=/dev/null
source "$REPO_DIR/.env"
FILE="$GADGET_SHIRE_DIR/secrets/logs-ingest.htpasswd"
ROUTER=gadget-monitor-router

usage() { sed -n '4,6s/^# *//p' "$0" >&2; exit 2; }
as_svc() { timeout 60 sudo -u "$SVC_USER" "$@"; }
# Writes stdin to $FILE through a temporary file, so a failure leaves it as it was.
# shellcheck disable=SC2016  # expanded by the inner sh
write_file() {
    as_svc sh -c 'umask 077; cat > "$1.tmp" && mv -f "$1.tmp" "$1"' _ "$FILE"
}
current() { as_svc cat "$FILE" 2>/dev/null || true; }
restart_front() {
    podman restart "$ROUTER" >/dev/null
    echo "restarted $ROUTER; it now has:" >&2
    podman logs --since 30s "$ROUTER" 2>&1 | grep 'logs-ingest.htpasswd' | tail -1 >&2 || true
}

[ $# -ge 1 ] || usage
cmd="$1"
case "$cmd" in
list)
    current | cut -d: -f1
    exit 0 ;;
add|remove)
    [ $# -eq 2 ] || usage
    svc="$2" ;;
*)
    usage ;;
esac
if ! [[ "$svc" =~ ^[a-z][a-z0-9-]{0,39}$ ]]; then
    echo "error: '$svc' isn't a valid service name (^[a-z][a-z0-9-]{0,39}\$, contract C5)" >&2
    exit 2
fi

others="$(current | grep -v "^$svc:" || true)"
if [ "$cmd" = remove ]; then
    if ! current | grep -q "^$svc:"; then
        echo "$svc has no ingest credentials; nothing to do" >&2
        exit 0
    fi
    printf '%s' "${others:+$others$'\n'}" | write_file
    echo "removed $svc" >&2
    restart_front
    exit 0
fi

if ! grep -q "^name *= *\"$svc\"" "$REPO_DIR/config/service_vms.toml"; then
    echo "warning: $svc is not a name in config/service_vms.toml" >&2
fi
pw="$(head -c 60 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 40)"
[ ${#pw} -eq 40 ] || { echo "error: could not generate a password" >&2; exit 1; }
entry="$(htpasswd -niBC 10 "$svc" <<<"$pw")"
printf '%s\n' "${others:+$others$'\n'}$entry" | sed '/^$/d' | write_file
echo "added $svc" >&2
restart_front
echo "Password for $svc (shown once; hand it over out of band):" >&2
echo "$pw"
