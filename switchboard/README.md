# Switchboard

Phone-first orchestration of coding agents. You hand a task to Switchboard; it runs a Claude agent
in a git worktree of your repo, and every question or permission request the agent raises lands in
a web inbox you answer from your phone. The run blocks until that exact question is answered.

Status: **milestone M1** (core, Claude worker, web inbox). Telegram, the orchestrator agent, Codex
workers, Linear and PR creation come in M2–M4.

- Design: [docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md](../docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md)
- M1 plan: [docs/superpowers/plans/2026-09-30-switchboard-m1-core.md](../docs/superpowers/plans/2026-09-30-switchboard-m1-core.md)
- What was built, decisions and open issues: [execution record](../docs/superpowers/plans/2026-09-30-switchboard-m1-core-execution.md)

## How it works

- **Core** (`src/switchboard/core/`) owns all state in one SQLite file: tasks, runs, questions,
  accounts and an append-only event log. Answers are compare-and-set, so the first answer from any
  channel wins.
- **RunManager** starts tasks in per-task worktrees (branch `sb/<task_id>`), picks an account with
  free capacity, queues tasks when none is free, detects stalled runs, and recovers runs after a
  restart.
- **Claude runtime** (`src/switchboard/runtimes/claude.py`) runs each task as a Claude Agent SDK
  session. The agent's AskUserQuestion calls become decision questions; tool calls outside the
  auto-allow policy become permission questions.
- **Web** (`src/switchboard/web/`) serves a JSON API under `/api` and phone pages (inbox, question,
  run, task, new task). Requests must carry `Tailscale-User-Login` matching your login, which
  `tailscale serve` adds.

## Run it locally

```bash
cd switchboard
uv sync
cp -r config.example ~/switchboard-config   # then edit the three files
uv run switchboard serve --config ~/switchboard-config
```

Configuration (`config.example/`):

| file | contents |
| --- | --- |
| `switchboard.yaml` | database path, worktree root, your Tailscale login, run caps, stall minutes, model, bind address |
| `accounts.yaml` | Claude accounts: alias, provider, config directory (a logged-in `CLAUDE_CONFIG_DIR`), max concurrent runs |
| `repos.yaml` | repos cloned on this machine: alias, path, default branch, commands the agent may run without asking |

Open the pages through `tailscale serve --bg 8700` so the login header is added; a plain browser tab
on `localhost:8700` gets 403.

## Command line

```bash
switchboard serve --config DIR
switchboard task add --config DIR --repo app --title "..." [--body "..."] [--queue]
switchboard account enable <alias> --config DIR    # after re-logging in an account
```

## Security

Read the comment in `config.example/repos.yaml` before adding commands to `auto_allow_commands`.
An auto-allowed command that runs repo code (a test runner, a build script) plus auto-allowed edits
in the worktree means the agent can run arbitrary code as the daemon's OS user, and that code can
reach the local API. That is acceptable for a local trial on your own machine; before deploying,
run agents under a separate OS user or sandbox.

## Tests

```bash
uv run pytest -q          # unit and end-to-end tests
uv run ruff check .
SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR=~/.claude uv run pytest -m live -v   # real Claude session, uses your subscription
```

`tests/e2e/test_m1_flow.py` drives the whole app and compares against
`tests/e2e/artifacts/m1_flow.e2e.json`; set `SWITCHBOARD_UPDATE_ARTIFACTS=1` to regenerate it after
an intended change.
