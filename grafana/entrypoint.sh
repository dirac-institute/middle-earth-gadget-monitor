#!/bin/bash
# Make the admin password file on shire authoritative.
#
# Grafana only reads GF_SECURITY_ADMIN_PASSWORD when it first creates the
# admin user, so on an existing (or restored) grafana.db we reset the password
# from the file before starting. The file is read with a timeout so a hung
# shire delays startup by seconds, not forever.
set -euo pipefail

PW_FILE=/run/secrets/grafana/grafana-admin-password
DB="$GF_PATHS_DATA/grafana.db"

if pw="$(timeout -k 5 20 cat "$PW_FILE" 2>/dev/null)" && [ -n "$pw" ]; then
    export GF_SECURITY_ADMIN_PASSWORD="$pw"
    if [ -s "$DB" ]; then
        grafana cli --homepath "$GF_PATHS_HOME" --config "$GF_PATHS_CONFIG" \
            admin reset-admin-password --password-from-stdin <<<"$pw" >/dev/null \
            && echo "gadget: admin password synced from $PW_FILE" \
            || echo "gadget: WARNING could not reset admin password" >&2
    fi
else
    echo "gadget: WARNING $PW_FILE unreadable; admin password left unchanged" >&2
fi

# The VictoriaLogs datasource plugin, installed in the image (Dockerfile), is
# copied into the plugins directory on /local whenever its version changes.
plugin_src=/usr/share/grafana/gadget-plugins/victoriametrics-logs-datasource
plugin_dst="$GF_PATHS_PLUGINS/victoriametrics-logs-datasource"
if ! cmp -s "$plugin_src/plugin.json" "$plugin_dst/plugin.json"; then
    rm -rf "$plugin_dst"
    mkdir -p "$GF_PATHS_PLUGINS"
    cp -r "$plugin_src" "$plugin_dst" && echo "gadget: installed $plugin_dst"
fi

# Make the provisioned "Admin" folder (per-user usage) admin-only. File
# provisioning can't set folder permissions, so once Grafana answers, remove
# every role's grant on it (org admins always keep access), then confirm an
# anonymous request is refused. The permissions persist in grafana.db; this
# re-applies them on every start in case someone edited them in the UI.
lock_admin_folder() {
    local api=http://127.0.0.1:${GF_SERVER_HTTP_PORT:-3000}/api code
    for _ in $(seq 60); do
        sleep 5
        curl -sf -o /dev/null -K - -X POST -H 'Content-Type: application/json' \
            -d '{"items":[]}' "$api/folders/gadget-admin/permissions" \
            <<<"user = \"$GF_SECURITY_ADMIN_USER:$pw\"" || continue
        code=$(curl -s -o /dev/null -w '%{http_code}' "$api/dashboards/uid/gadget-users")
        if [ "$code" = 200 ]; then
            echo "gadget: WARNING Admin folder is still visible anonymously" >&2
        else
            echo "gadget: Admin folder restricted to admins (anonymous gets $code)"
        fi
        return
    done
    echo "gadget: WARNING could not restrict the Admin folder; per-user dashboard may be public" >&2
}
# The Logs organization and its VictoriaLogs datasource (README.md, "Logs").
# Raw web server logs carry client IPs, and Grafana can't keep anonymous
# viewers off one datasource within an organization, so the datasource lives
# in a second organization that anonymous access (mapped to the main one)
# never reaches. Provisioning can't create an organization, and Grafana won't
# start if a provisioned datasource names one that doesn't exist, so both are
# made here through the API, idempotently, on every start.
LOGS_DS='{"name":"VictoriaLogs","uid":"victorialogs","type":"victoriametrics-logs-datasource",
 "access":"proxy","url":"http://victorialogs:9428","isDefault":true}'
api() {   # api METHOD PATH [BODY]: prints the response; fails on HTTP errors
    curl -sf -K - -X "$1" -H 'Content-Type: application/json' ${org:+-H "X-Grafana-Org-Id: $org"} \
        ${3:+-d "$3"} "http://127.0.0.1:${GF_SERVER_HTTP_PORT:-3000}/api$2" \
        <<<"user = \"$GF_SECURITY_ADMIN_USER:$pw\""
}
setup_logs_org() {
    local _ org=
    for _ in $(seq 60); do
        sleep 5
        api GET /health >/dev/null && break
    done
    api GET /orgs/name/Logs >/dev/null || api POST /orgs '{"name":"Logs"}' >/dev/null
    org=$(api GET /orgs/name/Logs | sed -n 's/^{"id":\([0-9]*\),.*/\1/p')
    if [ -z "$org" ]; then
        echo "gadget: WARNING could not create the Logs organization" >&2
        return
    fi
    # Answers 409 when admin is already a member; that's fine.
    api POST "/orgs/$org/users" "{\"loginOrEmail\":\"$GF_SECURITY_ADMIN_USER\",\"role\":\"Admin\"}" >/dev/null || true
    if api GET /datasources/uid/victorialogs >/dev/null; then
        api PUT /datasources/uid/victorialogs "$LOGS_DS" >/dev/null
    else
        api POST /datasources "$LOGS_DS" >/dev/null
    fi && echo "gadget: Logs organization (id $org) has the VictoriaLogs datasource" \
       || echo "gadget: WARNING could not set up the VictoriaLogs datasource in the Logs organization" >&2
}
if [ -n "${pw:-}" ]; then
    lock_admin_folder &
    setup_logs_org &
fi
unset pw

exec /run.sh "$@"
