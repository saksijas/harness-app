# Switchboard M2: execution record

Companion to the [M2 plan](2026-09-30-switchboard-m2-telegram-orchestrator.md) and the
[design spec](../specs/2026-09-30-phone-first-agent-workload-design.md) ("M2 and M2b
decisions"). The plan says what was intended; this record says what was built, where it
deviates and why, what the reviews found, and what is still open. Keep it up to date when
M2 code changes.

- Branch: `switchboard-m2`, stacked on `switchboard-m1` (base `00d46ff`).
- Method: subagent-driven development, as in M1. A pre-flight scan executed every code
  block of the plan in a scratch copy (all 14 checkpoints matched). Each task was
  implemented by a fresh agent (failure modes first, tests before code, per `AGENTS.md`),
  reviewed for spec compliance and quality (security-sensitive tasks on the most capable
  reviewer), and fixed in review loops; the whole branch then got a final review and one
  fix wave.
- Result: 472 tests passing, 2 skipped (shellcheck, not installed locally — run manually
  via `uvx shellcheck`, clean), 1 live test deselected; `ruff check` clean; deterministic
  end-to-end artifacts `tests/e2e/artifacts/m1_flow.e2e.json` and `m2_flow.e2e.json`.
- Not done (no host access): deploying to Hetzner. M2 ships the deployment files, the
  deploy README and its on-host checklist, and `switchboard doctor`.

## What shipped

| task | scope | review outcome |
| --- | --- | --- |
| 1 | config (Telegram, orchestrator, socket, worker user, sandbox), httpx runtime dep | clean |
| 2 | core messages, `kv` bookkeeping, `record_event` | clean |
| 3 | Telegram Bot API client | clean |
| 4 | question rendering, buttons, status snapshot | 1 fix round (bounded `/status`, malformed bodies) |
| 5 | Telegram outgoing: outbox, 1 msg/s, retries | clean |
| 6 | Telegram incoming: buttons, replies, commands, offset, redelivery | 1 fix round (private-chat sender gate) |
| 7 | worker isolation: `worker_cli`, bash sandbox, token scrub, git hooks | clean (first attempt stalled, re-run) |
| 8 | orchestrator tools and permission boundary | 1 fix round (send/interrupt behind my questions) |
| 9 | orchestrator wake loop and session lifecycle | 1 fix round (message durability, degraded mode, coalescing) |
| 10 | `ClaudeBrain` and system prompt | clean |
| 11 | app wiring, owner-only Unix socket, `/api/chat` | clean |
| 12 | `switchboard doctor` | 1 fix round (isolated probe interpreter, euid check) |
| 13 | M2 end-to-end test and artifact | clean |
| 14 | deployment files and docs | 3 fix rounds (umask, `.git` immutability, `commondir`, `.git` rename) |
| final | whole-branch review | 1 fix wave (4 Important + 4 minors) |

## Decisions that deviate from or extend the plan

Each entry: what was decided, why, and the cost if wrong.

### Planner and pre-flight

- **The orchestrator's read tools stay behind the policy.** Listing Read/Glob/Grep in
  `allowed_tools` would have the SDK approve them before `can_use_tool` runs; they are
  exposed through `tools=` instead and gated by the repo path check.
- **The orchestrator CLI runs as the worker user too** (through `worker_cli`, cwd
  `worktree_root/_orchestrator`), because the account config dirs are owned by `sbworker`.
- **`switchboard doctor` runs as root** and calls `worker_cli --version` as the daemon user.
- **Sandbox hardening beyond the SDK type:** `failIfUnavailable: true` (a missing bubblewrap
  must not silently disable the sandbox) and `filesystem.allowWrite` on the repo's `.git`
  with `hooks/` and `config` denied, so worktree commits work. All keys were confirmed in
  the bundled CLI 2.1.285.
- **Worktrees live in `/srv/switchboard/worktrees`**, outside the 0700 state directory.
  Environment variables cross sudo through `env_keep` in sudoers.
- **Pre-flight rulings:** messages and `kv` writes are records, not state transitions, so
  they write no events; a retried wake starts with "may have partly run; check the
  snapshot"; no duplicated helpers (one `Buttons`, one `isolation_options`, one
  `utf16_len`/`truncate` in `switchboard/text.py`); orchestrator tools turn every
  exception into an error result.

### Telegram

- **Only my private chat is served.** A message or button press counts only when the chat
  is private, its id is `telegram_chat_id` and the sender is me. Groups are ignored; any
  member could otherwise press Allow.
- **The phone always gets every question.** Undelivered questions and orchestrator replies
  are re-sent at startup; a question whose buttons Telegram rejects is re-sent without
  them; button presses always get an answer (no spinning button); error logs never carry
  my text.
- **`/status` is bounded** (lists capped with exact totals), and malformed agent questions
  render as "answer on the web page" instead of crashing the notifier.

### Orchestrator

