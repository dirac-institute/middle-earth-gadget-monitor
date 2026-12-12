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

**Who may reach which path is decided here**, in `rules.conf`. Each kind
of request has its own rules, and each is either open to anyone
(`bypass`) or needs a UW NetID login (`all`); a rule can also name the
NetIDs it lets in. Something behind the gate may check a credential of
its own as well:

| What | How a request shows it | Rule | Checked behind the gate |
|---|---|---|---|
| Log ingestion | path `/insert/`, `/select/` | `bypass` | the sender's password (router) |
| The MCP servers | path `/mcp`, `/mcp-metrics` | `bypass` | the token (router) |
| Grafana's health check | path `/api/health` | `bypass` | nothing |
| GoAccess reports | path `/reports/` | `all` | the reports password (router) |
| Grafana's Logs organization (raw web logs) | Grafana's organization 2 (`org=2`, below) | `all` | Grafana's `admin` login |
| The Users (admin) dashboard | its paths, by its uid: `/d/gadget-users/...` and its definition in Grafana's two APIs | `all` | Grafana's `admin` login (Admin folder) |
| The rest of Grafana | Grafana's paths, listed one by one | `all` | nothing: Grafana's anonymous Viewer |

To change a rule, edit `rules.conf` and run
`podman compose up -d --build saml`.

## Grafana's organizations

Grafana has two organizations: the main one (1), with every dashboard, and
Logs (2), with the VictoriaLogs datasource (README.md, "Logs"). The gate
tells them apart by what Grafana itself goes by: `orgId=N` or
`targetOrgId=N` in the query string (after `%`-decoding, as Grafana does), an
`X-Grafana-Org-Id: N` header, or a path in the organization's namespace in
Grafana's newer API (`/apis/<group>/<version>/namespaces/org-N/...`). Grafana
puts `orgId` in its URLs and the header on its own API calls, so a page
opened at <https://gadget.astro.washington.edu/?orgId=2> stays in the Logs
organization. A rule with `org=N` matches only such a request.

The Grafana `admin` account logs in with its password through the gate
(`/login`), as on any Grafana.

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
- `bypass` can't be combined with NetIDs; `all` lets in any NetID.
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

The request as it came, with the usual `X-Forwarded-For` and
`X-Forwarded-Host`; `Host` is passed as it came. The upstream isn't told
who logged in: every decision about who may see a path is made here.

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
directory on shire, made by `init.sh` if they are missing. Without them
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

1. **Deploy**: `sudo ./init.sh` makes the key (once; it never replaces
   it), then `podman compose up -d --build`. `podman logs
   gadget-monitor-saml` names the key (`SAML key: subject=CN=...`), not a
   throwaway one.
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
   get UW's login page, then land on Grafana (as its anonymous Viewer);
   `podman logs gadget-monitor-saml` shows the `POST /saml/postResponse`
   with a 303.

These steps are what UW's SAML set-up generally looks like; UW's
documentation now lives in UW Connect and couldn't be read from this VM,
so check the registry's own instructions as you go.

## Until UW knows the site

With the gate in front, nobody can open Grafana or the reports from
outside until the registration above is done: UW's IdP refuses logins for
a site it doesn't know. The `bypass` paths (log ingestion, the MCP
servers, `/api/health`, `/saml/metadata`) work regardless, and on this VM
the router's `http://127.0.0.1:8083` has everything without a login. So
the first deploy and the registration go together: deploy (the metadata
URL then works), register, try a login. To keep Grafana open while UW
processes the registration, change its `all` rules to `bypass` for the
time being.

## Testing

`saml/test/run.sh` runs the whole thing on this VM without UW: it builds the
image, starts a test IdP (SimpleSAMLphp, users `user1` and `user2`) and an
empty Grafana, puts the gate between them on a scratch podman network with
`test/rules.conf`, and logs in as a browser would (`test/flow.py`). It
checks each kind of rule, the ways a request names organization 2 (`org=2`
rules), Grafana Live's WebSocket, and logout. It uses ports 8091 and 8092
on 127.0.0.1 and removes everything at the end; the live stack isn't
touched.
