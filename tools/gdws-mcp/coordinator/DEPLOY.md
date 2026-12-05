# Deploying the gdws coordinator on the VPS

**Status: prepared, not deployed.** Nothing here runs until the owner OKs it. No agent connects to the VPS. The
owner (or a session he hands the SSH step to) runs these commands on the VPS himself.

The coordinator is one Python file with no dependencies (`coordinator.py`), SQLite storage and a systemd unit. It
listens on **127.0.0.1:8765 only**. The only thing that faces the internet is a TLS reverse proxy on 443. Plain HTTP
never crosses the internet: the server refuses a non-loopback bind without TLS, and the gdws client refuses an
`http://` URL that isn't loopback.

What runs on the VPS today, and stays untouched: `gdmelee.service` (UDP 51600, matchmaking) and, where it's
deployed, `crash_upload_server.py` (TCP 51600). The coordinator uses neither port.

## 0. Before you start

- Pick a host name, for example `gdws.gsd.sh`, and add a DNS `A` record (and `AAAA` if the VPS has IPv6) that points
  at the VPS. The certificate needs it.
- Have Python 3.9 or newer (`python3 --version`). Debian and Ubuntu ship it.
- Check whether a reverse proxy already holds 80/443:
  ```sh
  sudo ss -ltnp '( sport = :80 or sport = :443 )'
  ```
  - If it shows **caddy**, use step 4a and add a site block to its Caddyfile.
  - If it shows **nginx**, use step 4b.
  - If it shows nothing, install Caddy (step 4a). It gets and renews the certificate itself.

## 1. A user and directories

```sh
sudo useradd --system --home /nonexistent --shell /usr/sbin/nologin gdws-coord
sudo mkdir -p /opt/gdws-coordinator /etc/gdws-coordinator
sudo install -d -o gdws-coord -g gdws-coord -m 700 /var/lib/gdws-coordinator
```

## 2. The code and the unit

Copy two files from the workspace repo (`tools/gdws-mcp/coordinator/`) to the VPS, for example with `scp`
into your home directory, then:

```sh
sudo install -o root -g root -m 644 ~/coordinator.py /opt/gdws-coordinator/coordinator.py
sudo install -o root -g root -m 644 ~/gdws-coordinator.service /etc/systemd/system/gdws-coordinator.service
sha256sum /opt/gdws-coordinator/coordinator.py      # compare with the sha256 from the desktop
```

## 3. Discord (optional; the machines never hold a Discord secret)

Pick one of the two. The simpler one is a channel webhook: Channel settings, Integrations, Webhooks, New Webhook,
Copy Webhook URL. Or reuse the bot from the gdws README (token plus channel id).

```sh
sudo install -o root -g root -m 600 /dev/null /etc/gdws-coordinator/discord.env
sudoedit /etc/gdws-coordinator/discord.env
#   DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/<id>/<token>
# or
#   DISCORD_BOT_TOKEN=<token>
#   DISCORD_CHANNEL_ID=<channel id>
```

Without this file, `notify` answers `discord not configured on the coordinator` and the rest works.

## 4. TLS in front of it

### 4a. Caddy (none yet, or Caddy already there)

Install it if needed (Debian/Ubuntu: <https://caddyserver.com/docs/install#debian-ubuntu-raspbian>, the official
apt repository). Then add this block to `/etc/caddy/Caddyfile`:

```caddy
gdws.gsd.sh {
	encode gzip
	request_body {
		max_size 16KB
	}
	reverse_proxy 127.0.0.1:8765 {
		header_up X-Forwarded-For {remote_host}
	}
	header {
		Strict-Transport-Security "max-age=31536000"
		-Server
	}
}
```

Caddy leaves the `Authorization` header out of its logs by default. Don't turn on `log_credentials`.

```sh
sudo caddy validate --config /etc/caddy/Caddyfile && sudo systemctl reload caddy
```

### 4b. nginx (already there)

Get a certificate for the name the same way the other nginx sites do (for example
`sudo certbot --nginx -d gdws.gsd.sh`), then add:

