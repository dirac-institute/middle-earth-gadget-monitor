#!/bin/sh
# Read the credentials off shire once, at start, into /dev/shm (memory).
# /service/shire is hard-mounted and mod_authn_file reads its file on every
# request, so serving them from shire would let a shire outage hang
# ingestion and the reports. A credential change therefore takes effect when
# this container restarts. A secret that can't be read refuses everyone on
# its paths.
#
#   logs-ingest.htpasswd    bcrypt, one user per service VM; used as is
#                           (tools/logs_ingest_user.sh manages it)
#   logs-reports-password   plaintext; hashed here for the user "reports"
#   logs-mcp-token          plaintext hex; written into httpd's config as
#                           MCP_TOKEN (router/httpd.conf)
#   metrics-mcp-token       the same, as METRICS_MCP_TOKEN
set -eu

SRC=/run/secrets/router
DST=/dev/shm/router
umask 077
mkdir -p "$DST"

# read_secret NAME: print the secret's first line, or fail (with a warning).
read_secret() {
    if ! timeout 20 head -n 1 "$SRC/$1" 2>/dev/null; then
        echo "gadget: WARNING $SRC/$1 unreadable; nobody can use its paths" >&2
        return 1
    fi
}

if timeout 20 cat "$SRC/logs-ingest.htpasswd" > "$DST/logs-ingest.htpasswd.tmp" 2>/dev/null; then
    echo "gadget: logs-ingest.htpasswd: $(grep -c : "$DST/logs-ingest.htpasswd.tmp" || true) sender(s)"
else
    : > "$DST/logs-ingest.htpasswd.tmp"
    echo "gadget: WARNING $SRC/logs-ingest.htpasswd unreadable; no service can send logs" >&2
fi
mv -f "$DST/logs-ingest.htpasswd.tmp" "$DST/logs-ingest.htpasswd"

# htpasswd reads the password from stdin (-i), so it never shows in ps.
: > "$DST/logs-reports.htpasswd"
if pw=$(read_secret logs-reports-password) && [ -n "$pw" ]; then
    printf '%s' "$pw" | htpasswd -niB reports > "$DST/logs-reports.htpasswd"
    echo "gadget: /reports/ open to user reports"
fi
unset pw

# define_token SECRET NAME PATH: add `Define NAME <token>` to httpd's config.
# The token goes into the config verbatim, so only hex is accepted. Without a
# good one, a random token nobody knows keeps PATH shut.
define_token() {
    if token=$(read_secret "$1") && echo "$token" | grep -qxE '[0-9a-f]{32,128}'; then
        echo "gadget: $3 open to the $1 holder"
    else
        [ -z "${token:-}" ] || echo "gadget: WARNING $1 is not 32-128 hex digits; $3 is shut" >&2
        token=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')
    fi
    echo "Define $2 $token" >> "$DST/mcp-token.conf"
    unset token
}
: > "$DST/mcp-token.conf"
define_token logs-mcp-token MCP_TOKEN /mcp
define_token metrics-mcp-token METRICS_MCP_TOKEN /mcp-metrics

exec "$@"
