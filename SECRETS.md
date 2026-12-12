# Secrets

No secret is ever committed to this repo or baked into a container image.
Secrets live on the `/service/shire` NFS share and are bind-mounted read-only
into the containers that need them.

| Secret | Path | Used by | Created by |
|---|---|---|---|
| SSH private key | `/service/shire/astro-gadget-ssh-key.key` | collector | infrastructure |
| Grafana admin password | `/service/shire/gadget-monitor/secrets/grafana-admin-password` | grafana | `init.sh`, if missing |
| Log senders (one bcrypt entry per service VM) | `/service/shire/gadget-monitor/secrets/logs-ingest.htpasswd` | router | `init.sh` (empty); `tools/logs_ingest_user.sh` |
| Report password, user `reports` (plaintext) | `/service/shire/gadget-monitor/secrets/logs-reports-password` | router | `init.sh`, if missing |
| Logs MCP token (plaintext hex) | `/service/shire/gadget-monitor/secrets/logs-mcp-token` | router | `init.sh`, if missing |
| Metrics MCP token (plaintext hex) | `/service/shire/gadget-monitor/secrets/metrics-mcp-token` | router | `init.sh`, if missing |
| SAML gate key and certificate | `/service/shire/gadget-monitor/secrets/saml-sp.{key,crt}` | saml | `init.sh`, if missing |
| Disk walker key (hex) | `/service/shire/gadget-monitor/secrets/disk-walker-key` | disk-tracker; the walker server on shire (root, locally) | `init.sh`, if missing |

## Ownership and root_squash

`/service/shire` is exported with `root_squash`. **Root on the VM can't read
it**, because root is mapped to `nobody`. The files are owned by the service
account from `service.conf` (astro-gadget, uid 1734450) with mode 0600, and
every container runs as that uid.

To read or change a secret, become the service account:

```bash
sudo -u astro-gadget cat /service/shire/gadget-monitor/secrets/grafana-admin-password
sudo -u astro-gadget install -m 0600 /path/to/new-password \
    /service/shire/gadget-monitor/secrets/grafana-admin-password
```

## The SSH key

- The key is dedicated to this service. It gives only an unprivileged login
  as astro-gadget on `arnor` and `gondor`, and as the local account
  astro-gadgetmon (uid 1000) on `shire`, and nothing else. shire is the NFS
  server behind `/service/shire`, but uid 1000 there can't read the secrets
  or backups: they belong to astro-gadget (uid 1734450), mode 0600.
- The collector reads it once at startup and keeps a copy on its own tmpfs
  (`/dev/shm` inside the container), so reconnects never wait on NFS. The
  copy disappears when the container stops.
- The targets' SSH host keys are pinned in `config/known_hosts`. The
  collector uses `StrictHostKeyChecking=yes`.

To rotate the key, put the new private key in place (as astro-gadget, mode
0600), add the new public key on the targets, then
`podman compose up -d --force-recreate collector`.

## The Grafana admin password

`init.sh` generates a random password the first time. The Grafana container
re-applies it from the file on **every start**, so the file is always
authoritative. That holds even after restoring a `grafana.db` from backup
that has a different password.

To change it, write the new password to the file and run
`podman compose restart grafana`.

Everyone who comes through the SAML gate is Grafana's anonymous Viewer
(read-only). The admin account, logged in at `/login`, is for
editing datasources, users and settings.

## The SAML gate's key

`saml-sp.key` and `saml-sp.crt` are the SAML gate's own key pair
(`saml/README.md`): it signs its login requests with the key, and UW's IdP
encrypts the logins it sends back to the certificate. The certificate is
self-signed, which is normal for SAML: it's trusted because it's in the
metadata registered with UW, so **a new key means updating that
registration**. `init.sh` makes the pair if it is missing and never
replaces it.

The gate copies both into its own `/dev/shm` at start. Without them it runs
with a throwaway pair and says so in its log: paths the rules leave open
work, logins don't.

## The log credentials

There are two kinds (README.md, "Logs"):

- **Service links: hashes only.** Each service VM sends its logs with a
  password of its own. Only the bcrypt hash is kept here;
  `tools/logs_ingest_user.sh add` prints the password once, for the
  service's owner, who keeps it in their service's own secrets on shire.
- **For people: plaintext.** The password of the GoAccess reports (user
  `reports`) and the tokens of the logs and metrics MCP servers (`MCP.md`)
  are stored as they are, so that anyone who can become the service account
  can read them and hand them to whoever needs access:

  ```bash
  sudo -u astro-gadget cat /service/shire/gadget-monitor/secrets/logs-reports-password
  sudo -u astro-gadget cat /service/shire/gadget-monitor/secrets/logs-mcp-token
  sudo -u astro-gadget cat /service/shire/gadget-monitor/secrets/metrics-mcp-token
  ```

  To change one, write a new value (`MCP.md` has a one-liner) and restart
  the router. The tokens must be hex (32 to 128 digits), because they are
  written into httpd's configuration.

The router reads all four once, at start, into its tmpfs (memory): the
ingest file as is, the reports password as a bcrypt hash, the tokens into
its config. So a shire hang can't stall ingestion or Grafana, and a change
takes effect at `podman restart gadget-monitor-router` (the ingest tool does
that). A secret it can't read refuses everyone on its paths.
