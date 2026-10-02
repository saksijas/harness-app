# Switchboard: phone-first agent orchestration (design)

Status: approved design (2026-09-30). M1 implemented on branch `switchboard-m1` (PR #1), M2 on `switchboard-m2`
(stacked); see "As built" at the end and the execution records for
[M1](../plans/2026-09-30-switchboard-m1-core-execution.md) and
[M2](../plans/2026-09-30-switchboard-m2-telegram-orchestrator-execution.md).
Supersedes the 2026-09-30 "phone-first agent workload" draft. Milestones M2b–M5 follow the
[roadmap (2026-10-01)](2026-10-01-switchboard-roadmap.md), which wins where the two differ.

Switchboard is a separate, small system. It borrows ideas from Harness (stored decisions that
block work, closed operator actions, core-owned state) but imports none of its code. Harness code
in this repository is reference material only and can be removed once Switchboard stands alone.

## Goal

I hand tasks to a pool of Claude and Codex agents running on a server and talk to one
orchestrator from my phone. The orchestrator dispatches work, relays what the agents need from
me, answers routine agent questions itself, and reports progress. Finished work arrives as a
reviewed pull request.

Success for v1: I can take a task from creation to an open, reviewed PR using only my phone
(Telegram plus the web pages), with Claude and Codex workers running in parallel.

### What I said (requirements)

- Tasks are handed over manually. Nothing starts because a ticket was assigned to me.
- A task can come from a Linear issue assigned to me (picked from a list), a pasted Linear ID or
  URL, or be created in the app and optionally linked to a Linear issue.
- Telegram is a two-way channel: agent questions arrive in full, and I answer by button or reply.
  I also hand over tasks and chat with the orchestrator there.
- I can follow up on finished work, steer a running agent, choose what an agent does next, and
  order the queue.
- Both Claude and Codex agents are available; tasks can go to either.
- Agents report to the orchestrator, and the orchestrator reports to me.
- The brainstorm → spec → build → review flow is a default recipe I can skip or steer.
- A native phone app may replace Telegram later.

### Decisions

| topic | decision |
| --- | --- |
| Stack | Python 3.13, uv, pytest, ruff; FastAPI + Jinja for the web pages |
| Host | Hetzner box on Tailscale; web UI only through `tailscale serve`, never Funnel |
| Chat channel | Telegram bot, long polling (no inbound webhook), one allowed chat id |
| Code location | new top-level `switchboard/` project with its own `pyproject.toml` |
| Orchestrator | a Claude agent (Agent SDK) that relays decisions; it may answer only routine questions |
| Repos | `repos.yaml` lists repos cloned on the host; each task targets one |

Non-goals for v1: automatic merge, multiple human users, automatic re-login of expired accounts,
automatic account rotation mid-run, a native app, separate worker processes.

Known trade-off: question text (including spec excerpts and code) passes through Telegram's
servers. Accepted for v1. Before relying on pooled subscription accounts, check that it fits the
providers' terms.

## Architecture

```text
 Telegram ─┐                                    ┌─ Claude worker (Agent SDK, own worktree)
 Web + API ┼─► Channels ─► ORCHESTRATOR agent ──┼─ Claude worker ...
 (later:   │               (Claude, Agent SDK,  ├─ Codex worker (app-server, own worktree)
  app)  ───┘               closed tool list)    └─ Codex worker ...
               │                 │ ▲                    │
               ▼                 ▼ │                    ▼
          ┌─────────────────────────────────────────────────┐
          │ Core (plain Python, no LLM): the only writer of  │
          │ state; enforces every rule below                 │
          │ SQLite: tasks, runs, questions, messages,        │
          │ accounts, events                                 │
          └─────────────────────────────────────────────────┘
```

One asyncio process. It hosts core, the channels, the orchestrator session and every worker
session. A restart ends in-flight turns; on boot, runs resume from stored state (see Failure
handling). If deploy interruptions become painful, workers can move into separate processes later
without changing the data model.

### Units

| unit | job | depends on |
| --- | --- | --- |
| `core.store` | SQLite schema, migrations, typed read and write functions | sqlite3 |
| `core.service` | every state transition and rule; emits events | store |
| `core.capacity` | account selection, global cap, queue pull | store |
| `core.worktrees` | create and release one git worktree and branch per task (`sb/<task_id>`); a task's runs share it | git |
| `runtimes.base` | `WorkerRuntime` interface and event types | none |
| `runtimes.claude` | Claude Agent SDK adapter | claude-agent-sdk |
| `runtimes.codex` | Codex `app-server` JSON-RPC adapter | codex binary |
| `orchestrator` | orchestrator session, prompt, tool definitions | core.service, runtime |
| `channels.telegram` | bot long polling, rendering, reply mapping | core.service |
| `channels.web` | JSON API plus server-rendered pages | core.service |
| `integrations.linear` | list assigned issues, fetch an issue, post comments | httpx |
| `integrations.github` | push branch, open PR via `gh` | gh CLI |
| `app` | wiring, config loading, startup recovery, supervision | all |

Each unit can be tested alone. Channels and the orchestrator never touch the store directly;
they call `core.service`.

## Data model

SQLite in WAL mode. Repos and accounts come from YAML and are mirrored into tables on startup.

| table | fields |
| --- | --- |
| `tasks` | id, title, body, repo, linear_id (nullable), parent_id (nullable), status, queue_pos, phase, default_runtime, created_at |
| `runs` | id, task_id, runtime, role, account, worktree, branch, session_id, status, last_activity_at, created_at |
| `questions` | id, run_id, kind, body_json, status, answer_json, answered_by, answered_via, answered_at, created_at |
| `messages` | id, direction, channel, text, question_id (nullable), external_id (nullable), created_at |
| `accounts` | alias, provider, config_dir, max_runs, cooldown_until, usable |
| `events` | id, at, subject_type, subject_id, kind, data_json (append-only) |

Enumerations:

- `tasks.status`: `draft`, `queued`, `active`, `done`, `cancelled`
- `tasks.phase`: `brainstorm`, `spec`, `build`, `review`, `done`
- `runs.runtime`: `claude`, `codex`; `runs.role`: `plan`, `build`, `review`
- `runs.status`: `starting`, `running`, `waiting`, `idle`, `done`, `failed`, `stopped`
- `questions.kind`: `permission`, `approval`, `decision`, `routine`, `failure`
- `questions.status`: `pending`, `answered`, `cancelled`
- `questions.answered_by`: `user`, `orchestrator`; `answered_via`: `telegram`, `web`, `api`, `orchestrator`
- `messages.direction`: `user_to_orch`, `orch_to_user`

### Question kinds and who may answer

| kind | raised by | answered by |
| --- | --- | --- |
| `permission` | a worker tool call that needs approval | me only |
| `approval` | a recipe gate (spec ready, PR ready) | me only |
| `decision` | a worker's AskUserQuestion (Claude) or `requestUserInput` (Codex) | me only |
| `routine` | a worker's `ask_orchestrator` tool | the orchestrator, or me if it escalates |
| `failure` | core (stall, auth error, crash, rate limit) | me only, with a closed action: `retry`, `requeue`, `stop` |

Core routes `permission`, `approval`, `decision` and `failure` questions to me verbatim. The
orchestrator can attach a one-line note but cannot alter, withhold or answer them; its
`answer_question` tool rejects every kind except `routine`.

### Core rules

1. **Answers are compare-and-set.** `UPDATE questions SET … WHERE id = ? AND status = 'pending'`.
   The first answer from any channel wins; a later one is told "already answered by X via Y".
2. **A waiting run has exactly one pending question** and resumes only when that question id is
   answered or cancelled.
3. **Capacity.** A run needs an account of the right provider that is `usable`, below `max_runs`
   (default 1) and past `cooldown_until`, plus a free slot under `max_concurrent_runs`. Otherwise
   its task stays `queued`.
4. **Queue.** When capacity frees, core starts the lowest `queue_pos` among `queued` tasks with the
   task's `default_runtime`. `draft` tasks never start on their own. If a run finishes and no task
   is queued, the orchestrator is woken to ask me what is next.
5. **Finished runs go `idle`.** The session and worktree are kept so a follow-up resumes the same
   conversation. Closing the task (`done` or `cancelled`) releases its worktrees. Branches are
   always kept.
6. **Phases are a recipe.** Core moves phases only through `advance_phase` and `skip_phase`
   calls, each logged as an event. Nothing enforces the order.
7. **Effects are core's.** Pushing branches, opening PRs and writing to Linear are done by core
   integrations, never by an agent's shell.
8. **Every transition writes an `events` row** in the same transaction as the state change.

## Workers

### `WorkerRuntime` interface

```python
class WorkerRuntime(Protocol):
    async def start(self, run: Run, prompt: str) -> None: ...
    async def resume(self, run: Run, prompt: str) -> None: ...  # reopen run.session_id, then send prompt
    async def send(self, run_id: str, text: str, mode: Literal["queue", "interrupt"]) -> None: ...
    async def interrupt(self, run_id: str) -> None: ...
    async def close(self, run_id: str) -> None: ...
```

Runtimes report back through a single callback into core:

- `session_started(run_id, session_id)`
- `message(run_id, text)`: assistant text, stored for context and the transcript tail
- `question(run_id, kind, body) -> Answer`: awaits core; core stores the question, marks the run
  `waiting`, routes it, and completes the await when the answer lands
- `turn_finished(run_id, summary)`: run goes `idle`
- `failed(run_id, error_kind, detail)`: `auth`, `rate_limit`, `crash`, `stalled`

### Claude adapter

- One `ClaudeSDKClient` per run, `cwd` = the run's worktree,
  `env = {"CLAUDE_CONFIG_DIR": account.config_dir}`, model from config.
- `can_use_tool` callback:
  - `AskUserQuestion` → `decision` question; the answer is returned as
    `PermissionResultAllow(updated_input=…)` carrying the selected answers.
  - Tools covered by the auto-allow policy (below) → allow without a question.
  - Anything else → `permission` question; allow or deny from the answer.
- An in-process MCP server gives the worker `ask_orchestrator(question)` → `routine` question.
- `send(mode="queue")` calls `query()` so the text is handled after the current turn;
  `mode="interrupt"` calls `interrupt()` then `query()`.

### Codex adapter

- One `codex app-server` child per run over stdio JSON-RPC, `CODEX_HOME` = account config dir,
  `cwd` = worktree. Uses `thread/start`, `thread/resume`, `turn/start`, `turn/interrupt`.
- Server requests map to questions: `item/commandExecution/requestApproval`,
  `item/fileChange/requestApproval` and `item/permissions/requestApproval` → `permission`;
  `item/tool/requestUserInput` → `decision`; `item/tool/call` for `ask_orchestrator` → `routine`.
- Sandbox `workspace-write` limited to the worktree; approval policy on-request.

### Auto-allow policy

Configured per repo in `repos.yaml`: file edits inside the worktree and a list of command prefixes
(for example `uv run pytest`, `npm test`, `git status`, `git diff`, `git commit`) run without
asking. `git push`, network installs outside the lockfile, and anything touching paths outside the
worktree always ask.

### Stall detection

If a run is `running` with no runtime event for `stall_minutes` (default 20), core raises a
`failure` question of type `stalled`.

## Orchestrator

A single long-lived Claude session (`ClaudeSDKClient`) with no file-writing or shell tools. It has
read-only `Read`, `Glob` and `Grep` over configured repos (to answer routine questions) and these
in-process MCP tools, each a thin call into `core.service`:

| tool | effect |
| --- | --- |
| `status()` | compact snapshot: queue, runs and their states, pending questions |
| `list_linear_assigned()` | Linear issues assigned to me |
| `create_task(title, body, repo, linear_id?, runtime?, queue?)` | new task, `draft` or `queued` |
| `link_linear(task_id, linear_id)` | attach a Linear issue |
| `reorder_queue(task_ids)` | set queue order |
| `start_run(task_id, runtime, role)` | start now if capacity allows, else queue |
| `send_to_run(run_id, text, mode)` | follow-up or steering |
| `interrupt_run(run_id)` / `stop_run(run_id)` | stop the current turn / end the run |
| `advance_phase(task_id)` / `skip_phase(task_id, to)` | move the recipe |
| `answer_question(question_id, text)` | `routine` kind only |
| `escalate_question(question_id, note)` | send a `routine` question to me |
| `reply_to_user(text)` | a message to me |
| `request_review(task_id)` | start a Codex review run |
| `propose_pr(task_id)` | core raises an `approval` question; core opens the PR only after I approve |

The orchestrator wakes for one event at a time, in order: my message, a new `routine` question,
a run finishing, a run failing, or the queue emptying. Each wake is a `query()` carrying the event
and the current `status()` snapshot. Everything it knows about the world comes from core, so its
session can be reset at any time (on repeated errors or on a size threshold) and re-seeded from a
snapshot without losing state.

Questions of kinds `permission`, `approval`, `decision` and `failure` go to me directly from core.
The orchestrator is told about them afterwards so its status stays accurate.

## Default recipe

1. **brainstorm/spec** (`plan` role, default Claude): explore, ask decisions, write a spec to
   `docs/specs/` in the worktree, then core raises an `approval` question with a link to the spec.
2. **build** (`build` role, default Claude): implement the approved spec on the task branch.
   Optionally the orchestrator splits a spec into child tasks (`parent_id`), each with its own run.
3. **review** (`review` role, default Codex, a different account from the builder): review the
   diff against the spec, commit small fixes, and finish with a verdict. A "ready" verdict raises an
   `approval` question ("open PR?"); on approval core pushes the branch and opens the PR.
4. **done**: task closed after the PR opens. Merge stays manual.

Any step can be skipped ("just build it", "skip review"), repeated, or steered.

## Channels

### Telegram

- Long polling via `getUpdates`; messages from any chat other than the configured chat id are
  ignored and logged.
- A question is sent as one message: context line (task, run, runtime), the question, options as
  inline buttons, and a "details" link to `/q/<id>`. The Telegram message id is stored in
  `messages.external_id`.
- A button press or a reply to a question message answers that question through core directly
  (no LLM). Free-text answers to option questions are accepted as "other".
- Any other text goes to the orchestrator as a `user_to_orch` message.
- Slash shortcuts that bypass the orchestrator: `/status`, `/inbox`, `/stop <run>`.
- Outgoing messages are rate-limited (at most one per second) and long text is truncated with a
  link to the web page.
- If Telegram is unreachable, sends are retried with backoff; the web inbox remains the source of
  truth.

### Web and JSON API

Served by FastAPI on `127.0.0.1:8700`, exposed only through `tailscale serve`. Requests must carry
the `Tailscale-User-Login` header matching the configured login.

- JSON API (the contract for a future app): `GET /api/inbox`, `GET /api/tasks`,
  `POST /api/tasks`, `GET /api/questions/{id}`, `POST /api/questions/{id}/answer`,
  `GET /api/runs/{id}`, `POST /api/runs/{id}/send`, `POST /api/runs/{id}/stop`,
  `POST /api/chat` (message to the orchestrator).
- Pages (server-rendered, no framework): `/` inbox and chat, `/q/<id>` question with context,
  `/run/<id>` transcript tail, diff summary, stop and retry, `/task/<id>` task with its runs and
  timeline.
- Phone actions are a closed list: answer, approve or reject, send, stop, retry, requeue, create
  task. No shell, no credential viewing.

## Linear

Linear is optional per task. The integration lists issues assigned to me, fetches one issue by ID
or URL, and (when linked) posts a comment at phase changes and with the PR link. It never changes
Linear state in v1 and never admits work on its own.

## Failure handling

| failure | behavior |
| --- | --- |
| Daemon restarts while a run is `waiting` | The question row survives and stays in the inbox. When it is answered, the run is resumed by `session_id` with a prompt restating the question and the answer. |
| Daemon restarts while a run is `running` | The turn is lost. On boot the run is resumed and sent "the previous turn was interrupted by a restart; continue". |
| Two answers for one question | Compare-and-set; the second is rejected with who answered first. |
| Agent never asks and never finishes | Stall detection raises a `failure` question. |
| Account login expired | Run fails with `auth`; account marked `usable = false`; `failure` question sent. |
| Rate limit | Account gets `cooldown_until`; run fails with `rate_limit`; `failure` question offers requeue. |
| Orchestrator errors | Event is retried once, then its session is reset and re-seeded; a warning goes to me. Direct questions keep flowing because core routes them. |
| Telegram down | Retries with backoff; web inbox is unaffected. |
| Linked Linear issue deleted or inaccessible | Task continues; the link is flagged in the task page. |

## Configuration

```text
switchboard/config/
  switchboard.yaml   # telegram chat id, tailscale login, caps, stall minutes, models
  accounts.yaml      # alias, provider, config_dir, max_runs
  repos.yaml         # alias, path, default branch, linear team, auto-allow commands
```

Secrets (Telegram bot token, Linear API key) come from environment variables, never from YAML.

## Testing

- Core: unit tests on a temporary SQLite database for every rule above, especially
  compare-and-set answers, capacity, queue pull and restart recovery.
- Runtimes: a `FakeRuntime` implements the interface and scripts events, so core, orchestrator
  tools and channels are tested without real agents. Real adapters get opt-in smoke tests
  (`-m live`) that run one small task against a scratch repo.
- Orchestrator: tools are tested as plain functions; the permission boundary (`answer_question`
  rejects non-routine kinds) is tested explicitly.
- Channels: Telegram rendering and update handling tested against recorded update payloads;
  the API tested with FastAPI's test client.

## Milestones

| # | scope | outcome |
| --- | --- | --- |
| M1 | Project scaffold, core (store, service, capacity, worktrees), `FakeRuntime`, Claude adapter, JSON API and web pages, CLI to create tasks | A task runs in a worktree; its questions are answered from the web; follow-ups work; restart recovery works |
| M2 | Telegram channel, orchestrator agent and tools, deployment on Hetzner (systemd unit, `tailscale serve`) | I use it from my phone end to end with Claude workers |
| M2b | Operator surface: responsive React + Vite + TypeScript PWA served by the daemon, one inbox (Needs you / Ready to inspect / Failures), live agent activity (server-sent events), task creation/detail, orchestrator chat, steering, settings. Tailscale only (no Google sign-in, no Web Push) | I watch and steer agents from a laptop or phone browser |
| M3 | Codex workers behind `WorkerRuntime`, editable personas (CRUD, seeded Planner/Builder/Reviewer/Stack Reviewer, snapshotted per run), role capabilities enforced in runtime policy, durable execution reservations, account login/health/usage-aware selection and switching | Claude and Codex workers with personas, no competing writers |
| M4 | Automatic delivery recipe: plan → build → validate → independent review on a frozen candidate SHA → corrections (max 3) → Core publishes the reviewed PR with receipts; routine questions; Linear optional | Task to reviewed PR without babysitting |
| M4b | Read-only review of an existing ordered PR stack (per-PR and cross-stack findings, stale on head change) | Stack review on demand |
| M5 | LangGraph library (MIT) as the workflow executor with a separate SQLite checkpointer; Core stays authoritative; replay-safe operation identities | Durable, versioned workflows without duplicate effects |

Each milestone gets its own implementation plan.

## As built (M1)

M1 follows this design with these refinements, decided during implementation. Details and reasons
are in the [M1 execution record](../plans/2026-09-30-switchboard-m1-core-execution.md).

- **Run statuses.** A failed run waits on its `failure` question (status `waiting`) until I choose
  retry, requeue or stop; stop and done are final, and late runtime events for them are ignored.
- **Unstartable tasks.** A task whose worktree cannot be created, or whose runtime has no configured
  account, returns to `draft` with a `task.start_failed` event instead of blocking the queue.
- **Queue ordering** accepts a partial list: listed tasks first, the rest keep their order.
- **Answers are validated** against the question kind (and a failure answer against the question's
  listed actions) before they are recorded; invalid answers get HTTP 422.
- **Runtime interface** gained `activity(run_id)`, called for every agent message, so stall
  detection measures real silence rather than time since the last text.
- **Parallel permission requests** from one run are asked one at a time.
- **Accounts.** Aliases removed from `accounts.yaml` become unusable; `switchboard account enable`
  re-enables an account after re-login.
- **Auto-allow policy** additionally never auto-allows `~` paths, anything under `.claude/` or
  `.git` (case-insensitive), or search patterns that are absolute or contain `..`.
- **Web.** All routes are asynchronous; state-changing requests from another origin are rejected
  (`Sec-Fetch-Site`, falling back to `Origin` vs `Host`).
- **Threat model.** Auto-allowed commands that run repo code, combined with auto-allowed edits,
  let an agent run arbitrary code as the daemon's user and reach the local API. M2 must isolate
  workers (separate OS user or the Claude Code bash sandbox) before deploying to Hetzner.
- **Testing** follows the repository's `AGENTS.md`: an end-to-end test drives the whole app and
  writes the deterministic artifact `switchboard/tests/e2e/artifacts/m1_flow.e2e.json`.

## M2 and M2b decisions (2026-09-30)

- **Worker isolation (M2): all three layers.** Agents and the orchestrator CLI run as a separate OS user
  (`sbworker`) through a sudo wrapper; worker Bash runs in the Claude Code sandbox with
  `autoAllowBashIfSandboxed` off, no unsandboxed escape and `failIfUnavailable`; the API listens on an
  owner-only Unix socket that `tailscale serve` proxies to (fallback: loopback port plus an nftables rule
  blocking the worker user). `switchboard doctor` verifies the isolation on the host.
- **Telegram (M2)** is the fast channel: questions with buttons, replies, `/status` `/inbox` `/stop`, and
  free text to the orchestrator. Only my chat id is accepted; plain text only; at most one message per second.
- **Orchestrator (M2)** tools: status, create_task, reorder_queue, start_run, send_to_run, interrupt_run,
  stop_run, close_task, reply_to_user. No answer_question until routine questions exist (M3).
- **Dashboard (M2b)**, a separate milestone after M2 (access and push points below were changed on
  2026-10-01: Tailscale only, no Google sign-in, no Web Push — see the roadmap):
  - React + Vite + TypeScript with an API client generated from the OpenAPI schema; Vitest and Playwright
    tests; built to static files served by the daemon (same origin, no Node at runtime).
  - Responsive for laptop (multi-pane: queue, live run activity, questions, orchestrator chat) and phone;
    installable PWA; optional Web Push as another notification channel next to Telegram.
  - Access: Tailscale only **and** Sign in with Google restricted to an allowlist of my 2–3 email
    addresses (verified email required, server-side session cookie). Never public.

## As built (M2)

M2 follows the M2 decisions above with these refinements (details in the
[M2 execution record](../plans/2026-09-30-switchboard-m2-telegram-orchestrator-execution.md)):

- **Telegram** serves only the private chat with the bot, from me; every question reaches
  the phone (re-sent after restarts, re-sent without buttons if Telegram rejects them).
- **The orchestrator cannot act behind my questions:** no send, interrupt, stop or close
  on a run with a pending question. My messages are durable across restarts and outages
  (replayed once with a retry note).
- **Isolation on the host** adds immutable `.git/config` and `.git/hooks`, 2750 clone roots,
  pinned `GIT_DIR`/`GIT_COMMON_DIR` with a refusal on a planted `commondir`, a worker
  `umask 0007`, and a sandbox read block on the accounts' config directories (to be
  verified on the host).
