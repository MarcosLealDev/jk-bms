#!/usr/bin/env bash
# Set or change the password that protects settings and controls.
#   ~/jk-bms/set-password.sh
# Works from any directory; takes effect immediately and logs out existing sessions.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
exec .venv/bin/python -m jkbms.passwd
