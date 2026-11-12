@AGENTS.md

# Claude-only
- For anything under `switchboard/web-ui/`, use the `switchboard-ui` skill first.
- After a UI change, ask the `ui-reviewer` subagent to review the diff before the PR.
- `.claude/hooks/after-edit.sh` lints every CSS/TS/TSX edit in `web-ui`; fix its findings, do not bypass it.
- Path rules live in `.claude/rules/` (`ui.md`, `css-tokens.md`).
