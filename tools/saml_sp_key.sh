#!/bin/bash
# Make the SAML gate's key and certificate (saml/README.md), once, before
# registering the site with UW. They go in the secrets directory on shire,
# mode 600, owned by the service account; the gate reads them at start.
#
#   sudo tools/saml_sp_key.sh
#
# Refuses to replace an existing pair: UW's SP Registry holds the
# certificate, so a new key means updating the registration too. To do that
# on purpose, remove the two files first.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# SVC_USER, SVC_FQDN and GADGET_SHIRE_DIR, as init.sh wrote them.
# shellcheck source=/dev/null
source "$REPO_DIR/.env"
DIR="$GADGET_SHIRE_DIR/secrets"

as_svc() { timeout 60 sudo -u "$SVC_USER" "$@"; }

if as_svc test -e "$DIR/saml-sp.key" || as_svc test -e "$DIR/saml-sp.crt"; then
    echo "error: $DIR/saml-sp.{key,crt} already exist; not replacing them" >&2
    exit 1
fi

# Self-signed is what SAML expects: the certificate is trusted because it's in
# the registered metadata, not because of who signed it. Ten years, so it
# doesn't expire under a working registration.
# shellcheck disable=SC2016  # expanded by the inner sh
as_svc sh -c 'umask 077; cd "$1" &&
    openssl req -x509 -newkey rsa:3072 -nodes -days 3650 -subj "/CN=$2" \
        -keyout saml-sp.key.tmp -out saml-sp.crt.tmp 2>/dev/null &&
    mv saml-sp.key.tmp saml-sp.key && mv saml-sp.crt.tmp saml-sp.crt' _ "$DIR" "$SVC_FQDN"
echo "wrote $DIR/saml-sp.key and saml-sp.crt; now: podman compose up -d --force-recreate saml" >&2