- **`switchboard doctor`** proves isolation with root-controlled, euid-checked probes and
  never reports a pass for a probe that did not run.

## As built (M2b)

M2b follows the 2026-10-01 changes above (details in the
[M2b execution record](../plans/2026-10-01-switchboard-m2b-dashboard-execution.md)):

- **Access is Tailscale only.** Every route needs the `Tailscale-User-Login` header plus
  the same-origin check; there is no Google sign-in and no Web Push. The already-built
  `auth`/`push` settings and the `sessions`/`push_subscriptions` tables stay, unused.
- **The dashboard** (React + Vite + TypeScript PWA under `/app/`, served by the daemon)
  has one inbox (Needs you / Ready to inspect / Failures) beside the queue and drafts,
  run detail with live activity, files changed and steering, keyboard-driven questions,
  orchestrator chat, task creation and detail, and a read-only settings page. `/` opens
  it when a build exists; the M1 pages stay (`/inbox`).
- **Live updates** come from a server-sent event stream of `events` rows (resume by id,
  at most 8 streams, `reset` when too far behind). Tool calls are stored as bounded,
  redacted `run.tool` / `orchestrator.tool` events; answering a question records the
  run's `run.status` back to running.
- **The daemon publishes no API docs**; the OpenAPI schema is exported offline into
  `web-ui/openapi.json`, from which the client types are generated.

