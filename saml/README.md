# The SAML gate

A reverse proxy that logs people in with their UW NetID (SAML, through UW's
IdP) and lets them through to **one** upstream by the rules in `rules.conf`.
It's Apache with [mod_auth_mellon](https://github.com/latchset/mod_auth_mellon)
(`httpd.conf`); authorization is decided here, not in Grafana. It does no
routing between containers: what is behind it decides where a path goes.

```
browser ──TLS──► VM's Apache ──► 127.0.0.1:8080 ──► saml ──► upstream (grafana:3000 today)
                                                     │
                                                     └──► idp.u.washington.edu (browser redirects only)
```

**Today it is not in the traffic path.** It runs on `127.0.0.1:8082`; the
site still goes straight to Grafana on 8080. Putting it in front is the
cut-over below, after the site is registered with UW.

## Rules

`rules.conf`, one rule per line:

```
deny  <regex>                nobody
allow <regex> bypass         anyone, no login
allow <regex> all            anyone who logs in with a UW NetID
allow <regex> <netid> ...    only these NetIDs (they log in first)
```

- The regex is matched against the request's path (no query string, after
  `%`-decoding), so anchor it with `^`. It can't contain spaces or `"`.
- **The first rule that matches decides.**
- **Every path is listed; nothing is allowed by default.** There is no
  catch-all allow: `allow ^/ ...` is refused, and the bare root, Grafana's
  home page, is its own rule (`^/$`). The file must end with `deny ^/`, so
  the denial of everything not listed is written out where readers see it.
  Grafana's paths are listed one by one; when a Grafana upgrade adds one,
  it gets 403 and the gate's log shows which path to add.
- The SAML endpoints under `/saml/` are always open.
- A denied request gets 403. A request that needs a login and has none goes
  to UW's login page and comes back to the same URL. A logged-in NetID
  that isn't on a rule's list gets 403.
- A mistake in the file (unknown action, a NetID that isn't one, a missing
  final `deny ^/`) stops the
  container at start, with the line number in `podman logs
  gadget-monitor-saml`, instead of running with half the rules.

The rules are built into the image, so a change takes
`podman compose up -d --build saml`. That restart logs everyone out (the
sessions live in the container's memory); with UW's own session still
alive, logging back in is a redirect, without typing anything.

How it works: `entrypoint.sh` turns each rule into an Apache
`<LocationMatch>` section and writes them in reverse order, because Apache
lets a later matching section override an earlier one. The default
(`Require all denied`) comes first and the `/saml/` endpoints last.

## What the upstream sees

- `X-Remote-User: <netid>@washington.edu` (eduPersonPrincipalName) when the
  visitor is logged in, on any path, `bypass` paths included. Otherwise
  there is no such header: one sent by the client is always dropped.
- The usual `X-Forwarded-For`, `X-Forwarded-Host`; `Host` is passed as it
  came.

Grafana ignores `X-Remote-User` as configured today: everyone it sees is
still an anonymous Viewer, and the admin still logs in with the password.
To have Grafana know who people are, turn on its
[auth proxy](https://grafana.com/docs/grafana/latest/setup-grafana/configure-access/configure-authentication/auth-proxy/)
(`GF_AUTH_PROXY_ENABLED=true`, `GF_AUTH_PROXY_HEADER_NAME=X-Remote-User`,
`GF_AUTH_PROXY_AUTO_SIGN_UP=true`). Do that only once the gate is the
only way in to Grafana, since the header is then trusted as is; that is
what `test/run.sh` does.

## Endpoints

| Path | What |
|---|---|
| `/saml/metadata` | This site's SAML metadata, for UW's SP Registry |
| `/saml/login?ReturnTo=<url>` | Log in, then go to `<url>` |
| `/saml/logout?ReturnTo=<url>` | Log out here and at UW, then go to `<url>` |
| `/saml/postResponse` | Where UW's IdP sends the browser back with the login |

## Settings

From `compose.yaml` (environment of the `saml` service):

| Variable | Default | What |
|---|---|---|
| `SAML_BASE_URL` | (required) | The site's public URL, `https://${SVC_FQDN}`. The IdP sends the browser back to `<this>/saml/postResponse` |
| `SAML_UPSTREAM` | `http://grafana:3000` | Where allowed requests go |
| `SAML_USER_ATTRIBUTE` | `urn:oid:1.3.6.1.4.1.5923.1.1.1.6` | The SAML attribute that names the user (eduPersonPrincipalName) |
| `SAML_USER_SUFFIX` | `@washington.edu` | Added to each NetID in `rules.conf` to match that attribute |
| `SAML_SECURE_COOKIE` | `On` | The session cookie is HTTPS-only. `Off` only for the test on plain HTTP |
| `SAML_RULES` | `/etc/gadget-saml/rules.conf` | The rules file, for the test to swap in its own |

Secrets (SECRETS.md): `saml-sp.key` and `saml-sp.crt` in the secrets
directory on shire, made once by `sudo tools/saml_sp_key.sh`. Without them
the gate makes a throwaway pair at start and says so in its log; `bypass`
paths work, logins don't.

UW's IdP metadata is a copy in this folder, `uw-idp-metadata.xml`, fetched
from <https://idp.u.washington.edu/metadata/idp-metadata.xml> on
2026-12-03. It holds the IdP's signing certificate, so a copy avoids
depending on that URL at every start. If UW changes its certificate,
logins fail with a signature error in the log: fetch the file again and
rebuild.

## Registering with UW

Logins work only once UW's IdP knows this site (the "SP"). Steps for the
maintainer, who has a NetID and is a contact for the host name:

1. **Make the key**, if `podman logs gadget-monitor-saml` says it's using a
   throwaway one: `sudo tools/saml_sp_key.sh`, then
   `podman compose up -d --force-recreate saml`.
2. **Get the metadata**: it is public at
   <https://gadget.astro.washington.edu/saml/metadata> (front sends `/saml/`
   to the gate), so the registry can fetch it from there. That URL is also
   the entity ID.
3. **Register it** in UW's SP Registry,
   <https://iam-tools.u.washington.edu/spreg/> (log in with your NetID; "add
   a relying party"), pasting that metadata. As far as I know (not
   checked), the registry accepts an entity ID only from a contact for the
   host name's DNS entry; if that isn't you, ask whoever is (PACS).
