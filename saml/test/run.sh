#!/bin/bash
# End-to-end test of the SAML gate, without UW: builds saml/, then runs it on a
# scratch podman network between a test IdP (SimpleSAMLphp, users user1 and
# user2) and a scratch Grafana that trusts X-Remote-User (auth.proxy). flow.py
# then logs in as a browser would and checks each rule in test/rules.conf.
# Nothing here touches the live stack; ports 8091 (IdP) and 8092 (gate) on
# 127.0.0.1 must be free. Everything is removed at the end.
#
#   saml/test/run.sh
#   KEEP=1 saml/test/run.sh    # leave the containers up afterwards, to poke at
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
net=gadget-saml-test
idp=gadget-saml-test-idp
up=gadget-saml-test-grafana
gate=gadget-saml-test-gate
vol=gadget-saml-test-grafana-data
work=

cleanup() {
    podman rm -f "$gate" "$up" "$idp" >/dev/null 2>&1 || true
    podman network rm "$net" >/dev/null 2>&1 || true
    podman volume rm "$vol" >/dev/null 2>&1 || true
    [ -z "$work" ] || rm -rf "$work"
}
[ -n "${KEEP:-}" ] || trap cleanup EXIT
cleanup
work=$(mktemp -d)

podman build -q -t localhost/gadget-monitor/saml:test "$here/.." >/dev/null
podman network create "$net" >/dev/null

podman run -d --name "$idp" --network "$net" -p 127.0.0.1:8091:8080 \
    -e SIMPLESAMLPHP_SP_ENTITY_ID=http://localhost.localdomain:8092/saml/metadata \
    -e SIMPLESAMLPHP_SP_ASSERTION_CONSUMER_SERVICE=http://localhost.localdomain:8092/saml/postResponse \
    -e SIMPLESAMLPHP_SP_SINGLE_LOGOUT_SERVICE=http://localhost.localdomain:8092/saml/logout \
    docker.io/kristophjunge/test-saml-idp:1.15 >/dev/null

# The same Grafana as the live stack's, empty, with auth.proxy on, so the
# user it reports is the one the gate passed on; as in compose.yaml, those
# users go to organization 2 and anyone else is anonymous. Grafana won't
# start that way before organization 2 exists, so it first runs without, to
# make it (admin:admin is a new Grafana's own login), then again on the same
# data with it.
grafana() {   # grafana [podman run options]: start the scratch Grafana
    podman run -d --name "$up" --network "$net" -v "$vol:/var/lib/grafana" "$@" \
        -e GF_AUTH_PROXY_ENABLED=true \
        -e GF_AUTH_PROXY_HEADER_NAME=X-Remote-User \
        -e GF_AUTH_PROXY_HEADER_PROPERTY=username \
        -e GF_AUTH_PROXY_AUTO_SIGN_UP=true \
        -e GF_AUTH_ANONYMOUS_ENABLED=true \
        -e GF_ANALYTICS_REPORTING_ENABLED=false \
        -e GF_ANALYTICS_CHECK_FOR_UPDATES=false \
        docker.io/grafana/grafana:13.2.7 >/dev/null
}
grafana
made=
for _ in $(seq 60); do
    # -f: fail on an HTTP error, so the loop waits until Grafana answers.
    if podman exec "$up" curl -sf -u admin:admin -H 'Content-Type: application/json' \
           -d '{"name":"Second"}' http://127.0.0.1:3000/api/orgs >/dev/null 2>&1; then
        made=1
        break
    fi
    sleep 1
done
[ -n "$made" ] || { echo "couldn't make organization 2 in the scratch Grafana" >&2; exit 1; }
podman rm -f -t 0 "$up" >/dev/null
grafana -e GF_USERS_AUTO_ASSIGN_ORG_ID=2 -e GF_USERS_AUTO_ASSIGN_ORG_ROLE=Editor

for _ in $(seq 60); do
    curl -sf http://127.0.0.1:8091/simplesaml/saml2/idp/metadata.php > "$work/idp.xml" && break
    sleep 1
done
[ -s "$work/idp.xml" ] || { echo "test IdP didn't come up" >&2; exit 1; }

# As a non-root user, as in compose.yaml.
podman run -d --name "$gate" --network "$net" -p 127.0.0.1:8092:8080 --user 1000:1000 \
    -e SAML_BASE_URL=http://localhost.localdomain:8092 \
    -e SAML_UPSTREAM="http://$up:3000" \
    -e SAML_USER_ATTRIBUTE=email \
    -e SAML_USER_SUFFIX=@example.com \
    -e SAML_SECURE_COOKIE=Off \
    -e SAML_RULES=/test/rules.conf \
    -e SAML_GROUP_TESTERS="nobody user2" \
    -v "$here/rules.conf:/test/rules.conf:ro,z" \
    -v "$work/idp.xml:/etc/gadget-saml/idp-metadata.xml:ro,z" \
    localhost/gadget-monitor/saml:test >/dev/null

for _ in $(seq 60); do
    curl -sf http://127.0.0.1:8092/api/health >/dev/null && break
    sleep 1
done
curl -sf http://127.0.0.1:8092/api/health >/dev/null ||
    { echo "gate or Grafana didn't come up"; podman logs "$gate" 2>&1 | tail -30; exit 1; } >&2

status=0
python3 "$here/flow.py" http://localhost.localdomain:8092 || status=$?
if [ "$status" -ne 0 ]; then
    echo "--- gate log"; podman logs "$gate" 2>&1 | tail -30
fi
exit "$status"
