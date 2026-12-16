#!/usr/bin/env bash
# Installs Ridgeline Admin as a systemd service on Debian 12+ or Ubuntu 22.04+
# (for example a Proxmox LXC container). Run as root from the project directory.
#   sudo ./deploy/install.sh            # install or upgrade
#   sudo ./deploy/install.sh --browser  # also install Playwright Chromium for the browser monitor
set -euo pipefail

APP_DIR=/opt/ridgeline-dispatch
DATA_DIR=/var/lib/ridgeline-dispatch
CONF_DIR=/etc/ridgeline-dispatch
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
if [[ -f "$SCRIPT_DIR/pyproject.toml" ]]; then
  SRC_DIR="$SCRIPT_DIR"
elif [[ -f "$SCRIPT_DIR/../pyproject.toml" ]]; then
  SRC_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
else
  echo "Cannot find the Ridgeline Admin source (pyproject.toml) next to this script." >&2
  echo "Extract the full project archive and run ./deploy/install.sh from inside it." >&2
  exit 1
fi
WITH_BROWSER=0
[[ "${1:-}" == "--browser" ]] && WITH_BROWSER=1

if [[ $EUID -ne 0 ]]; then
  echo "Run as root (sudo)." >&2
  exit 1
fi

echo "Installing system packages"
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip sqlite3 ca-certificates tzdata sudo >/dev/null

PYV=$(python3 -c 'import sys; print("%d%02d" % sys.version_info[:2])')
if (( PYV < 311 )); then
  echo "Python 3.11 or newer is required (found $(python3 --version))." >&2
  exit 1
fi

id ridgeline >/dev/null 2>&1 || useradd --system --home "$DATA_DIR" --shell /usr/sbin/nologin ridgeline
install -d -o ridgeline -g ridgeline -m 700 "$DATA_DIR"
install -d -o root -g ridgeline -m 750 "$CONF_DIR"
install -d -m 755 "$APP_DIR"

echo "Creating virtual environment in $APP_DIR/venv"
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q --upgrade pip
"$APP_DIR/venv/bin/pip" install -q "$SRC_DIR"

if (( WITH_BROWSER )); then
  echo "Installing Playwright Chromium"
  "$APP_DIR/venv/bin/pip" install -q "playwright>=1.44"
  PLAYWRIGHT_BROWSERS_PATH=/opt/ridgeline-dispatch/browsers "$APP_DIR/venv/bin/python" -m playwright install --with-deps chromium
  chmod -R a+rX /opt/ridgeline-dispatch/browsers
  grep -q PLAYWRIGHT_BROWSERS_PATH "$CONF_DIR/ridgeline.env" 2>/dev/null || NEED_PW_ENV=1
fi

if [[ ! -f "$CONF_DIR/ridgeline.env" ]]; then
  install -o root -g ridgeline -m 640 "$SRC_DIR/config/ridgeline.env.example" "$CONF_DIR/ridgeline.env"
  echo "Wrote $CONF_DIR/ridgeline.env from the example. Review it."
fi
if [[ "${NEED_PW_ENV:-0}" == 1 ]]; then
  echo "PLAYWRIGHT_BROWSERS_PATH=/opt/ridgeline-dispatch/browsers" >> "$CONF_DIR/ridgeline.env"
fi

run_as_app() {
  sudo -u ridgeline bash -c 'set -a; . "$0"; set +a; exec "$@"' "$CONF_DIR/ridgeline.env" "$@"
}

install -m 644 "$SRC_DIR/deploy/ridgeline-dispatch.service" /etc/systemd/system/ridgeline-dispatch.service
systemctl daemon-reload

echo "Applying database migrations"
run_as_app "$APP_DIR/venv/bin/ridgeline-dispatch" migrate

if ! run_as_app "$APP_DIR/venv/bin/python" - <<'PY'
import sys
from ridgeline_dispatch.cli import _db
from ridgeline_dispatch.security import user_count
_, db = _db()
sys.exit(0 if user_count(db) else 1)
PY
then
  read -rp "Create the first admin. Username: " ADMIN_USER
  run_as_app "$APP_DIR/venv/bin/ridgeline-dispatch" create-admin "$ADMIN_USER"
fi

systemctl enable --now ridgeline-dispatch
systemctl restart ridgeline-dispatch

echo "Installing the dashboard update service"
install -d -o root -g ridgeline -m 750 /var/lib/ridgeline-update
install -m 755 "$SRC_DIR/deploy/update.sh" /usr/local/sbin/ridgeline-update.new
mv -f /usr/local/sbin/ridgeline-update.new /usr/local/sbin/ridgeline-update
printf 'SRC_DIR=%s\n' "$SRC_DIR" > "$CONF_DIR/update.conf"
chmod 644 "$CONF_DIR/update.conf"
install -m 644 "$SRC_DIR/deploy/ridgeline-update.service" /etc/systemd/system/ridgeline-update.service
install -m 644 "$SRC_DIR/deploy/ridgeline-update.path" /etc/systemd/system/ridgeline-update.path
systemctl daemon-reload
systemctl enable --now ridgeline-update.path >/dev/null 2>&1 || true
if [[ "${RIDGELINE_UPDATING:-0}" != 1 ]]; then
  /usr/local/sbin/ridgeline-update init || true
fi
sleep 3
systemctl --no-pager --lines=5 status ridgeline-dispatch || true

PORT=$(grep -E '^RIDGELINE_BIND_PORT=' "$CONF_DIR/ridgeline.env" | cut -d= -f2)
echo
echo "Installed. Dashboard: http://127.0.0.1:${PORT:-8080}/ (local only by default)."
echo "From another machine: ssh -L ${PORT:-8080}:127.0.0.1:${PORT:-8080} root@<container-ip>"
echo "Back up $DATA_DIR/secret.key somewhere safe. Without it, stored credentials cannot be decrypted."
