# Switchboard

Phone-first orchestration of coding agents. You talk to an orchestrator agent over
Telegram; it creates tasks and starts Claude agents, each in its own git worktree. Every
question or permission request an agent raises reaches your phone as a Telegram message
with buttons (and the web inbox); the run blocks until that exact question is answered.

Status: **milestone M2** (Telegram, orchestrator, worker isolation, deployment). Codex
workers, routine questions answered by the orchestrator, Linear and PR creation come in
M3–M4.

- Design: [docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md](../docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md)
- Plans: [M1](../docs/superpowers/plans/2026-09-30-switchboard-m1-core.md), [M2](../docs/superpowers/plans/2026-09-30-switchboard-m2-telegram-orchestrator.md)
- What was built, decisions and open issues: execution records for [M1](../docs/superpowers/plans/2026-09-30-switchboard-m1-core-execution.md) and [M2](../docs/superpowers/plans/2026-09-30-switchboard-m2-telegram-orchestrator-execution.md)
- Deploying on a server: [deploy/README.md](deploy/README.md)

## How it works

- **Core** (`src/switchboard/core/`) owns all state in one SQLite file: tasks, runs,
  questions, messages, accounts and an append-only event log. Answers are
  compare-and-set, so the first answer from any channel wins.
- **RunManager** starts tasks in per-task worktrees (branch `sb/<task_id>`), picks an
  account with free capacity, queues tasks when none is free, detects stalled runs, and
  recovers runs after a restart.
- **Claude runtime** (`src/switchboard/runtimes/claude.py`) runs each task as a Claude
  Agent SDK session. AskUserQuestion calls become decision questions; tool calls outside
  the auto-allow policy become permission questions.
- **Telegram** (`src/switchboard/channels/`) long-polls the bot (no webhook). Questions
  arrive as one plain-text message with buttons (Allow/Deny, the failure actions, or the
  options of a single-choice question) and a link to the web page; a tap or a reply
  answers through core, with no model in between. `/status`, `/inbox` and
  `/stop <run_id>` bypass the orchestrator; any other text goes to it. At most one
  message per second is sent, and long text is cut with a link to the web page.
- **Orchestrator** (`src/switchboard/orchestrator/`) is one long-lived Claude session
  with a closed tool list (`status`, `create_task`, `reorder_queue`, `start_run`,
  `send_to_run`, `interrupt_run`, `stop_run`, `close_task`, `reply_to_user`) plus
  read-only Read/Glob/Grep inside your repos. It wakes for your messages and when runs
  go idle, with a status snapshot each time. It cannot answer permission, approval,
  decision or failure questions, nor resume a run that has one pending: those come to
  you directly from core. Its session id is kept across restarts. After two consecutive
  errors on one event the session is reset and re-seeded (you are told); while it keeps
  failing you get a single "orchestrator is unavailable" note, and a "recovered" note
  once it works again. Your messages that arrive during such an outage are kept, not
  dropped: they are handled (flagged as a retry) once it recovers, or after a restart.
- **Web** (`src/switchboard/web/`) serves a JSON API under `/api` (including
  `POST /api/chat` to the orchestrator) and phone pages. Requests must carry
  `Tailscale-User-Login` matching your login, which `tailscale serve` adds.

## Telegram

Create a bot with @BotFather, open **the private chat with the bot** and send it a
message, then put your chat id in `telegram_chat_id`. Only that private chat is served:
a message or button press is accepted only when the chat is private, its id is
`telegram_chat_id` and the sender is you. Groups are ignored (any member could press
Allow), and ignored updates are logged by chat id only, never their text.

The bot token comes only from `SWITCHBOARD_TELEGRAM_TOKEN`, never from YAML, and is
removed from the process environment at startup so no agent inherits it. Without
`telegram_chat_id` Telegram is off, and the orchestrator is off too unless
`orchestrator_enabled: true`. Then you can write to it through `POST /api/chat`, but
its replies (and its "reset"/"unavailable" notes) are only recorded in the database:
nothing shows them until the M2b dashboard. Without Telegram, treat the orchestrator as
write-only and follow progress on the web pages.

