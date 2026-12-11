# The SAML gate

The way in to the site. A reverse proxy that logs people in with their UW
NetID (SAML, through UW's IdP) and lets them through to **one** upstream,
router, by the rules in `rules.conf`. It's Apache with
[mod_auth_mellon](https://github.com/latchset/mod_auth_mellon)
(`httpd.conf`). It does no routing between containers: the router decides where
a path goes.

```
browser ──TLS──► VM's Apache ──► 127.0.0.1:8080 ──► saml ──► router ──► grafana, /reports/, /mcp, /insert/
                                                     │
                                                     └──► idp.u.washington.edu (browser redirects only)
```

Access is decided in two places:

- **Here, by path** (`rules.conf`): who may reach `/reports/`, which paths
  need no login (log ingestion, the MCP servers, `/api/health`), and that
  Grafana's paths, listed one by one, need a UW NetID. Anything not listed
  is refused.
- **In Grafana, by user**: Grafana trusts the `X-Remote-User` the gate
  sends (auth proxy) and creates each NetID as a Viewer on the first visit.
  Who is in the Logs organization, who sees the Users (admin) dashboard and
  who is a Grafana admin is set by `grafana/entrypoint.sh` on every start.
  Paths can't express these: Grafana's API is the same for every
  organization and dashboard.

Both take their lists of NetIDs from `compose.yaml` (`x-access`), so each
list is written once:

| List | Gives |
|---|---|
| `logs` | `/reports/` (rule `@logs`), and Editor in Grafana's Logs organization (Explore on the raw web logs) |
| `users-dashboard` | View on Grafana's Admin folder, which holds the Users (admin) dashboard |
| `grafana-admins` | Grafana server admin, and Admin of both organizations |

To change one, edit `compose.yaml` and run
`podman compose up -d saml grafana`. Grafana adds and removes people to
match the lists at start (its log says what it did); someone who has
logged in keeps their Grafana account, as a plain Viewer, when taken off a
list.

## Rules

`rules.conf`, one rule per line:

```
deny  <regex>                nobody
allow <regex> bypass         anyone, no login
allow <regex> all            anyone who logs in with a UW NetID
allow <regex> <netid> ...    only these NetIDs (they log in first)
allow <regex> @<group> ...   the NetIDs in SAML_GROUP_<GROUP> (x-access)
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
- A mistake in the file (unknown action, a NetID that isn't one, a group
  whose variable is unset or empty, a missing final `deny ^/`) stops the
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

Router passes the header on, and Grafana's
[auth proxy](https://grafana.com/docs/grafana/latest/setup-grafana/configure-access/configure-authentication/auth-proxy/)
trusts it (`GF_AUTH_PROXY_*` in `compose.yaml`). That is safe because
nothing from outside reaches Grafana except through the gate, or through
router's port for this VM's tools (`127.0.0.1:8083`), which drops the
header. A request without it, such as `/api/health` or one on 8083, is
Grafana's anonymous Viewer.

The `admin` password login can't be used from a browser through the gate:
Grafana takes the header's user over a login. Administer Grafana as a NetID
on the `grafana-admins` list; `admin` and its password stay for the API and
for 8083.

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
| `SAML_UPSTREAM` | `http://grafana:3000` | Where allowed requests go; `http://router:8080` in `compose.yaml` |
| `SAML_GROUP_<NAME>` | (none) | The NetIDs `@<name>` stands for in the rules, space-separated. `compose.yaml` sets `SAML_GROUP_LOGS` from `x-access` |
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
   <https://gadget.astro.washington.edu/saml/metadata> (router sends `/saml/`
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
5. **Try a login**: open <https://gadget.astro.washington.edu/>. You should
   get UW's login page, then land on Grafana signed in as your NetID;
   `podman logs gadget-monitor-saml` shows the `POST /saml/postResponse`
   with a 303.

These steps are what UW's SAML set-up generally looks like; UW's
documentation now lives in UW Connect and couldn't be read from this VM,
so check the registry's own instructions as you go.

## Until UW knows the site

With the gate in front, nobody can open Grafana or the reports until the
registration above is done: UW's IdP refuses logins for a site it doesn't
know. The `bypass` paths (log ingestion, the MCP servers, `/api/health`,
`/saml/metadata`) work regardless, and on this VM router's
`http://127.0.0.1:8083` has everything without a login. So register first,
then deploy this; or deploy, register (the metadata URL works), and live
with the site being closed in between.

## Testing

`saml/test/run.sh` runs the whole thing on this VM without UW: it builds the
image, starts a test IdP (SimpleSAMLphp, users `user1` and `user2`) and an
empty Grafana with auth proxy on, puts the gate between them on a scratch
podman network with `test/rules.conf`, and logs in as a browser would
(`test/flow.py`). It checks each kind of rule (a `@group` among them), that a spoofed
`X-Remote-User` is dropped, Grafana Live's WebSocket, and logout. It uses
ports 8091 and 8092 on 127.0.0.1 and removes everything at the end; the
live stack isn't touched.