```nginx
server {
    listen 443 ssl http2;
    server_name gdws.gsd.sh;
    # ssl_certificate / ssl_certificate_key: as certbot wrote them
    client_max_body_size 16k;
    location / {
        proxy_pass http://127.0.0.1:8765;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header Host $host;
    }
}
```

```sh
sudo nginx -t && sudo systemctl reload nginx
```

### Firewall

Open only what the proxy needs. Port 80 is for the certificate challenge and the redirect. **Never open 8765.**

```sh
sudo ufw allow 443/tcp
sudo ufw allow 80/tcp
sudo ufw status            # 51600/udp (matchmaking) stays as it was; no 8765 line
```

If the VPS provider has its own firewall or security group, open 443/tcp and 80/tcp there too.

## 5. Start it

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now gdws-coordinator
systemctl status gdws-coordinator --no-pager
curl -s http://127.0.0.1:8765/v1/health          # {"ok": true}
curl -s https://gdws.gsd.sh/v1/health            # the same through TLS
curl -s -o /dev/null -w '%{http_code}\n' https://gdws.gsd.sh/v1/machines    # 401 without a key
```

## 6. The first admin commands: one key per machine

Each command prints the key **once**. The server keeps only its SHA-256.

```sh
C="sudo -u gdws-coord python3 /opt/gdws-coordinator/coordinator.py --db /var/lib/gdws-coordinator/coord.db"
$C machine add desktop --caps windows,iso
$C machine add laptop  --caps linux
$C machine list
```

The capabilities set here are the ones that count for claims. A machine can't give itself `windows` or `iso`.

Put each key on its machine by hand, in a file only that user can read. Never paste a key into chat, a brief,
Discord or a commit.

- **Desktop:** `%APPDATA%\gdws\coordinator.key`. Then add to `%APPDATA%\gdws\config.toml`:
  ```toml
  coordinator_url = "https://gdws.gsd.sh"
  coordinator_key_file = "~/AppData/Roaming/gdws/coordinator.key"
  ```
- **Laptop:** `~/.config/gdws/coordinator.key`, with `chmod 600`. Uncomment the two coordinator lines in
  `~/.config/gdws/config.toml`.

Check from each machine: `python tools/gdws-mcp/cli.py machines` (desktop) or `~/gdws/.venv/bin/python
~/gdws/cli.py machines` (laptop). Both machines should show up with `"alive": true` after their watcher's next pass.

Other admin commands:

```sh
$C machine rotate laptop      # a new key; the old one stops working at once
$C machine revoke laptop      # the key stops working; its claimed jobs go back on the queue
$C lock status                # who holds the merge lock
$C lock break                 # free a stuck merge lock (it also expires by its TTL, at most 2 h)
$C jobs list --state claimed
$C jobs cancel 12
```

## 7. What the coordinator holds, and what it refuses

- It stores machine names, key hashes, the last heartbeat (load, free GB, job counts, capacity), jobs (kind,
  small spec, state, short notes), lane names and branches, the merge lock, and short event lines.
- Every string that comes in is scrubbed before storage: paths (drive letters, UNC, `~/`, `/home/...` and the
  like, where user names live) become `<path>`, player tags and connect codes (`ABCD#123`) become `<code>`, replay
  and disc file names (`.slp`, `.slpz`, `.iso`, `.rvz`, ...) become `<file>`, e-mail addresses and `@everyone`/`@here`
  are removed. Fields are whitelisted; event `data` keeps only a lane name and a failed build's
  error digest (`tail`, up to 6000 characters, scrubbed line by line).
- Limits: bodies up to 16 KB (the proxy enforces it too), 240 requests a minute per machine, 20 failed-auth requests
  per 10 minutes per address (then 429), 30 Discord lines an hour, 1000 open jobs, and the last 50,000 events.
- The request log has the method, the path without the query, and the status. It never logs headers or bodies.

## 8. Backup

