"""Log in through the SAML gate as a browser would, and check the rules in
test/rules.conf. Run by test/run.sh; prints one line per check.

    python3 flow.py http://localhost.localdomain:8092

The host name has a dot because mellon sets its cookie for the site's host
name, and Python's cookie jar (unlike browsers) refuses Domain=localhost.
"""
import html
import re
import sys
import urllib.parse

import requests

GATE = sys.argv[1].rstrip("/")
failures = 0


def check(name, ok, detail=""):
    global failures
    print(("ok   " if ok else "FAIL ") + name + (f"  ({detail})" if detail and not ok else ""))
    failures += not ok


def browser():
    return requests.Session()


def form(page):
    """The first form on an HTML page: (action, {name: value})."""
    action = html.unescape(re.search(r'<form[^>]*action="([^"]*)"', page).group(1))
    fields = {}
    for tag in re.findall(r"<input[^>]*>", page):
        name = re.search(r'name="([^"]*)"', tag)
        value = re.search(r'value="([^"]*)"', tag)
        if name:
            fields[html.unescape(name.group(1))] = html.unescape(value.group(1)) if value else ""
    return action, fields


def login(user, path):
    """A new browser session, logged in as user by asking for path."""
    s = browser()
    r = s.get(GATE + path)  # via /saml/login to the IdP's login page
    check(f"{user}: {path} sends a new visitor to the IdP's login page",
          ":8091/" in r.url and 'name="password"' in r.text, r.url)
    action, fields = form(r.text)
    fields.update(username=user, password=user + "pass")
    r = s.post(urllib.parse.urljoin(r.url, action), data=fields)
    action, fields = form(r.text)  # the auto-submitting form back to the gate
    check(f"{user}: IdP posts the answer to /saml/postResponse",
          action == GATE + "/saml/postResponse", action)
    r = s.post(action, data=fields, allow_redirects=False)
    check(f"{user}: gate accepts it and sends the browser back to {path}",
          r.status_code in (302, 303) and r.headers.get("Location", "").endswith(path),
          f"{r.status_code} {r.headers.get('Location')} {r.text[:300]}")
    return s


anon = browser()

r = anon.get(GATE + "/api/health")
check("bypass: /api/health without login reaches Grafana", r.status_code == 200 and "database" in r.text,
      f"{r.status_code} {r.text[:100]}")

r = anon.get(GATE + "/public/img/grafana_icon.svg")
check("bypass: /public/ without login", r.status_code == 200, str(r.status_code))

r = anon.get(GATE + "/api/admin/settings", allow_redirects=False)
check("deny: /api/admin is 403 without a login", r.status_code == 403, str(r.status_code))

r = anon.get(GATE + "/saml/metadata")
check("/saml/metadata is open, with this site's entityID",
      r.status_code == 200 and f'entityID="{GATE}/saml/metadata"' in r.text, str(r.status_code))

r = anon.get(GATE + "/api/user/orgs", headers={"X-Remote-User": "admin"})
check("bypass: a spoofed X-Remote-User is dropped",
      r.status_code != 200 or "Main Org" not in r.text, f"{r.status_code} {r.text[:100]}")

r = anon.get(GATE + "/", allow_redirects=False)
check("all: the bare root needs a login", r.status_code in (302, 303), str(r.status_code))

r = anon.get(GATE + "/nowhere-ruled", allow_redirects=False)
check("last rule: an unlisted path is 403 without a login", r.status_code == 403, str(r.status_code))
r = anon.get(GATE + "/api/user/other", allow_redirects=False)
check("last rule: an exact rule doesn't cover what is under it", r.status_code == 403, str(r.status_code))

u1 = login("user1", "/api/user")
r = u1.get(GATE + "/api/user", headers={"X-Remote-User": "admin"})
check("all: user1 reaches Grafana as user1@example.com, a spoofed header overwritten",
      r.status_code == 200 and r.json().get("login") == "user1@example.com", f"{r.status_code} {r.text[:200]}")
r = u1.get(GATE + "/api/dashboards/home")
check("list: user1 isn't on /api/dashboards' list: 403", r.status_code == 403, str(r.status_code))
r = u1.get(GATE + "/api/admin/settings")
check("deny: /api/admin is 403 when logged in", r.status_code == 403, str(r.status_code))
r = u1.get(GATE + "/")
check("all: user1 reaches Grafana's home page at the bare root", r.status_code == 200 and "Grafana" in r.text,
      f"{r.status_code} {r.text[:200]}")
r = u1.get(GATE + "/nowhere-ruled")
check("last rule: an unlisted path is 403 when logged in", r.status_code == 403, str(r.status_code))

u2 = login("user2", "/api/dashboards/home")
r = u2.get(GATE + "/api/dashboards/home")
check("list: user2 is on /api/dashboards' list", r.status_code == 200, f"{r.status_code} {r.text[:200]}")

# Grafana Live: the WebSocket upgrade goes through the gate.
r = u1.get(GATE + "/api/live/ws", headers={
    "Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13",
    "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==", "Origin": GATE}, stream=True)
check("WebSocket upgrade to Grafana Live", r.status_code == 101, f"{r.status_code} {r.text[:200] if r.status_code != 101 else ''}")
r.close()

r = u1.get(GATE + "/saml/logout?ReturnTo=" + urllib.parse.quote(GATE + "/api/health"), allow_redirects=False)
check("logout goes to the IdP", r.status_code in (302, 303) and ":8091/" in r.headers.get("Location", ""),
      f"{r.status_code} {r.headers.get('Location')}")
r = u1.get(GATE + "/api/user", allow_redirects=False)
check("after logout, user1 must log in again", r.status_code in (302, 303), str(r.status_code))

print("FAILED" if failures else "all passed", f"({failures} failure(s))" if failures else "")
sys.exit(1 if failures else 0)
