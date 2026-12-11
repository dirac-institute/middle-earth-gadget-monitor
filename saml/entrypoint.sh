#!/bin/sh
# Prepare /dev/shm/saml (memory) for httpd.conf, then start Apache:
#
#   env.conf          the settings below, as Defines
#   sp.key, sp.crt    this site's SAML key and certificate, read off shire
#                     once (it's hard-mounted; a shire outage mustn't hang
#                     logins). Without them, a throwaway pair: the IdP won't
#                     know it, so logins fail but bypass paths still work.
#   sp-metadata.xml   what the IdP needs to know about this site, served at
#                     /saml/metadata (README: "Registering with UW")
#   rules.conf        the rules file turned into <If>/<ElseIf> sections
#
# A rules file with a mistake stops the container, rather than run with
# rules nobody wrote.
set -eu

BASE_URL=${SAML_BASE_URL:?SAML_BASE_URL is not set}
BASE_URL=${BASE_URL%/}
UPSTREAM=${SAML_UPSTREAM:-http://grafana:3000}
# eduPersonPrincipalName, which UW's IdP sends as netid@washington.edu.
USER_ATTRIBUTE=${SAML_USER_ATTRIBUTE:-urn:oid:1.3.6.1.4.1.5923.1.1.1.6}
USER_SUFFIX=${SAML_USER_SUFFIX-@washington.edu}
SECURE_COOKIE=${SAML_SECURE_COOKIE:-On}
RULES=${SAML_RULES:-/etc/gadget-saml/rules.conf}

SRC=/run/secrets/saml
DST=/dev/shm/saml
umask 077
mkdir -p "$DST"

cat > "$DST/env.conf" <<EOF
Define SAML_BASE_URL $BASE_URL
Define SAML_UPSTREAM $UPSTREAM
Define SAML_USER_ATTRIBUTE $USER_ATTRIBUTE
Define SAML_SECURE_COOKIE $SECURE_COOKIE
EOF

if timeout 20 cat "$SRC/saml-sp.key" > "$DST/sp.key" 2>/dev/null &&
   timeout 20 cat "$SRC/saml-sp.crt" > "$DST/sp.crt" 2>/dev/null; then
    echo "gadget: SAML key: $(openssl x509 -in "$DST/sp.crt" -noout -subject -enddate | tr '\n' ' ')"
else
    echo "gadget: WARNING $SRC/saml-sp.{key,crt} unreadable; using a throwaway key the IdP doesn't know, so logins will fail" >&2
    openssl req -x509 -newkey rsa:3072 -nodes -days 30 -subj "/CN=throwaway" \
        -keyout "$DST/sp.key" -out "$DST/sp.crt" 2>/dev/null
fi

# The SP metadata, as mellon_create_metadata writes it. The entityID is the
# metadata's own URL, by convention.
cert=$(grep -v -- '-----' "$DST/sp.crt" | tr -d '\n')
cat > "$DST/sp-metadata.xml" <<EOF
<?xml version="1.0"?>
<EntityDescriptor xmlns="urn:oasis:names:tc:SAML:2.0:metadata" xmlns:ds="http://www.w3.org/2000/09/xmldsig#" entityID="$BASE_URL/saml/metadata">
  <SPSSODescriptor AuthnRequestsSigned="true" WantAssertionsSigned="true" protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">
    <KeyDescriptor use="signing"><ds:KeyInfo><ds:X509Data><ds:X509Certificate>$cert</ds:X509Certificate></ds:X509Data></ds:KeyInfo></KeyDescriptor>
    <KeyDescriptor use="encryption"><ds:KeyInfo><ds:X509Data><ds:X509Certificate>$cert</ds:X509Certificate></ds:X509Data></ds:KeyInfo></KeyDescriptor>
    <SingleLogoutService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect" Location="$BASE_URL/saml/logout"/>
    <AssertionConsumerService index="0" isDefault="true" Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST" Location="$BASE_URL/saml/postResponse"/>
  </SPSSODescriptor>
</EntityDescriptor>
EOF
unset cert

# The rules become one chain of <If> ... <ElseIf> ... <Else> sections, in
# the file's order, so the first rule that matches decides. /saml/ (mellon's
# own endpoints) comes first, whatever the file says. A NetID becomes the
# user attribute's value by adding USER_SUFFIX. The file must end with
# "deny ^/" and has no "allow ^/": every path is listed, and the denial of
# the rest is written where readers see it.
#
# org=N (saml/README.md, "Grafana's organizations"): the rule matches only a
# request for Grafana organization N, i.e. with orgId=N or targetOrgId=N in
# the query string (decoded, as Grafana decodes it), an X-Grafana-Org-Id: N
# header, or a path in that organization's namespace in Grafana's newer API
# (/apis/<group>/<version>/namespaces/org-N/...). Only those rules tell the
# upstream who the user is (X-Remote-User).
awk -v suffix="$USER_SUFFIX" '
function fail(msg) {
    printf "gadget: %s line %d: %s\n", FILENAME, FNR, msg > "/dev/stderr"
    bad = 1
    exit 1
}
BEGIN {
    printf "<If \"%%{REQUEST_URI} =~ m#^/saml/#\">\n    MellonEnable info\n    Require all granted\n</If>\n"
}
{ sub(/#.*/, "") }
NF == 0 { next }
{
    action = $1; re = $2; org = ""; first = 3
    if (re == "") fail("no regex")
    if (index(re, "\"") || re ~ /\\$/) fail("a regex can'\''t contain \" or # or end in \\")
    if ($3 ~ /^org=/) {
        org = substr($3, 5); first = 4
        if (org !~ /^[0-9]+$/ || org + 0 < 2) fail("org= takes the number of an organization other than the main one (1)")
    }
    cond = "%{REQUEST_URI} =~ m#" re "#"
    if (org != "")
        cond = cond " && (unescape(%{QUERY_STRING}) =~ m#(^|&)(orgId|targetOrgId)=" org "(&|$)# || req('\''X-Grafana-Org-Id'\'') == '\''" org "'\'' || %{REQUEST_URI} =~ m#^/apis/[^/]+/[^/]+/namespaces/org-" org "/#)"
    body = ""
    if (action == "deny") {
        if (NF != first - 1) fail("deny takes only a regex (and org=)")
        body = "    MellonEnable off\n    Require all denied\n"
    } else if (action == "allow") {
        if (NF < first) fail("allow needs bypass, all, or NetIDs after the regex")
        if (re == "^/") fail("allow ^/ lets everything through; list the paths (the root alone is ^/$)")
        if (NF == first && $first == "bypass") {
            if (org != "") fail("org= needs a login: the upstream is told who the user is")
            body = "    MellonEnable info\n    Require all granted\n"
        } else if (NF == first && $first == "all") {
            body = "    MellonEnable auth\n    Require valid-user\n"
        } else {
            users = ""
            for (i = first; i <= NF; i++) {
                if ($i !~ /^[a-z0-9][a-z0-9._-]*$/ || $i == "all" || $i == "bypass")
                    fail("not a NetID: " $i)
                users = users " " $i suffix
            }
            body = "    MellonEnable auth\n    Require user" users "\n"
        }
        if (org != "")
            body = body "    RequestHeader set X-Remote-User \"expr=%{REMOTE_USER}\"\n"
    } else {
        fail("unknown action " action " (allow or deny)")
    }
    printf "# %s line %d\n<ElseIf \"%s\">\n%s</ElseIf>\n", FILENAME, FNR, cond, body
    n++
    last = action " " re " " NF
}
END {
    if (bad) exit 1
    if (last != "deny ^/ 2") {
        printf "gadget: %s: the last rule must be \"deny ^/\", so a path no rule lists is refused\n", FILENAME > "/dev/stderr"
        exit 1
    }
}' "$RULES" > "$DST/rules.conf.tmp"
mv -f "$DST/rules.conf.tmp" "$DST/rules.conf"
echo "gadget: $(grep -c '^<ElseIf' "$DST/rules.conf") rule(s) from $RULES; upstream $UPSTREAM; site $BASE_URL"

exec "$@"
