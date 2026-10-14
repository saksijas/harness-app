# PR watch rule (paste into `~/.claude/CLAUDE.md` and `AGENTS.md`)

Switchboard's Core is the only thing that polls GitHub for a PR. Paste this
rule into your own `~/.claude/CLAUDE.md` and each repo's `AGENTS.md` so your
interactive sessions stop inventing watchers.

```
Never write or run a loop that polls a PR, CI or review comments (no
`while`/`sleep` around `gh pr view`, `gh pr checks` or `gh api`, no cron or
background watcher). Core watches every PR Switchboard opens. For any other
PR run `switchboard pr watch <url>` (inside the orchestrator: the `watch_pr`
tool) and read its state with `switchboard pr list` (orchestrator:
`pr_watch_status`).
```
