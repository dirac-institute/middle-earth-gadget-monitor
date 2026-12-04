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

# --- Who may see what (compose.yaml, x-access) --------------------------------
# Provisioning can't create an organization, add users or set folder
# permissions, so once Grafana answers, they are applied here through the API
# as admin, on every start, idempotently. They persist in grafana.db; a
# change made in the UI is put back at the next start.
#
# People come in through the SAML gate as <netid>@washington.edu
# (X-Remote-User, auth.proxy in compose.yaml), and Grafana creates them as
# Viewers of the main organization on their first visit. The NetIDs on the
# lists are created here ahead of that, with a random password nobody knows,
# so their access is in place before they first log in.
SUFFIX=@washington.edu
read -ra LOGS_USERS <<<"${GADGET_ACCESS_LOGS:-}"
read -ra DASHBOARD_USERS <<<"${GADGET_ACCESS_USERS_DASHBOARD:-}"
read -ra ADMINS <<<"${GADGET_ACCESS_GRAFANA_ADMINS:-}"

api() {   # api METHOD PATH [BODY]: prints the response; fails on HTTP errors
    curl -sf -K - -X "$1" -H 'Content-Type: application/json' ${org:+-H "X-Grafana-Org-Id: $org"} \
        ${3:+-d "$3"} "http://127.0.0.1:${GF_SERVER_HTTP_PORT:-3000}/api$2" \
        <<<"user = \"$GF_SECURITY_ADMIN_USER:$pw\""
}
warn() { echo "gadget: WARNING $*" >&2; }

user_id() {   # user_id NETID: print the user's id, creating the user if new
    local login=$1$SUFFIX
    api GET "/users/lookup?loginOrEmail=$login" 2>/dev/null | jq -er .id 2>/dev/null && return
    api POST /admin/users "$(jq -nc --arg l "$login" --arg n "$1" \
        --arg p "$(head -c 32 /dev/urandom | base64)" \
        '{login: $l, email: $l, name: $n, password: $p}')" | jq -er .id
}

# --- The Logs organization (README.md, "Logs") ---
# Raw web server logs carry client IPs, and Grafana can't keep viewers off
# one datasource within an organization, so the VictoriaLogs datasource lives
# in a second organization, whose only members are the logs list (as
# Editors, which Explore needs) and the admins. Grafana won't start if a
# provisioned datasource names an organization that doesn't exist, so the
# datasource is made here too. Sets LOGS_ORG to the organization's id.
LOGS_DS='{"name":"VictoriaLogs","uid":"victorialogs","type":"victoriametrics-logs-datasource",
 "access":"proxy","url":"http://victorialogs:9428","isDefault":true}'
LOGS_ORG=
setup_logs_org() {
    local org=
    api GET /orgs/name/Logs >/dev/null || api POST /orgs '{"name":"Logs"}' >/dev/null
    if ! org=$(api GET /orgs/name/Logs | jq -er .id); then
        warn "could not create the Logs organization"
        return
    fi
    LOGS_ORG=$org
    # Answers 409 when admin is already a member; that's fine.
    api POST "/orgs/$org/users" "{\"loginOrEmail\":\"$GF_SECURITY_ADMIN_USER\",\"role\":\"Admin\"}" >/dev/null || true
    if { api GET /datasources/uid/victorialogs >/dev/null &&
         api PUT /datasources/uid/victorialogs "$LOGS_DS" >/dev/null; } ||
       api POST /datasources "$LOGS_DS" >/dev/null; then
        echo "gadget: Logs organization (id $org) has the VictoriaLogs datasource"
    else
        warn "could not set up the VictoriaLogs datasource in the Logs organization"
    fi
}

