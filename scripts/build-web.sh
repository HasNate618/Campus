#!/usr/bin/env bash
# Build the Campus web UI into web/dist.
#
# The deployment serves web/dist directly (the container mounts the repo at
# /app), so the frontend MUST be rebuilt after any change to web/src — the
# Python-side restarts do NOT rebuild it. Run this (or `make build-web`)
# whenever you touch frontend code.
#
# Uses the node:22-alpine image so no local Node toolchain is required.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT/web"

echo ">> building web UI (npm ci + vite build)"
# Pass the host's commit through: the container mounts only web/, so git is not
# visible inside it and the build stamp would otherwise always be "unknown".
BUILD_SHA="$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)"
# npm ci is the slow half (~15s) and it only matters when the lockfile moves;
# node_modules lives in the checkout, so it survives between builds.
LOCK_HASH="$(sha256sum package-lock.json | cut -c1-16)"
STAMP="node_modules/.lock-stamp"   # inside node_modules: ignored by git, dies with a clean install
if [ -f "$STAMP" ] && [ "$(cat "$STAMP")" = "$LOCK_HASH" ] && [ -d node_modules ]; then
  INSTALL="true"
else
  INSTALL="npm ci"
fi

docker run --rm -e BUILD_SHA="$BUILD_SHA" -v "$ROOT/web":/app/web -w /app/web node:22-alpine \
  sh -c "$INSTALL && npm run build" && echo "$LOCK_HASH" > "$STAMP"

echo ">> web/dist rebuilt at $ROOT/web/dist (build stamp: $BUILD_SHA)"
echo "   The running campus container picks it up on next request (no restart needed)."