## Run it locally

```bash
cd switchboard
uv sync
cp -r config.example ~/switchboard-config   # then edit the three files
export SWITCHBOARD_TELEGRAM_TOKEN=<bot token>   # only if telegram_chat_id is set
uv run switchboard serve --config ~/switchboard-config
```

For a laptop, remove `bind_socket`, `worker_user` and `worker_cli` from
`switchboard.yaml` (agents then run as you, listening on `bind_host:bind_port`) and set
`worktree_root`, `db_path` and the repo and account paths to local directories. Open the
pages through `tailscale serve --bg 8700` so the login header is added; a plain browser
tab on `localhost:8700` gets 403.

The bash sandbox works on macOS (seatbelt) and Linux (bubblewrap, plus `socat`), and
sessions refuse to start when it is unavailable. Set `sandbox.enabled: false` only on a
machine where it is not available.

Configuration (`config.example/`):

| file | contents |
| --- | --- |
| `switchboard.yaml` | database, worktree root, Tailscale login, caps, stall minutes, models, bind socket or address, web base URL, Telegram chat id, orchestrator switch, model and account, worker user and wrapper, sandbox |
| `accounts.yaml` | Claude accounts: alias, provider, config directory (a logged-in `CLAUDE_CONFIG_DIR`), max concurrent runs |
| `repos.yaml` | repos cloned on this machine: alias, path, default branch, commands the agent may run without asking |

## Command line

```bash
switchboard serve --config DIR
switchboard task add --config DIR --repo app --title "..." [--body "..."] [--queue]
switchboard account enable <alias> --config DIR    # after re-logging in an account
switchboard doctor --config DIR [--env-file FILE] [--daemon-user USER] [--python PATH]
```

`doctor` runs on the host, as root, and checks worker isolation: the Telegram token is
present, the sandbox is on with safe settings, no shell or interpreter is excluded from
the sandbox, `worker_cli --version` works as the daemon user, clone roots are not
group-writable and each repo's `.git/config` and `.git/hooks` are protected (immutable on
Linux), and the worker user cannot
read the database, list the state directory or connect to the API socket (or port). Each
probe runs first as root (the control) and then as the worker user; only an explicit
denial after a successful control passes. `--python` (default `/usr/bin/python3`) runs
those probes as root, so it must be a root-owned interpreter that nobody else can write.
It exits 1 if any line is `FAIL`.

## Security

Agents can run arbitrary code: an auto-allowed command that runs repo code (a test
runner) plus auto-allowed edits in the worktree allow it by design. On the host,
Switchboard contains that code: agents (and the orchestrator) run as a separate OS user
(`worker_user`, through the `worker_cli` sudo wrapper) inside the Claude Code bash
sandbox, the database is in a 0700 directory, and the API listens on a 0600 Unix socket.
`switchboard doctor` checks all of it; see [deploy/README.md](deploy/README.md), which
also records the accepted risk that a worker can rewrite refs in the repo's `.git`. On a
laptop without `worker_user`, agents run as you and can reach the local API.

## Tests

```bash
uv run pytest -q          # unit and end-to-end tests
uv run ruff check .
SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR=~/.claude uv run pytest -m live -v   # real Claude session, uses your subscription
```

`tests/e2e/test_m1_flow.py` and `tests/e2e/test_m2_flow.py` drive the whole app and
compare against `tests/e2e/artifacts/m1_flow.e2e.json` and `m2_flow.e2e.json`; set
`SWITCHBOARD_UPDATE_ARTIFACTS=1` to regenerate them after an intended change.
`tests/test_deploy.py` checks the files in `deploy/` (and runs `shellcheck` on the
wrappers when it is installed).