4. **Attributes**: the gate needs eduPersonPrincipalName
   (`urn:oid:1.3.6.1.4.1.5923.1.1.1.6`). Check in the registry that it is
   released to this SP, and request it there if not. Nothing else is needed.
5. **Try a login**: open
   <https://gadget.astro.washington.edu/saml/login?ReturnTo=/>. You should
   get UW's login page, then land on Grafana; `podman logs
   gadget-monitor-saml` shows the `POST /saml/postResponse` with a 303.
   Grafana doesn't see the login yet: only `/saml/` goes through the gate
   until the cut-over.

These steps are what UW's SAML set-up generally looks like; UW's
documentation now lives in UW Connect and couldn't be read from this VM,
so check the registry's own instructions as you go.

## Cut-over: putting the gate in front

Today front (`front/httpd.conf`) owns `127.0.0.1:8080` and sends the gate
only `/saml/`. The cut-over puts the gate in front of front:

1. **Try it with the site still open.** In `compose.yaml`, move
   `127.0.0.1:8080` from `front` to `saml` (`"127.0.0.1:8080:8080"`, and
   drop front's `ports:` so the gate is the only way in), and set
   `SAML_UPSTREAM: http://front:8080`. In `rules.conf`, keep the site open
   and put one test path behind the login: add these at the top, and change
   `all` to `bypass` on the Grafana rules for now:
   ```
   allow ^/api/user$                 all
   allow ^/(insert|mcp|reports)(/|$) bypass
   ```
   Deploy, open <https://gadget.astro.washington.edu/api/user>: UW's login
   page, then Grafana's answer. `podman logs gadget-monitor-saml` shows your
   NetID on that request.
2. **Close it.** Put the Grafana rules back to `all` (or lists of NetIDs),
   drop the `^/api/user$` line and run `podman compose up -d --build saml`.
   Keep the `bypass` rule for the paths front guards itself: `/insert/` (the
   service VMs log in with their own passwords), and `/mcp` and `/reports/`
   until #65 moves them to NetIDs.

## Testing

`saml/test/run.sh` runs the whole thing on this VM without UW: it builds the
image, starts a test IdP (SimpleSAMLphp, users `user1` and `user2`) and an
empty Grafana with auth proxy on, puts the gate between them on a scratch
podman network with `test/rules.conf`, and logs in as a browser would
(`test/flow.py`). It checks each kind of rule, that a spoofed
`X-Remote-User` is dropped, Grafana Live's WebSocket, and logout. It uses
ports 8091 and 8092 on 127.0.0.1 and removes everything at the end; the
live stack isn't touched.
