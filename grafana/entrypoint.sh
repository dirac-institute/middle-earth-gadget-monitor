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

# The Logs organization and its VictoriaLogs datasource (README.md, "Logs").
# Raw web server logs carry client IPs, and Grafana can't keep anonymous
# viewers off one datasource within an organization, so the datasource lives
# in a second organization that anonymous access (mapped to the main one)
# never reaches. Who may enter it is the SAML gate's call (org=2 rules in
# saml/rules.conf); Grafana puts every user the gate names there
# (GF_USERS_AUTO_ASSIGN_ORG_ID in compose.yaml), so it must be number 2.
# Provisioning can't create an organization, and Grafana won't start if a
# provisioned datasource names one that doesn't exist, so both are made here
# through the API, idempotently, on every start.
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
    if [ "$org" != "${GF_USERS_AUTO_ASSIGN_ORG_ID:-}" ]; then
        echo "gadget: WARNING the Logs organization is number $org, but new users go to number ${GF_USERS_AUTO_ASSIGN_ORG_ID:-1} (compose.yaml) and the gate's org= rules (saml/rules.conf) must agree" >&2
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
if [ -n "${pw:-}" ] && [ ! -s "$DB" ]; then
    # A new grafana.db. Grafana won't create its admin user while new users go
    # to an organization that doesn't exist yet (GF_USERS_AUTO_ASSIGN_ORG_ID),
    # so it runs once with them going to the main one, long enough to make
    # the Logs organization, and is then stopped and started as usual.
    echo "gadget: new database; starting Grafana once to make the Logs organization"
    GF_USERS_AUTO_ASSIGN_ORG_ID=1 /run.sh "$@" > /dev/null 2>&1 &
    first=$!
    setup_logs_org
    kill "$first"
    wait "$first" || true
elif [ -n "${pw:-}" ]; then
    setup_logs_org &
fi
unset pw

exec /run.sh "$@"
