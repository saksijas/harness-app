# Switchboard M3a: execution record

Companion to the [M3a plan](2026-10-01-switchboard-m3a-runtime-foundation.md), the
[design spec](../specs/2026-09-30-phone-first-agent-workload-design.md) ("As built (M3a)")
and the [roadmap](../specs/2026-10-01-switchboard-roadmap.md). The plan says what was
intended; this record says what was built, where it deviates and why, what the reviews
found, and what is still open. Keep it up to date when M3a code changes.

- Branch: `switchboard-m3`, off `main` (`3cba952`). Plan commits `bd3ff9f`, `f2db98f`
  (the second revises the plan so Codex runs as its own OS user); first code commit
  `bd34270`, last `0a34c34`. M3b plan commit `3778f70` sits in the range (docs only).
- Method: subagent-driven development, as in M1 to M2b. Each task was implemented by a
  fresh agent (failure modes first, tests before code, per `AGENTS.md`; E2E as the
  primary mechanism), then reviewed, then fixed in review loops. Implementers and
  reviewers ran on Sonnet because the Opus subagents stalled on the account that day
  (2026-10-02). Nothing was deleted at any point (standing user instruction).
- Result before Task 11's docs: 774 pytest passed, 4 skipped (shellcheck, live Codex
  prerequisites), 3 deselected (live); `ruff check` clean; deterministic artifact
  `tests/e2e/artifacts/m3a_flow.e2e.json` (byte-identical across two regenerations, sha1
  `2c6b5e773e33b860c1f2fd59cf399036e55aa9f1`); `m1_flow.e2e.json` was re-recorded in Task
  4 (task events now include `reservation.*`). 12 files were already unformatted before
  M3a and are untouched.
- Live test: first run by the controller against codex-cli 0.159.3 during the final fix
  wave: `test_turn_write_inside_deny_outside_and_resume` FAILED (Codex wrote
  `<pytest tmp>/outside.txt` under `$TMPDIR` although every approval was declined: the
  `workspaceWrite` policy leaves `/tmp` and `$TMPDIR` writable by default; fixed in
  `65dade3`), and `test_files_outside_the_worktree_are_readable_by_sandboxed_commands`
  printed `readable = True` (the documented laptop-mode read risk). Re-run after
  `65dade3` (2026-10-02, codex-cli 0.159.3, throwaway `CODEX_HOME` holding only a copied
  `auth.json`): 2 passed, `readable = True` (laptop-mode claim in the deploy README stands).
  Command, from `switchboard/`:
  `SWITCHBOARD_LIVE_CODEX_HOME=/path/to/throwaway-codex-home uv run pytest tests/live/test_codex_live.py -m live -q -s`
  (optional `SWITCHBOARD_LIVE_CODEX_BIN`, `SWITCHBOARD_LIVE_CODEX_MODEL`). Expect 2
  passed; record the printed `readable = ...` line and the `codex-cli` version here.
  If `readable` is False, weaken the deploy README's laptop-mode claim to "not
  readable"; a field-name mismatch means fixing `codex.py` and the fake together.
- Final review: done (Opus, read-only, range `3cba952..2fad938`): "Ready to PR: with
  fixes". One critical (C1), three important (I1 to I3), eight minors (M1 to M8). The
  single fix wave (below, "Final review and fix wave") fixed C1, I1, I3, M1, M3, M4 and M7
  plus a live-test finding (item 8); the rest are open items.

## What shipped

Commits (`git log --oneline 3cba952..0a34c34`):

