# Installation

## Requirements

- Debian 12 or Ubuntu 22.04 or newer (a Proxmox LXC or VM is fine), or any host with Docker Compose.
- Python 3.11+ (the install script checks).
- Outbound HTTPS to `app.towbook.com` and to your Pumble webhook host.
- 512 MB RAM is enough for the HTTP adapter. The browser adapter runs Chromium; give it 1.5 GB or more.

### Proxmox notes

An unprivileged Debian 12 LXC works for the systemd install. For Docker inside LXC, enable `nesting=1` and `keyctl=1` on the container, or run Docker in a VM instead. Set the container's timezone if you want logs in local time; the dashboard and posts always use the configured timezone (default America/Chicago).

## Option A: systemd (recommended on LXC)

```bash
apt-get install -y git
git clone https://github.com/iambrayden/towbook-pumble.git /root/ridgeline-dispatch
cd /root/ridgeline-dispatch
./deploy/install.sh             # add --browser to also install Chromium for the browser adapter
```

The script:

1. Installs Python and creates a `ridgeline` system user.
2. Creates a virtual environment in `/opt/ridgeline-dispatch/venv` and installs the app.
3. Writes `/etc/ridgeline-dispatch/ridgeline.env` from the example (only if it does not exist).
4. Applies database migrations and asks for the first admin username and password.
5. Installs and starts `ridgeline-dispatch.service`.

Data lives in `/var/lib/ridgeline-dispatch` (database and `secret.key`, both mode 600).

Upgrade:

```bash
cd /root/ridgeline-dispatch
git pull
./deploy/install.sh
```

Your settings, credentials and history in `/var/lib/ridgeline-dispatch` and `/etc/ridgeline-dispatch` are kept. Migrations run automatically.

Logs: `journalctl -u ridgeline-dispatch -f`

## Option B: Docker Compose

```bash
cp config/ridgeline.env.example ridgeline.env
chmod 600 ridgeline.env
# For the browser adapter: export RIDGELINE_INSTALL_BROWSER=true
docker compose up -d --build
docker compose exec ridgeline-dispatch ridgeline-dispatch create-admin admin
```

If Docker Hub rate-limits the base image pull, point the build at a mirror of the same image:
`docker compose build --build-arg BASE_IMAGE=<mirror>/python:3.12-slim-bookworm`.

Inside the container the app listens on 0.0.0.0:8080; Compose publishes it on 127.0.0.1:8080 only.

## Reaching the dashboard

It is local-only by default. Choose one:

- SSH tunnel: `ssh -L 8080:127.0.0.1:8080 root@<host>` then open http://127.0.0.1:8080
- VPN (Tailscale, WireGuard) and set `RIDGELINE_BIND_HOST` to the VPN address.
- TLS reverse proxy (Caddy, nginx) on the same host, proxying to 127.0.0.1:8080. Set `RIDGELINE_COOKIE_SECURE=true`.

Do not publish it directly to the internet.

## First-time setup

1. Sign in as the admin you created.
2. **Settings → Pumble webhooks**: paste one webhook URL per channel. Then **Integration → Pumble test message** for each channel and confirm the message arrives (see [pumble.md](pumble.md)).
3. **Settings**: check the commission rate (65% default), polling interval (5–15 s) and channel routing.
4. **Integration**: pick a method and follow [towbook-integration.md](towbook-integration.md). Until the mapping is validated, the live adapters refuse to run and report a configuration problem in #dispatch-errors.
5. The first successful poll is the initial synchronization. It stores everything already in Towbook without posting it, then sends one summary to #dispatch-admin. Posting starts with the next change.

## Health checks

- `GET /healthz` – process is alive (always 200 while running).
- `GET /readyz` – 200 with `status` `ready` or `degraded` when the database works and the poller is running; 503 if the database is down or the poller has stalled. `integration` shows `ok`, `auth_expired`, `unavailable`, `config_error` or `disabled`.

Both endpoints are unauthenticated and contain no call data.