- **It can never act behind my questions.** `send_to_run`, `interrupt_run`, `stop_run` and
  `close_task` refuse while a run has a pending question or has failed. I keep `/stop` and
  the web.
- **Inputs are bounded** (title 200, body and texts 32 000 characters).
- **Durable messages.** Each user message carries its row id; a kv marker records the last
  one fully handled; `recover()` replays newer ones once (with the retry note). Messages
  dropped during an outage are kept and replayed on recovery or after a restart.
- **Degraded mode:** one "unavailable" note instead of warnings per event, a single short
  attempt per event while degraded, and a "recovered" note.
- **Informational events are coalesced** into one wake; my messages go first, in order.
- **Stuck sessions are cleaned up:** `close()` interrupts, disconnects, and kills the CLI
  if needed. Its session loads no settings files (`setting_sources=[]`), so a planted
  `.claude/settings.json` cannot widen what it may do.

### Isolation and deployment

- **Daemon git calls cannot be hijacked.** Every call passes
  `-c core.hooksPath=/dev/null -c core.fsmonitor=false`, pins `GIT_DIR`/`GIT_COMMON_DIR`,
  sets `GIT_CONFIG_NOSYSTEM=1`, uses `--no-track`, and refuses to run while a planted
  `.git/commondir` exists. Tests plant hooks, fsmonitor, a `commondir` with a filter
  driver and a system filter, and assert none of them runs.
- **Repo layout:** the repos directory and each clone root are 2750 (workers cannot rename
  `.git`); only `.git` is group-writable; `.git/config` and `.git/hooks` are made immutable
  with `chattr +i`. Verified in a Linux container following the README step by step.
- **`claude-worker` sets `umask 0007`** before `exec`, otherwise sudo's umask makes
  worker-created directories undeletable and tasks could not be closed.
- **The API socket is owner-only:** 0600 inside a 0700 directory owned by the daemon; a
  stale socket is replaced; a live one (a second daemon) is refused before the database
  is touched.
- **`switchboard doctor` cannot report a false pass:** each probe runs first as root (the
  control) and then as the worker; only an explicit denial from a probe that demonstrably
  ran as the worker (euid checked) passes. The probe interpreter runs isolated (`-I`,
  cwd `/`). Doctor also checks sandbox exclusions, repo permissions and immutability, the
  SDK attribute the kill helper relies on, `--python` ownership and the worker read block.
- **The bot token never reaches agents:** popped from the environment at startup, blanked
  in the CLI env, dropped by sudo's `env_reset`, and the `httpx` loggers stay at WARNING.
- **Worker sandbox blocks reading the accounts' config dirs** (`denyRead`), so commands an
  agent runs cannot read OAuth credentials or session transcripts.

## Open issues

### Must verify on the host before relying on it

- **Worker read block vs. Bash startup** (checklist item 10 in the deploy README). The CLI
  sources a shell snapshot stored inside the config directory. If the whole-directory
  `denyRead` breaks every sandboxed Bash command, narrow it to `.credentials.json`,
  `projects/` and the other accounts' directories.
- **`tailscale serve` to a Unix socket:** the CLI syntax is unverified (Tailscale restricts
  socket targets to root). Fallback: `127.0.0.1:8700` plus the nftables `drop` rule for the
  worker user.
- **`sandbox.filesystem.allowWrite` for `.git`:** if worktree commits fail, use the
  documented `excluded_commands: [git]` fallback.
- **SIGKILL under sudo** reaches sudo, not the CLI; `KillMode=control-group` cleans up on
  service stop.

### Should fix soon

- `switchboard doctor` reports the sandbox check as PASS when no accounts are configured
  (harmless: nothing can run without accounts).

### Accepted risks

- A worker can write the repo's `.git` objects and refs (integrity, not code execution as
  the daemon); documented in the deploy README.
- One worker OS user for every account: the CLI itself (not sandboxed Bash) can read every
  account's credentials. Per-account users come with the M3 account pool.
- Replays are at-least-once: a restart right after recovery can replay a newer message
  once (it carries the retry note).
- Orchestrator replies sent without Telegram are only stored until the M2b dashboard.

### Can wait

Collected from the task reviews; none blocks merge (triaged by the final review):
config models ignore unknown keys; `message_by_external_id` assumes one chat; the httpx
logger suppression is global; option counts above Telegram's keyboard limit; `/stop` may
say "could not stop" after the run was already marked stopped; callback-answer length
counts code points; error replies from the brain lose some diagnostics; the socket file
is not removed on clean shutdown (systemd removes the runtime directory); the excluded
command list is finite; doctor checks modes and ownership of the clone root and its
parent only.

## Verification

```bash
cd switchboard
uv run pytest -q          # 472 passed, 2 skipped, 1 deselected
uv run ruff check .
uvx shellcheck deploy/worker-cli deploy/claude-worker
```

On the host: the deploy README's section 11 checklist, starting with
`switchboard doctor`.
