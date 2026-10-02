# Switchboard

Phone-first orchestration of coding agents. You talk to an orchestrator agent over
Telegram; it creates tasks and starts Claude agents, each in its own git worktree. Every
question or permission request an agent raises reaches your phone as a Telegram message
with buttons (and the dashboard); the run blocks until that exact question is answered.

Status: **milestone M3a** (runtime foundation on top of M2b's dashboard, Telegram,
orchestrator, worker isolation and deployment): Codex workers, one writer per task
workspace, versioned schema migrations. Personas and task modes (M3b), accounts and
repo management (M3c), routine questions answered by the orchestrator, Linear and PR
creation come later.

- Design: [docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md](../docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md)
- Plans: [M1](../docs/superpowers/plans/2026-09-30-switchboard-m1-core.md), [M2](../docs/superpowers/plans/2026-09-30-switchboard-m2-telegram-orchestrator.md), [M2b](../docs/superpowers/plans/2026-10-01-switchboard-m2b-dashboard.md)
- Roadmap: [docs/superpowers/specs/2026-10-01-switchboard-roadmap.md](../docs/superpowers/specs/2026-10-01-switchboard-roadmap.md)
- What was built, decisions and open issues: execution records for [M1](../docs/superpowers/plans/2026-09-30-switchboard-m1-core-execution.md), [M2](../docs/superpowers/plans/2026-09-30-switchboard-m2-telegram-orchestrator-execution.md), [M2b](../docs/superpowers/plans/2026-10-01-switchboard-m2b-dashboard-execution.md) and [M3a](../docs/superpowers/plans/2026-10-01-switchboard-m3a-runtime-foundation-execution.md)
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
- **Web** (`src/switchboard/web/`) serves a typed JSON API under `/api` (including
  `POST /api/chat` to the orchestrator and the live event stream
  `GET /api/events/stream`), the dashboard under `/app/`, and the M1 phone pages
  (`/inbox`, `/q/<id>`, `/run/<id>`, `/task/<id>`, `/new`). Every request must carry
  `Tailscale-User-Login` matching your login, which `tailscale serve` adds (see
  [Access](#access)).
- **Dashboard** (`web-ui/`, React + Vite + TypeScript): the laptop and phone UI, built
  once and served by the daemon (see [Dashboard](#dashboard)).

## Runtimes

A task runs on one of two runtimes, chosen per task (`runtime: claude | codex`) through
the API or the orchestrator in M3a (the dashboard's runtime picker arrives with M3b; the
dashboard and `/new` start Claude tasks until then), each with accounts of its own
provider in `accounts.yaml`:

- **Claude** (`runtimes/claude.py`): the Claude Agent SDK. On the server it runs as
  `sbworker` (`worker_cli`); model from `claude_model`.
- **Codex** (`runtimes/codex.py`): `codex app-server --listen stdio://` over JSON-RPC,
  one child per run; model from `codex_model` (unset = Codex's own default). On the
  server it runs as its own user `sbcodex` through `codex_worker_cli` /
  `codex_worker_user`; on a laptop (`codex_cli`, default `codex`) it runs as you and the
  read risk documented in [deploy/README.md](deploy/README.md) ("Codex isolation")
  remains. Codex runs with approval policy `on-request` and the `workspace-write`
  sandbox limited to the worktree (and the repo's `.git`), network off, `/tmp` and
  `$TMPDIR` excluded; each run's `TMPDIR` is its own `<worktree>/.switchboard/tmp`.
  Approvals become permission questions. A Codex command approval asks to run the
  command outside the sandbox (network on, writes beyond the worktree), so it is never
  auto-allowed: `auto_allow_commands` applies to Claude only. File changes inside the
  worktree are auto-allowed like Claude's; network and sandbox-widening requests are
  always declined; an approval Codex withdraws (`serverRequest/resolved`) is cancelled
  in the inbox.

Both runtimes produce the same callbacks (`runtimes/base.py`: `RunSpec` in,
`RuntimeCallbacks` out), so questions, activity and stall detection do not care which
one runs.

**One writer per workspace.** A task has one worktree and at most one run on it. A
second start of the same task is refused (`already has a run in progress`: HTTP 409,
tool error, or a skipped queue pump tick); so is a start on a runtime the daemon does
not have (409 / tool error). Claims are journaled in the `reservations`
table and as `reservation.*` task events, and reconciled at startup, so a crash
between the claim and the run never blocks the task for good.

**Schema.** `store.SCHEMA` is frozen; every later change is an entry in
`core/migrations.py` keyed on `PRAGMA user_version` (additive only, one transaction per
migration). A database newer than the code is refused with a clear error.

## Telegram

Create a bot with @BotFather, open **the private chat with the bot** and send it a
message, then put your chat id in `telegram_chat_id`. Only that private chat is served:
a message or button press is accepted only when the chat is private, its id is
`telegram_chat_id` and the sender is you. Groups are ignored (any member could press
Allow), and ignored updates are logged by chat id only, never their text.

The bot token comes only from `SWITCHBOARD_TELEGRAM_TOKEN`, never from YAML, and is
removed from the process environment at startup so no agent inherits it. Without
`telegram_chat_id` Telegram is off, and the orchestrator is off too unless
`orchestrator_enabled: true`. Then you talk to it on the dashboard's Chat page
(`POST /api/chat`), where its replies and its "reset"/"unavailable" notes appear too.
With Telegram on, the Chat page shows the messages of both channels.

## Dashboard

What it shows (`/app/`, `/` redirects there once it is built):

- **Inbox** (the start page): what waits on you, in three groups. *Needs you*: pending
  questions (permission, approval, decision); *Ready to inspect*: runs that finished
  their turn (idle) with nothing pending; *Failures*: failure questions and failed runs.
  Next to it: every agent (filter with `/`, move with `j`/`k`, open with `Enter`), the
  queue (drag to reorder on a laptop, up/down buttons on a phone) and drafts. The inbox
  only links; nothing on it answers a question.
- **Run detail** (`/app/runs/<id>`): the agent's activity live (assistant text, tool
  calls with redacted, shortened arguments, status changes), its pending question, the
  files the run changed in its worktree, and steering: send a message, interrupt and
  send, interrupt, stop. Answering a question records the run's move back to running,
  so the feed shows "status → running" right after "status → waiting".
- **Questions** (`/app/questions`): every pending question as a card. `j`/`k` select a
  card, `a`/`d` allow or deny the selected permission or approval question. Nothing is
  selected until you press `j`/`k` or click a card: a question that arrives is never
  pre-selected, and when the selected question goes away (answered on Telegram,
  cancelled) the selection is cleared rather than moving to the next card, so `a`/`d`
  only ever answer a question you chose. An answer that no longer counts (409) leaves a
  notice naming the question until you dismiss it.
- **Chat** (`/app/chat`): the orchestrator conversation, Telegram and dashboard
  messages alike; "Load older" pages back.
- **New task** (`/app/tasks/new`): repository, title and description; start now, queue,
  or save as a draft.
- **Task detail** (`/app/tasks/<id>`): the task's runs with the worker behind each
  (role, runtime, account, branch), the newest run's activity, and its phase and status
  history.
- **Settings** (`/app/settings`): read-only: your login, accounts and their capacity,
  repositories, the build version.
- **Installable** (PWA): add it to the home screen or install it from the browser. The
  service worker caches the app shell only and never answers `/api` requests. There is
  no Web Push: Telegram is the notification channel.

The header badge says "live" while the event stream is connected; pages update without
a reload.

Build it (Node.js 22.12 or later; Node is needed only to build, not at runtime):

```bash
cd switchboard/web-ui
npm ci
npm run build    # type-checks, builds web-ui/dist, checks the service worker
```

The daemon serves `web-ui/dist` under `/app/` (`dashboard_dir` in `switchboard.yaml`
overrides the location). Without a build it still starts: `/` then shows the M1 inbox
(always at `/inbox`) and `/app/` is 404. After changing the API:
`uv run switchboard openapi --out web-ui/openapi.json`, then `npm run gen:api` in
`web-ui/` (the typed client is generated from it; `tests/test_openapi.py` and the Vitest
schema test fail while either is stale).

## Access

Tailscale only; there is no other login. Every request (API, dashboard, M1 pages) must
carry the `Tailscale-User-Login` header equal to `tailscale_login`; `tailscale serve`
adds it for you, anything else gets 403. `GET /api/me` returns the login the daemon
saw. State-changing requests from another site are rejected (same-origin check on
`Sec-Fetch-Site`/`Origin`), and so is the event stream. Expose the daemon only with
`tailscale serve`, never Funnel. The `auth` and `push` sections in
`config.example/switchboard.yaml` are unused leftovers kept commented out (no Google
sign-in, no Web Push).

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
`worktree_root`, `db_path` and the repo and account paths to local directories. Build
the dashboard once (`cd web-ui && npm ci && npm run build`), then open it through
`tailscale serve --bg 8700` (`https://<laptop>.<tailnet>.ts.net/app/`) so the login
header is added; a plain browser tab on `localhost:8700` gets 403.

To work on the UI with hot reload, run the daemon as above and, in `web-ui/`,
`VITE_DEV_LOGIN=<your tailscale_login> npm run dev`, then open
`http://localhost:5173/app/`. The Vite dev server proxies `/api` to the daemon on
`127.0.0.1:8700` (`SWITCHBOARD_URL` overrides) and adds `Tailscale-User-Login:
$VITE_DEV_LOGIN` itself, so only use it on your own machine.

The bash sandbox works on macOS (seatbelt) and Linux (bubblewrap, plus `socat`), and
sessions refuse to start when it is unavailable. Set `sandbox.enabled: false` only on a
machine where it is not available.

Configuration (`config.example/`):

| file | contents |
| --- | --- |
| `switchboard.yaml` | database, worktree root, Tailscale login, caps, stall minutes, models, bind socket or address, web base URL, Telegram chat id, orchestrator switch, model and account, worker user and wrapper, sandbox, optional `dashboard_dir` |
| `accounts.yaml` | Claude accounts: alias, provider, config directory (a logged-in `CLAUDE_CONFIG_DIR`), max concurrent runs |
| `repos.yaml` | repos cloned on this machine: alias, path, default branch, commands the agent may run without asking |

## Command line

```bash
switchboard serve --config DIR
switchboard task add --config DIR --repo app --title "..." [--body "..."] [--queue]
switchboard account enable <alias> --config DIR    # after re-logging in an account
switchboard doctor --config DIR [--env-file FILE] [--daemon-user USER] [--python PATH]
switchboard openapi [--out FILE]                   # the API schema for web-ui
```

`doctor` runs on the host, as root, and checks worker isolation: the Telegram token is
present, the dashboard is built (`index.html` and `sw.js` in `dashboard_dir`, else FAIL
with the `npm ci && npm run build` fix), the sandbox is on with safe settings, no shell or interpreter is excluded from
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
SWITCHBOARD_LIVE_CODEX_HOME=<throwaway copy of a logged-in CODEX_HOME> \
  uv run pytest tests/live/test_codex_live.py -m live -q -s   # real Codex; run once per Codex upgrade
```

`tests/fakes/` holds the scripted fake Codex app-server (a real subprocess speaking the
protocol) used by the Codex runtime tests and the M3a flow.

`tests/e2e/test_m1_flow.py`, `test_m2_flow.py` and `test_m3a_flow.py` (Codex runtime,
competing starts, restart recovery) drive the whole app and compare against
`tests/e2e/artifacts/m1_flow.e2e.json`, `m2_flow.e2e.json` and `m3a_flow.e2e.json`; set
`SWITCHBOARD_UPDATE_ARTIFACTS=1` to regenerate them after an intended change.

Dashboard tests (from `web-ui/`):

```bash
npx vitest run                     # components, live events, generated types
npx tsc --noEmit                   # or both at once: npm run check
npx playwright install chromium    # once
npm run e2e                        # build, then the browser flow against the real daemon
```

`npm run e2e` starts `tests/e2e/m2b_server.py` (the real app; fakes only for the agent
runtime and the orchestrator's model) and drives the dashboard in Chromium: the inbox,
a new task, the agent's live activity, a question answered from the keyboard, the idle
run under Ready to inspect, the chat, and queue reordering on a phone-sized screen. It
compares the transcript with `tests/e2e/artifacts/m2b_flow.e2e.json`
(`SWITCHBOARD_UPDATE_ARTIFACTS=1` rewrites it); screenshots land in
`web-ui/test-results/` and are not compared. Without Chromium the flow is skipped with
a message; with `CI` set, a missing Chromium fails the run instead.
`tests/test_deploy.py` checks the files in `deploy/` (and runs `shellcheck` on the
wrappers when it is installed).