| task | commits | scope | review outcome |
| --- | --- | --- | --- |
| plan | `bd3ff9f`, `f2db98f` | plan; revised for the `sbcodex` user | controller ruling |
| 1 | `bd34270` | versioned migrations on `PRAGMA user_version` (`core/migrations.py`) | clean |
| 2 | `eba8434` | runtime-neutral `RunSpec`; default model per runtime (`codex_model`) | clean |
| 3 | `d3e02c5`, `5f5fe96` | durable per-task workspace reservations in Core | 1 fix round (reconcile adopted a failed run over a running one; closed-task release untested; unique index unpinned; task close released while a run was live) |
| 4 | `96fd94a` | claim before any runtime start; `WorkspaceBusy` in API, tools, pump; startup reconcile | clean |
| 5 | `0e33563`, `523e151` | Codex app-server JSON-RPC client (`codex_rpc.py`) and scripted fake | 1 fix round (process-group kill, unserializable replies, close from the notifier or concurrently, params validation, crash and unknown-id tests) |
| 6 | `79cd213`, `8e853bd` | `CodexRuntime`: normalization, approvals, queued and interrupt follow-ups | 1 fix round (see findings: two HIGH) |
| 7 | `d250e03` | Codex wiring: shared env scrub (`runtimes/env.py`), `codex_*` settings, orchestrator accepts `codex` | clean |
| 8 | `6fa716f`, `48d1a49` | `codex-worker` and `codex-worker-cli`, sudoers rule, doctor checks | 1 fix round (`CODEX_HOME` unvalidated; `sbcodex` not probed) |
| 9 | `e290d5f` | opt-in live Codex test (`-m live`) | controller review; live run pending |
| 10 | `0a34c34` | M3a E2E and artifact | approve, 4/4 runs |
| 11 | this commit | README, deploy README, config example, spec "As built (M3a)", this record | final review pending |

## Final review and fix wave

Controller rulings (binding for the wave):

1. **C1 (critical, security)**: a Codex `item/commandExecution/requestApproval` is a
   sandbox escape (the command would run outside `workspace-write`, network on, writes
   beyond the worktree). It is never auto-accepted any more: every one is a permission
   question titled "Run OUTSIDE the Codex sandbox (network on, writes beyond the
   worktree): <command>". `auto_allow_commands` no longer affects Codex: no code path in
   `runtimes/codex.py` consults it for commands (pinned by a test that fails if the Bash
   auto-allow policy is called). `unwrap_shell`/`SHELLS` are marked UNUSED (kept, never
   deleted), so the deferred Task 6 minor "bare `bash` resolves via `PATH`" is moot.
   Network approvals stay always declined; file-change approvals keep worktree-contained
   auto-allow.
2. **I1**: `serverRequest/resolved {threadId, requestId}` is handled. `CodexConnection`
   maps each server request id to its serving task and cancels it with
   `REQUEST_WITHDRAWN` (`runtimes/base.py`); `RunManager.question` then cancels the
   pending question through Core and moves the run from `waiting` back to `running`
   (`Core.cancel_question(..., resume_run=True)`, one transaction with its events). No
   reply goes to the resolved id. Done differently from the review's sketch: the
   cancellation does not take the "run closed" path (`_ask` returning None would send a
   `cancel` reply Codex no longer waits for), and only this tagged cancellation withdraws
   the question; any other cancellation (daemon shutdown, a dying session) leaves it
   pending, so the M2 restart path (restate on answer) keeps working (the M2 E2E pins it).
3. **I3**: docs fixed (deploy README "Codex isolation", checklist 12, "Updating";
   README "Runtimes"; spec "As built (M3a)"), and the 409 claim made true: `POST
   /api/tasks` with `start` and the M1 `/new` page map `WorkspaceBusy` (and
   `RuntimeUnavailable`) to 409 with the reason. Stop answers a pending approval with
   `cancel` (docs said `decline`). Checklist 12 now starts the Codex task through the API
   or the orchestrator and asks for an approval that is actually asked.
4. **M1**: doctor `codex homes` also checks the wrapper's naming (no `..`; after
   realpath, `codex-<alias>` directly under `/srv/switchboard/accounts`); new `accounts
   dir` check requires `root:root 0711`. Both fail with a `fix:` line. "Updating" tells
   M2 hosts to fix the accounts dir.
