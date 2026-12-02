#!/usr/bin/env bash
# Optional: push a local checkout to a Pi and (re)install it there.
#   ./deploy/deploy.sh pi@raspberrypi.local
set -euo pipefail
TARGET="${1:?usage: $0 user@host}"
cd "$(dirname "$0")/.."
rsync -az --delete \
  --exclude .venv --exclude data --exclude config.json --exclude __pycache__ \
  --exclude .pytest_cache --exclude .DS_Store --exclude .git \
  ./ "$TARGET:jk-bms/"
ssh -t "$TARGET" 'bash ~/jk-bms/deploy/install.sh'
