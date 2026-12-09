#!/usr/bin/env bash
# Installs or updates the JK-BMS web monitor on this machine (Raspberry Pi / Debian / Ubuntu).
# The same script sets up every role; config.json "mode" decides what runs:
#   all (default) = Pi polls and serves pages, collector = Pi without pages, web = pages only.
# Run from the project folder:  ./deploy/install.sh
# Creates .venv, writes config.json if missing, installs and (re)starts the
# jk-bms systemd service. Safe to run again after every update.
set -euo pipefail
cd "$(dirname "$0")/.."
APP_DIR="$(pwd)"
APP_USER="$(id -un)"

if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
  echo "Python 3.9+ is required:  sudo apt install python3 python3-venv"; exit 1
fi
if ! python3 -c 'import venv, ensurepip' 2>/dev/null; then
  echo "==> Installing python3-venv"
  sudo apt-get update -qq && sudo apt-get install -y -qq python3-venv
fi

echo "==> Python venv in $APP_DIR/.venv"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt
# make `python -m jkbms...` work from any directory
SITE=$(.venv/bin/python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')
echo "$APP_DIR" > "$SITE/jkbms.pth"

if [ ! -f config.json ]; then
  echo "==> Writing default config.json (edit it to change port, baud rate, address...)"
  cp config.example.json config.json
fi
mkdir -p data
MODE=$(.venv/bin/python -c 'from jkbms.config import load_config; print(load_config()["mode"])') \
  || { echo "config.json is not valid (see the error above)"; exit 1; }
echo "==> Mode: $MODE"

if [ "$MODE" != "web" ] && ! id -nG "$APP_USER" | grep -qw dialout; then
  echo "==> Adding $APP_USER to the dialout group (serial port access)"
  sudo usermod -aG dialout "$APP_USER"
fi

echo "==> Unit tests"
.venv/bin/pip install -q pytest httpx >/dev/null 2>&1 || true
.venv/bin/python -m pytest -q tests || { echo "tests failed"; exit 1; }

BACKEND=$(.venv/bin/python -c 'from jkbms.config import load_config; print(load_config()["history"]["backend"])')
LOG_NS=""
if [ "$BACKEND" = "postgres" ]; then
  # The service log is stored in PostgreSQL: keep this service's journal in RAM only (no SD-card writes).
  echo "==> journal for jk-bms kept in RAM (log is stored in PostgreSQL)"
  sudo install -m 0644 deploy/journald@jk-bms.conf /etc/systemd/journald@jk-bms.conf
  LOG_NS="LogNamespace=jk-bms"
else
  sudo rm -f /etc/systemd/journald@jk-bms.conf
fi

echo "==> systemd service (user $APP_USER, folder $APP_DIR)"
sed -e "s|@USER@|$APP_USER|g" -e "s|@APP_DIR@|$APP_DIR|g" -e "s|@LOG_NAMESPACE@|$LOG_NS|g" deploy/jk-bms.service \
  | sudo tee /etc/systemd/system/jk-bms.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable jk-bms.service >/dev/null
sudo systemctl restart jk-bms.service
sleep 3
systemctl --no-pager --lines=5 status jk-bms.service || true

if [ "$MODE" = "collector" ]; then
  echo
  echo "==> Collector running: data goes to PostgreSQL. Open the web pages on the server in \"web\" mode."
  exit 0
fi
PORT=$(.venv/bin/python -c 'from jkbms.config import load_config; print(load_config()["http"]["port"])')
echo
echo "==> Open http://$(hostname).local:$PORT  or  http://$(hostname -I | awk '{print $1}'):$PORT"
if ! .venv/bin/python -c 'from jkbms.auth import make_auth; from jkbms.config import load_config; import sys; sys.exit(0 if make_auth(load_config()).configured else 1)' 2>/dev/null; then
  echo "==> Next step: open the page and create the password that protects settings and controls"
  echo "    (or run $APP_DIR/set-password.sh)."
fi
