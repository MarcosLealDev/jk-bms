#!/usr/bin/env bash
# Build the backend and frontend images for amd64 + arm64 and push them to Docker Hub.
# Run from a clean checkout of a release tag, after `docker login`:
#   git checkout v2.2.0 && ./deploy/push-images.sh [docker-hub-namespace]
# PUSH=0 ./deploy/push-images.sh   builds without pushing (check only).
set -euo pipefail
cd "$(dirname "$0")/.."
NS="${1:-marcoslealdev}"
PUSH="${PUSH:-1}"

TAG=$(git describe --tags --exact-match 2>/dev/null) || { echo "Check out a release tag first (git checkout v2.2.0)"; exit 1; }
[ -z "$(git status --porcelain)" ] || { echo "Working tree has changes; commit or stash them first"; exit 1; }
VERSION="${TAG#v}"
MINOR="${VERSION%.*}"

docker buildx inspect jkbms-multi >/dev/null 2>&1 || docker buildx create --name jkbms-multi --driver docker-container >/dev/null
OUT=$([ "$PUSH" = 1 ] && echo "--push" || echo "--output=type=cacheonly")

for spec in "jk-bms:Dockerfile" "jk-bms-frontend:frontend/Dockerfile"; do
  img="${spec%%:*}"; file="${spec#*:}"
  echo "==> $NS/$img:$VERSION ($MINOR, latest) for linux/amd64 + linux/arm64"
  docker buildx build --builder jkbms-multi --platform linux/amd64,linux/arm64 -f "$file" \
    -t "$NS/$img:$VERSION" -t "$NS/$img:$MINOR" -t "$NS/$img:latest" $OUT .
done
[ "$PUSH" = 1 ] && echo "==> Pushed. On the NAS: JKBMS_VERSION=$VERSION in Dockhand, then pull and redeploy." || echo "==> Build check OK (nothing pushed)."
