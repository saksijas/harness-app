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
- Live test: pending operator run. From `switchboard/`:
  `SWITCHBOARD_LIVE_CODEX_HOME=/path/to/throwaway-codex-home uv run pytest tests/live/test_codex_live.py -m live -q -s`
  (optional `SWITCHBOARD_LIVE_CODEX_BIN`, `SWITCHBOARD_LIVE_CODEX_MODEL`). Expect 2
  passed; record the printed `readable = ...` line and the `codex-cli` version here.
  If `readable` is False, weaken the deploy README's laptop-mode claim to "not
  readable"; a field-name mismatch means fixing `codex.py` and the fake together.
- Final review: pending.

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
   `/usr/bin` spellings unwrap.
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
- Task 4: the pump stops on a busy head task (per brief); the API `start_task` has no
  `WorkspaceBusy` to 409 mapping (unreachable today, needed if a start-existing-task
  route appears); `CancelledError` during `runtime.start` leaves the run running and
  bound (recovery handles it).
- Task 5: the grandchild pid-file wait (2 s) could flake under load; a cancelled first
  `close()` resolves `_closing` before the reap; a misleading test name
  (`..._after_a_polite_exit`).
- Task 6: a non-dict entry in a `fileChange` `changes` list raises `AttributeError` (an
  RPC error, not an allow; should be caught and asked); an empty path counts as inside;
  bare `bash` resolves via `PATH`.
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