## As built (M3a)

M3a is the runtime foundation (details in the
[M3a execution record](../plans/2026-10-01-switchboard-m3a-runtime-foundation-execution.md)):

- **Runtime-neutral start.** `RunSpec` (`runtimes/base.py`) carries `run_id`, `cwd`,
  `config_dir` (a `CLAUDE_CONFIG_DIR` or `CODEX_HOME`), `model`, `session_id` (Claude
  session or Codex thread id), `auto_allow_commands`, `git_dir`, `runtime`, `effort`, and
  the persona fields `instructions`, `skills`, `plugins` and `capability` (filled from
  `Run.role` for now; M3b maps personas onto them). The default model is resolved per
  runtime (`Settings.default_model`: `claude_model` or `codex_model`).
- **Versioned schema.** `store.SCHEMA` is the frozen baseline; changes are entries in
  `core/migrations.py` on `PRAGMA user_version`, each in one `BEGIN IMMEDIATE`
  transaction; a newer database raises `SchemaTooNew`.
- **One writer per workspace.** The `reservations` table (migration 1; partial unique
  index on `task_id WHERE released_at IS NULL`) is claimed with
  `Core.claim_workspace` before any worktree or process exists, bound to the run by
  `create_run(bind_reservation=True)`, released with `release_workspace`, and reconciled
  at startup (`reconcile_reservations`). A refused start raises `WorkspaceBusy` (API
  409, orchestrator tool error, queue pump skip); a runtime that is not registered raises
  `RuntimeUnavailable` before any claim (API 409, tool error). Rows are journaled (`released_at`,
  `release_reason`) and as `reservation.*` task events, never deleted. `failed` and
  `idle` runs keep the claim; `done`/`stopped` runs and closed tasks release it.