5. **M3**: an approval `kind` other than `command` (`writeStdin`) is asked, with its own
   title; moot for auto-accept after C1 but pinned by a test.
6. **M4**: the codex-cli 0.159.3 schema's `CommandExecutionRequestApprovalResponse` and
   `FileChangeRequestApprovalResponse` carry only `decision` (no message), so the
   operator's deny message is posted as a run note: `[switchboard] operator declined:
   <message>`.
7. **M7**: `RunManager.start_task` raises `RuntimeUnavailable` for an unregistered runtime
   before any claim, worktree or run row (was a `KeyError` after the run existed); API
   409, orchestrator tool error.
8. **Live finding** (added by the controller during the wave): every turn sends
   `excludeSlashTmp: true` and `excludeTmpdirEnvVar: true`; each run gets a private
   `TMPDIR`, `<worktree>/.switchboard/tmp` (created at session open, inside the writable
   roots; `/.switchboard/` appended once to the repo's `.git/info/exclude`, the common
   dir's, which M3b's artifacts dir reuses). Worker-planted symlinks (`.switchboard`,
   `.git/info`, `info/exclude`) are refused rather than followed by the daemon. `TMP` and
   `TEMP` are not in the Codex env allowlist and stay out. On the server, sudoers keeps
   `TMPDIR` and `codex-worker` accepts it only as
   `/srv/switchboard/worktrees/<repo>/<task>/.switchboard/tmp` (else exit 64), without
   which sudo's `env_reset` would drop it.

Fix-wave commits (all on `switchboard-m3`, after `8f0d406`):

| commit | scope |
| --- | --- |
| `a8b5ea2` | C1, M3, M4: never auto-accept Codex command approvals; deny message as a note |
| `7dd4b2d` | I1: `serverRequest/resolved` withdraws the pending question |
| `65dade3` | item 8: `/tmp` and `$TMPDIR` excluded, private per-run `TMPDIR` |
| `66cef4f` | I3 (code), M7: refused starts are 409 / tool errors |
| `55e8270` | M1: doctor `codex homes` naming and `accounts dir` |
| this commit | I3 docs, this record |

Artifact: `tests/e2e/artifacts/m3a_flow.e2e.json` was re-recorded three times in the
wave (byte-identical on a second run each time). Step 1: `cmd_auto_allowed` is renamed
`cmd_listed_in_auto_allow` and is now asked (two permission questions, both titled "Run
OUTSIDE the Codex sandbox ..."; the operator allows `uv run pytest -q` and denies `curl`
with a message, recorded as `deny_notes`; `run_events` gains the extra
waiting/running/message rows); `sandbox_policy` gains `excludeSlashTmp` and
`excludeTmpdirEnvVar` (true), plus `child_tmpdir: .switchboard/tmp` and
`switchboard_dir_excluded: true`. New step "1b interrupt during an approval": the old
question ends `cancelled`, no late reply to the resolved request, the next approval (`git
push`) is asked and answered, the run returns to idle. Steps 2 to 6 are unchanged.

Open items after the wave (not fixed, as ruled):

- I2: the live re-run after `65dade3` passed (2026-10-02). Still not seen live: the real
  shape of a command escalation request and of `serverRequest/resolved` (the live test
  never triggers either); checklist item 12 on the server covers the first.
- M2: Codex touches the DB on every notification (token deltas); throttle it.
- M5: an account's own `CODEX_HOME/config.toml` (MCP servers, `notify`, profiles) applies
  to worker threads; account homes must be dedicated (operator-owned).
- M6: `ruff format --check` is not clean: 10 pre-existing files (was 11;
  `web/pages.py` was formatted because the wave changed it).
- M8: Codex `requestUserInput` answers are keyed by question text.
- The deferred minors triaged "can-wait" in the final review (below).

## Decisions as built

Taken in the plan (not fixed by the brief); all implemented as written unless noted.

1. **Reservations are journaled, never deleted**: `released_at` and `release_reason` plus a
   partial unique index (`released_at IS NULL`) make the claim atomic in SQLite and keep
   history. Granularity is per task (one workspace per task), not per run.
2. **`failed` and `idle` runs keep the reservation**; only `done`/`stopped` runs and closed
   tasks release it. Task 3's fix added a backstop: `Core.set_task_status` keeps the hold
   while the bound run is starting, running or waiting.
3. **Claim first, then capacity**: a start of an already-active task is `WorkspaceBusy`
   instead of silently re-queuing it (an M2 latent bug).
4. **Migrations are single statements keyed on `PRAGMA user_version`**, each in its own
   `BEGIN IMMEDIATE` with the version bump; `SCHEMA` stays the frozen baseline; a newer
   database is refused (`SchemaTooNew`).
5. **Codex env is an allowlist** (`PATH HOME LANG LC_ALL LC_CTYPE TERM TMPDIR TZ` plus
   `CODEX_HOME`); Claude's stays a blocklist. Both read one scrub tuple.
6. **Codex sandbox is set per turn** (writable roots: worktree and the repo `.git`),
   `networkAccess: false`, approvals `on-request`. Sandbox-widening requests are always
   declined, never asked.
7. **`item/fileChange/requestApproval` carries no paths**, so the runtime remembers
   `fileChange` items from `item/started`; an unknown item, an empty change list or a
   `grantRoot` always goes to the operator.
8. **`bash -lc "<cmd>"` approvals are unwrapped** (exactly that shape) before the
   auto-allow check. Review tightened it: only bare `bash`/`sh`/`zsh` and the `/bin` and
   `/usr/bin` spellings unwrap. Superseded by the final review (C1): Codex command
   approvals are never auto-accepted, so the unwrap is UNUSED.
9. **Codex has its own OS user** (`sbcodex`, group `sbwork` only). Ownership, not groups,
   separates credentials; `/srv/switchboard/accounts` becomes `root:root 0711`. Doctor
   probes both directions. `codex-worker` pins the argument vector to
   `app-server --listen stdio://` (plus a lone `--version`), so `login` waits for M3c.
