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
#                           MCP_TOKEN (front/httpd.conf)
set -eu

SRC=/run/secrets/front
DST=/dev/shm/front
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

# The token goes into the config verbatim, so only hex is accepted. Without a
# good one, a random token nobody knows keeps /mcp shut.
if token=$(read_secret logs-mcp-token) && echo "$token" | grep -qxE '[0-9a-f]{32,128}'; then
    echo "gadget: /mcp open to the logs-mcp-token holder"
else
    [ -z "${token:-}" ] || echo "gadget: WARNING logs-mcp-token is not 32-128 hex digits; /mcp is shut" >&2
    token=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')
fi
echo "Define MCP_TOKEN $token" > "$DST/mcp-token.conf"
unset token

exec "$@"
