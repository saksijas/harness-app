#!/usr/bin/env bash
# Screenshot one route at 390x844 and 1280x800 in both themes into /tmp/shoot/.
# Usage: shoot.sh [route]   (default "/")
# Runs from anywhere. Builds the app if dist/ is missing, serves it with
# `vite preview`, and answers /api with empty JSON (no daemon needed), so the
# shot shows the page's empty/loading shape. Files: <slug>-<theme>-<WxH>.png
set -euo pipefail
route="${1:-/}"
web="$(cd "$(dirname "$0")/../../../../switchboard/web-ui" && pwd)"
cd "$web"
if [ ! -d node_modules ]; then
  echo "shoot: $web/node_modules missing, run pnpm install first" >&2
  exit 1
fi
[ -f dist/index.html ] || pnpm run build
rm -rf /tmp/shoot
mkdir -p /tmp/shoot
SHOOT_ROUTE="$route" pnpm exec playwright test -c playwright.shoot.config.ts
# fail closed: a skipped spec (no Chromium) writes nothing and must not look like success
if ! ls /tmp/shoot/*.png >/dev/null 2>&1; then
  echo "shoot: no screenshots written (is Chromium installed? pnpm exec playwright install chromium)" >&2
  exit 1
fi
ls /tmp/shoot