10. **Queued vs interrupt follow-ups** map to "next turn after completion without an
    intermediate idle" vs `turn/interrupt` plus queue-front (no `turn/steer` in the
    stable set).
11. **`RunSpec.capability` is filled from `Run.role`** for now; `claude_model` stays.
12. **Orchestrator tools accept `codex`** when the runtime is registered;
    `RunManager.unavailable_reason` decides availability.

Rulings during execution:

- **Network approvals are always declined**, never asked (Task 6 review): a
  `networkApprovalContext` on a command approval returns `decline` and the operator sees
  a note, like permission widening.
- **A non-JSON line from the app-server kills the connection** (kept by design: the
  run fails with `crash`).
- **Codex runs as `sbcodex`** (controller ruling before Task 1): plan revised in
  `f2db98f`; the E2E is unchanged because its fake needs no OS users.

## Deviations from the plan

- Task 4: `failed()` raises a failure question, which moves the run to `waiting`, so the
  plan's `status == "failed"` assertions became assertions on the pending failure
  question's `error_kind` (`crash`). `m1_flow.e2e.json` was re-recorded.
- Task 8: the plan's `CrossRunner` fixtures would have failed (the default fake answers
  sudo probes with euid 1001, the codex probe needs 1002); `CrossRunner` answers with
  the right uid. Added a doctor check that the hop script targets `codex_worker_user`.
  The "token" probe for `sbcodex` was read as the api socket/port probe. `shellcheck` and
  `visudo` were not available on the Mac, so the wrapper scripts were not run through
  them (the shellcheck test skips): run `visudo -cf deploy/sudoers` on the host.
