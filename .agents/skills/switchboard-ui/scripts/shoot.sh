#!/usr/bin/env bash
# Screenshot one route at 390x844 and 1280x800 in both themes.
# Usage: shoot.sh [route]   (default "/")   Optional: SHOOT_API=file.json
# Runs from anywhere. Builds the app if dist/ is missing, serves it with
# `vite preview`, and answers /api from a few built-in Home-shaped fixtures
# (no daemon). A path with no fixture answers 404, so the page shows its error
# state: the run lists those paths at the end. Give them bodies in a JSON file
# ({"/api/path": body}) and pass it as SHOOT_API. Files go to a per-run folder
# /tmp/shoot/<route-slug>-<pid>/ as <slug>-<theme>-<WxH>.png.
set -euo pipefail
route="${1:-/}"
web="$(cd "$(dirname "$0")/../../../../switchboard/web-ui" && pwd)"
cd "$web"
if [ ! -d node_modules ]; then
  echo "shoot: $web/node_modules missing, run pnpm install first" >&2
  exit 1
fi
[ -f dist/index.html ] || pnpm run build
slug="$(printf '%s' "$route" | sed -E 's/[^A-Za-z0-9]+/-/g; s/^-//; s/-$//')"
slug="${slug:-home}"
out="/tmp/shoot/${slug}-$$"
mkdir -p "$out"
SHOOT_ROUTE="$route" SHOOT_OUT="$out" pnpm exec playwright test -c playwright.shoot.config.ts
# fail closed: a skipped spec (no Chromium) writes nothing and must not look like success
if ! ls "$out"/*.png >/dev/null 2>&1; then
  echo "shoot: no screenshots written (is Chromium installed? pnpm exec playwright install chromium)" >&2
  exit 1
fi
echo "shots: $out"
ls "$out"/*.png
if [ -s "$out/404.txt" ]; then
  echo "no fixture (answered 404; an error state in a shot may come from these; see SHOOT_API in the skill):"
  sort -u "$out/404.txt" | sed 's/^/  /'
fi