The state is one SQLite file. It's small, and losing it costs only the queue. Back it up like this:

```sh
sudo -u gdws-coord python3 -c "import sqlite3,sys; sqlite3.connect(sys.argv[1]).backup(sqlite3.connect(sys.argv[2]))"   /var/lib/gdws-coordinator/coord.db /var/lib/gdws-coordinator/coord-$(date +%F).db
```

## 9. Rollback

Every machine keeps working without the coordinator. Merges are the exception: they **refuse** while a configured
coordinator is unreachable. So remove the two `coordinator_*` lines from each machine's config first.

```sh
# on each machine: comment out coordinator_url / coordinator_key_file in its gdws config.toml
sudo systemctl disable --now gdws-coordinator
sudo rm /etc/systemd/system/gdws-coordinator.service && sudo systemctl daemon-reload
# remove the gdws.gsd.sh block from the Caddyfile (or the nginx server block), then reload the proxy
sudo ufw delete allow 80/tcp; sudo ufw delete allow 443/tcp    # only if nothing else on the VPS uses them
sudo rm -rf /opt/gdws-coordinator /etc/gdws-coordinator          # keep /var/lib/gdws-coordinator if you may return
sudo userdel gdws-coord
```

`gdmelee.service` and the crash upload server are never touched by any of this.

## 10. Updating a running coordinator for agy reviews

The agy review service (`../docs/review.md`) needs the coordinator changes in this folder: claim by `kind`, a
review job's bigger spec and result, `/v1/health` features, and `machine set-caps`. Until they are deployed,
clients refuse to queue reviews through the coordinator, and the desktop worker will not claim (it never claims
without `claim-kind`, so it cannot take other jobs by mistake). The desktop still reviews locally when it has no
coordinator configured. **Existing machines, keys and the queue are untouched; the SQLite schema does not change.**

Do this from a shell on the VPS (nothing here restarts anything else on it):

```sh
# 1. from the desktop, copy the new file (compare the hash on both sides)
sha256sum tools/gdws-mcp/coordinator/coordinator.py                      # on the desktop (Git Bash)
scp tools/gdws-mcp/coordinator/coordinator.py <you>@<vps>:~/coordinator.py

# 2. on the VPS: keep the old copy, install the new one, restart only the coordinator
sudo cp /opt/gdws-coordinator/coordinator.py /opt/gdws-coordinator/coordinator.py.prev
sudo install -o root -g root -m 644 ~/coordinator.py /opt/gdws-coordinator/coordinator.py
sha256sum /opt/gdws-coordinator/coordinator.py                           # must equal the desktop's
sudo systemctl restart gdws-coordinator
systemctl status gdws-coordinator --no-pager
curl -s https://gdws.gsd.sh/v1/health     # must show "features": ["claim-kind", "review-result"]

# 3. give the desktop the review capability (this REPLACES its list; list all of them)
C="sudo -u gdws-coord python3 /opt/gdws-coordinator/coordinator.py --db /var/lib/gdws-coordinator/coord.db"
$C machine list                                   # check the desktop's current caps first
$C machine set-caps desktop --caps windows,iso,review
$C machine list
```

Then on the **desktop only** add the same capability to `%APPDATA%\gdws\config.toml` (the laptop never gets it):

```toml
capabilities = ["windows", "iso", "review"]
```

and make sure the watcher runs every 5 minutes there (the scheduled task in the README), because it is what claims
queued reviews. A request made on the desktop itself starts at once.

Check it end to end from the laptop: `review` with target `-`, kind `write-plan`, focus `Reply with one line: ok`,
then `review_status` until it says done (up to 5 minutes for the claim, plus the run), and `review_result`.

Rollback: `sudo install -o root -g root -m 644 /opt/gdws-coordinator/coordinator.py.prev /opt/gdws-coordinator/coordinator.py
&& sudo systemctl restart gdws-coordinator`. Reviews queued meanwhile stay queued; `$C jobs cancel <id>` drops them.
Clients with the new code keep working against the old coordinator for everything except reviews.