- **Codex runtime** (`runtimes/codex.py`, `CodexRuntime`) over `codex_rpc.CodexConnection`
  (`codex app-server --listen stdio://`, process-group kill, EOF or garbage fails the run
  with `crash`, unknown server requests get a JSON-RPC error). Normalization:
  `item/started` -> tool-use activity (`commandExecution` as Bash, `fileChange` as Edit,
  `mcpToolCall`, `webSearch`); agent message items -> `message`; `turn/completed` ->
  `turn_finished` or `failed`; `item/commandExecution/requestApproval` -> always a
  permission question titled "Run OUTSIDE the Codex sandbox (network on, writes beyond
  the worktree)" (a command approval is a sandbox escape; `auto_allow_commands` is
  Claude-only; `writeStdin` likewise); `item/fileChange/requestApproval` -> auto-allowed
  only when every path is inside the worktree (paths remembered from `item/started`
  because the approval carries none; `move_path` checked; `grantRoot` always asked),
  else a permission question; a denial's message becomes a run note (the response has
  no message field); `serverRequest/resolved` cancels the pending question (run back to
  running); stop answers a pending approval with `cancel`; `item/tool/requestUserInput`
  -> decision question; network approvals and `item/permissions/requestApproval` always
  declined. Settings: approval policy `on-request`, thread sandbox `workspace-write`,
  per-turn writable roots (worktree and the repo `.git`), `networkAccess: false`,
  `excludeSlashTmp` and `excludeTmpdirEnvVar`; the run's `TMPDIR` is
  `<worktree>/.switchboard/tmp` (excluded from git via the repo's `info/exclude`).
- **Settings.** `codex_model`, `codex_cli` (laptop), `codex_worker_cli` and
  `codex_worker_user` (server; the latter must differ from `worker_user`).
  `runtimes/env.py` builds the worker env: Codex from an allowlist plus `CODEX_HOME`,
  Claude from a blocklist; both use one scrub tuple (daemon secrets; `GH_*` joins in M3c).
- **Codex has its own OS user.** `sbcodex` (group `sbwork` only); account dirs are 0700 to
  their runtime's user, `/srv/switchboard/accounts` becomes `root:root 0711`. Deploy files:
  `deploy/codex-worker` (pins `app-server --listen stdio://`, validates `CODEX_HOME` as
  `/srv/switchboard/accounts/codex-<alias>` owned by `sbcodex` and an optional `TMPDIR` as
  `/srv/switchboard/worktrees/<repo>/<task>/.switchboard/tmp`), `deploy/codex-worker-cli`
  (the sudo hop), a second sudoers rule (`env_keep` `CODEX_HOME PWD TMPDIR`). Doctor
  checks: `codex worker cli`, `codex worker pinned`, `codex worker user`, `codex homes`
  (owner, 0700 and the wrapper's naming), `accounts dir` (`root:root 0711`), `codex binary`, `sbcodex database`/state/api
  probes, `<user> cannot read <alias>` in both directions, and in laptop mode `codex read
  isolation` (FAIL, accepted risk).
- **Decisions:** reservations are per task and journaled, never deleted; claim before
  capacity (a start of an active task is `WorkspaceBusy`, not a silent re-queue); queued
  vs interrupt follow-ups map to "next turn after completion" vs `turn/interrupt`
  (Codex has no `turn/steer` in the stable set); orchestrator tools accept `codex` when the
  runtime is registered. In M3a only the API and the orchestrator start Codex tasks; the
  dashboard's runtime picker arrives with M3b.