- Task 10: no "task closed" release step in the E2E: `close_task` stops runs first, so
  the reason is "run stopped" and no reservation remains to release. A real run id leaked
  into the first artifact draft; it is aliased to `r3`.
- Several implementers briefly ran `ruff format .` repo-wide and restored the unrelated
  files with `git checkout`; the 12 pre-existing unformatted files are unchanged.

## Review findings

- Task 3 (medium): reconcile adopted the oldest non-terminal run even when a `failed`
  one preceded a `running` one. Fixed: live runs first.
- Task 5 (lows, required by the controller): grandchildren survived `close()`; an
  unserializable reply wedged the serve loop; close from the notifier deadlocked.
- Task 6 (two HIGH, fixed): shell unwrap by basename let `./bash` run an unsandboxed
  script as "allowed"; a `fileChange` `move_path` was not checked. Also (medium)
  approval racing `item/started`, network approvals asked instead of declined, lost
  interrupts; (low) `serviceName` on resume.
- Task 8 (medium, fixed): `CODEX_HOME` was unvalidated in the wrapper (now must be
  `/srv/switchboard/accounts/codex-<alias>`, owned by `sbcodex`); `sbcodex` was not
  probed for the database, state dir and api socket.

## Deferred minors

- Task 1: `busy_timeout` is set after `PRAGMA journal_mode=WAL` (first-open race,
  pre-existing, `store.py`); the concurrency test is sequential.
- Task 2: `capability=run.role` is not asserted in `test_run_spec`.
- Task 3: `reservation.conflict` is re-emitted on every reconcile; a run that ends
  `failed` after its task closed keeps the hold until the next startup reconcile.
- Task 4: the pump stops on a busy head task (per brief); `CancelledError` during
  `runtime.start` leaves the run running and bound (recovery handles it). (The missing
  API `WorkspaceBusy` to 409 mapping was added in the final fix wave.)
- Task 5: the grandchild pid-file wait (2 s) could flake under load; a cancelled first
  `close()` resolves `_closing` before the reap; a misleading test name
  (`..._after_a_polite_exit`).
- Task 6: a non-dict entry in a `fileChange` `changes` list raises `AttributeError` (an
  RPC error, not an allow; should be caught and asked); an empty path counts as inside.
  (Bare `bash` resolving via `PATH` is moot since C1: no command is auto-accepted.)
- Task 7: `codex_cli_prefix` falls back to unsandboxed `codex` when `worker_user` is set
  without `codex_worker_cli` (the validator blocks it); `web/pages.py:164` checks only
  Claude availability.
- Task 8: a symlinked accounts root is untested (fails closed); the valid-home test does
  not assert the resolved `CODEX_HOME` export; the codex binary's parent directory
  writability is unchecked; `CODEX_BIN` is duplicated in doctor and the wrapper.
- Task 10: assumes the 10 s ticker does not fire between steps; the "task closed"
  release path is not exercised; `thr_fake_N` depends on the fake's launch counter.

## Open items for M3b and M3c

- Persona fields in `RunSpec` (`instructions`, `skills`, `plugins`, `capability`) are
  unused by Claude and only `instructions` by Codex; M3b fills and maps them.
- `GH_*` scrubbing: extend the single scrub tuple in `runtimes/env.py` (M3c).
- `PROTECTED_DIRS` growth as new account kinds appear.
- `codex-worker` is pinned to `app-server`; `switchboard account login` (M3c) needs a
  login path (a second pinned vector, or a dedicated wrapper).
- `account/rateLimits/read` for Codex cooldowns (not wired).
- Codex read confinement in laptop mode (`codex read isolation` FAILs by design until then).
- Unverified until the live run: that the real protocol matches the fake (it was derived
  from the generated schema of codex-cli 0.159.3, not observed traffic) and whether
  `.git/hooks` under a writable root stays read-only for Codex (the daemon runs git with
  hooks disabled and the repo keeps `hooks` and `config` immutable, so exposure matches
  Claude's).
