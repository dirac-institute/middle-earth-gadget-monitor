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

**All access control is here**, in `rules.conf`: who may reach which path,
and, for Grafana, which organization. The NetIDs are written out on every
rule that needs them, so the file alone says who can see what. Grafana keeps
no lists; it only needs to be arranged so that a request tells the gate
what it is for:

| What | How a request shows it | Who (`rules.conf`) |
|---|---|---|
| GoAccess reports | path `/reports/` | ncaplar ajc26 jkubica mmd11 mtauraso seanmcgu smcampos |
| Grafana's Logs organization (raw web logs) | Grafana's organization 2 (`org=2`, below) | the same seven |
| The Users (admin) dashboard | its paths, by its uid: `/d/gadget-users/...` and its definition in Grafana's two APIs | mtauraso ajc26 jkubica mjuric jrad |
| The rest of Grafana | Grafana's paths, listed one by one | any UW NetID |
| Log ingestion, the MCP servers, `/api/health` | their paths | no login (they have their own credentials, or need none) |

To change who may see something, edit `rules.conf` and run
`podman compose up -d --build saml`.

What the gate can't hide: the numbers the Users (admin) dashboard draws come
through Grafana's query API (`/api/ds/query`), whose request names the data
in its body, not its path, so any NetID can ask for them; the same goes for
the dashboard's definition in Grafana's dashboard list. The page itself is
kept to its list. The raw web logs are different: they are only in the Logs
organization, which Grafana keeps to the people the gate names (below).

## Grafana's organizations

Grafana has two organizations: the main one (1), with every dashboard, and
Logs (2), with the VictoriaLogs datasource (README.md, "Logs"). The gate
tells them apart by what Grafana itself goes by: `orgId=N` or
`targetOrgId=N` in the query string (after `%`-decoding, as Grafana does), an
`X-Grafana-Org-Id: N` header, or a path in the organization's namespace in
Grafana's newer API (`/apis/<group>/<version>/namespaces/org-N/...`). Grafana
puts `orgId` in its URLs and the header on its own API calls, so a page
opened at <https://gadget.astro.washington.edu/?orgId=2> stays in the Logs
organization.

A rule with `org=N` matches only such a request, and **only those rules tell
Grafana who the user is** (`X-Remote-User`). Everything else reaches Grafana
without a user, as its anonymous Viewer of the main organization. On the
other side, Grafana makes each user the gate names an Editor of the Logs
organization, and of nothing else (`GF_USERS_AUTO_ASSIGN_ORG_ID` in
`compose.yaml`). So:

- someone not on the `org=2` rules' list gets 403 for any request for
  organization 2, however it says so;
- and the anonymous Viewer, which everything else is, can't enter the Logs
  organization in Grafana at all.

The Grafana `admin` account still logs in with its password through the
gate (`/login`), as on any Grafana; the anonymous Viewer can't administer
anything.

## Rules

`rules.conf`, one rule per line:

```
deny  <regex> [org=N]                nobody
allow <regex> [org=N] bypass         anyone, no login (not with org=)
allow <regex> [org=N] all            anyone who logs in with a UW NetID
allow <regex> [org=N] <netid> ...    only these NetIDs (they log in first)
```

- The regex is matched against the request's path (no query string, after
  `%`-decoding), so anchor it with `^`. It can't contain spaces, `"` or `#`.
- `org=N` (N is 2 or more) narrows the rule to requests for Grafana's
  organization N (above).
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
- A mistake in the file (unknown action, a NetID that isn't one, a bad
  `org=`, a missing final `deny ^/`) stops the
  container at start, with the line number in `podman logs
  gadget-monitor-saml`, instead of running with half the rules.

The rules are built into the image, so a change takes
`podman compose up -d --build saml`. That restart logs everyone out (the
sessions live in the container's memory); with UW's own session still
alive, logging back in is a redirect, without typing anything.

How it works: `entrypoint.sh` turns the rules into one chain of Apache
`<If>`/`<ElseIf>` sections, in the file's order, so the first whose
condition holds applies and the rest are skipped. The `/saml/` endpoints
come first; a request that no rule's regex matches keeps the default
(`Require all denied`).

## What the upstream sees

- `X-Remote-User: <netid>@washington.edu` (eduPersonPrincipalName) when
  the rule that let the request through has `org=`. Otherwise there is no
  such header: one sent by the client is always dropped.
- The usual `X-Forwarded-For`, `X-Forwarded-Host`; `Host` is passed as it
  came.

The router passes the header on, and Grafana's
[auth proxy](https://grafana.com/docs/grafana/latest/setup-grafana/configure-access/configure-authentication/auth-proxy/)
trusts it (`GF_AUTH_PROXY_*` in `compose.yaml`). That is safe because
nothing from outside reaches Grafana except through the gate, or through
the router's port for this VM's tools (`127.0.0.1:8083`), which drops the
header.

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
   <https://gadget.astro.washington.edu/saml/metadata>, so the registry can fetch it from there. That URL is also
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
   get UW's login page, then land on Grafana (as its anonymous Viewer; at
   `/?orgId=2`, the Logs organization, as your NetID);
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
empty Grafana with auth proxy on and a second organization, puts the gate between them on a scratch
podman network with `test/rules.conf`, and logs in as a browser would
(`test/flow.py`). It checks each kind of rule, the ways a request names organization 2
(`org=2` rules), that only those pass the user on, that a spoofed
`X-Remote-User` is dropped, Grafana Live's WebSocket, and logout. It uses
ports 8091 and 8092 on 127.0.0.1 and removes everything at the end; the
live stack isn't touched.
