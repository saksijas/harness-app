#!/usr/bin/env bash
# PostToolUse hook (Edit|Write): lint the one edited web-ui file.
#   *.css        -> stylelint <file>
#   *.ts, *.tsx  -> tsc --noEmit (first 40 lines of output)
# Findings go to stderr with exit 2 (Claude Code feeds that back to the agent).
# Missing node_modules or lint binary: skip note, exit 0. Anything else: exit 0.
# SB_WEBUI_DIR overrides the web-ui directory (used by the test).

input="$(cat)"
file=""
if command -v jq >/dev/null 2>&1; then
  file="$(printf '%s' "$input" | jq -r '.tool_input.file_path // empty' 2>/dev/null)"
elif command -v python3 >/dev/null 2>&1; then
  file="$(printf '%s' "$input" | python3 -c 'import json,sys
try:
    print(json.load(sys.stdin).get("tool_input", {}).get("file_path") or "")
except Exception:
    pass' 2>/dev/null)"
fi
[ -n "$file" ] || exit 0

root="${CLAUDE_PROJECT_DIR:-$(cd "$(dirname "$0")/../.." && pwd)}"
web="${SB_WEBUI_DIR:-$root/switchboard/web-ui}"
case "$file" in
  "$web"/*) ;;
  *) exit 0 ;;
esac

case "$file" in
  *.css) kind=css ;;
  *.ts | *.tsx) kind=ts ;;
  *) exit 0 ;;
esac
[ -f "$file" ] || exit 0

if [ ! -d "$web/node_modules" ]; then
  echo "after-edit: web-ui/node_modules missing, lint skipped (run pnpm install in switchboard/web-ui)" >&2
  exit 0
fi

cd "$web" || exit 0
# the checkout's node_modules may predate the lint tools: skip with a note
if [ "$kind" = css ] && [ ! -x node_modules/.bin/stylelint ]; then
  echo "after-edit: stylelint not installed, lint skipped (pnpm install in switchboard/web-ui)" >&2
  exit 0
fi
if [ "$kind" = ts ] && [ ! -x node_modules/.bin/tsc ]; then
  echo "after-edit: tsc not installed, lint skipped (pnpm install in switchboard/web-ui)" >&2
  exit 0
fi
if [ "$kind" = css ]; then
  out="$(node_modules/.bin/stylelint "$file" 2>&1)" && exit 0
  printf '%s\n' "$out" | head -40 >&2
  exit 2
fi
out="$(node_modules/.bin/tsc --noEmit 2>&1)" && exit 0
printf '%s\n' "$out" | head -40 >&2
exit 2