# set_members ORG_ID WANT: make the organization's members exactly WANT, a
# JSON object {login: role}, plus admin.
set_members() {
    local o=$1 want=$2 id login role
    while read -r login role; do
        # 409 if already a member; the role is set either way below.
        api POST "/orgs/$o/users" "$(jq -nc --arg l "$login" --arg r "$role" '{loginOrEmail: $l, role: $r}')" \
            >/dev/null 2>&1 || true
        { id=$(api GET "/users/lookup?loginOrEmail=$login" | jq -er .id) &&
            api PATCH "/orgs/$o/users/$id" "{\"role\":\"$role\"}" >/dev/null; } ||
            warn "could not make $login $role in organization $o"
    done < <(jq -r 'to_entries[] | "\(.key) \(.value)"' <<<"$want")
    api GET "/orgs/$o/users" | jq -r --argjson want "$want" --arg admin "$GF_SECURITY_ADMIN_USER" \
        '.[] | select(.login != $admin and ($want[.login] == null)) | "\(.userId) \(.login)"' |
    while read -r id login; do
        if api DELETE "/orgs/$o/users/$id" >/dev/null; then
            echo "gadget: removed $login from organization $o"
        else
            warn "could not remove $login from organization $o"
        fi
    done
}

# logins NETID...: a JSON array of their logins.
logins() { printf '%s\n' "$@" | jq -Rnc --arg s "$SUFFIX" '[inputs | select(. != "") | . + $s]'; }

setup_access() {
    local _ id netid login admins want items code
    # Each step warns and goes on if it fails; one failure mustn't skip the rest.
    set +e
    for _ in $(seq 60); do
        sleep 5
        api GET /health >/dev/null && break
    done
    setup_logs_org

    for netid in "${LOGS_USERS[@]}" "${DASHBOARD_USERS[@]}" "${ADMINS[@]}"; do
        user_id "$netid" >/dev/null || warn "could not create user $netid$SUFFIX"
    done

    # Admins: Grafana server admin, and Admin of the main organization. Anyone
    # else who is a server admin (besides admin) goes back to Viewer.
    for netid in "${ADMINS[@]}"; do
        { id=$(user_id "$netid") &&
            api PUT "/admin/users/$id/permissions" '{"isGrafanaAdmin":true}' >/dev/null &&
            api PATCH "/orgs/1/users/$id" '{"role":"Admin"}' >/dev/null; } ||
            warn "could not make $netid an admin"
    done
    admins=$(logins "${ADMINS[@]}")
    api GET "/users?perpage=5000" | jq -r --argjson keep "$admins" --arg admin "$GF_SECURITY_ADMIN_USER" \
        '.[] | select(.isAdmin and .login != $admin and (.login | IN($keep[]) | not)) | "\(.id) \(.login)"' |
    while read -r id login; do
        if api PUT "/admin/users/$id/permissions" '{"isGrafanaAdmin":false}' >/dev/null &&
           api PATCH "/orgs/1/users/$id" '{"role":"Viewer"}' >/dev/null; then
            echo "gadget: $login is no longer an admin"
        else
            warn "could not demote $login"
        fi
    done
    echo "gadget: admins: ${ADMINS[*]:-(none but admin)}"

    if [ -n "$LOGS_ORG" ]; then
        want=$(jq -nc --argjson e "$(logins "${LOGS_USERS[@]}")" --argjson a "$admins" \
            '[($e[] | {(.): "Editor"}), ($a[] | {(.): "Admin"})] | add // {}')
        set_members "$LOGS_ORG" "$want"
        echo "gadget: Logs organization: $(jq -r 'keys | join(" ")' <<<"$want")"
    fi

    # The "Admin" folder (the Users (admin) dashboard): no role may see it, only
    # the users on the list (and admins, who always can). Then check that an
    # anonymous request is refused.
    items=$(for netid in "${DASHBOARD_USERS[@]}"; do
                user_id "$netid" || warn "no user $netid$SUFFIX for the Admin folder"
            done | jq -nc '{items: [inputs | {userId: ., permission: 1}]}')
    if api POST /folders/gadget-admin/permissions "$items" >/dev/null; then
        echo "gadget: Admin folder open to: ${DASHBOARD_USERS[*]:-admins only}"
    else
        warn "could not set the Admin folder's permissions; the per-user dashboard may be public"
    fi
    code=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${GF_SERVER_HTTP_PORT:-3000}/api/dashboards/uid/gadget-users")
    [ "$code" != 200 ] || warn "Admin folder is still visible anonymously"
}
if [ -n "${pw:-}" ]; then
    setup_access &
fi
unset pw

exec /run.sh "$@"
