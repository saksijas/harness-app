# Switchboard M4R (Stall Recovery, Caps and Hook Policy) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Tasks in the same wave run in parallel (one subagent each, separate worktrees off the M4R integration branch). Read "Dependency graph and waves" and "Shared files" before dispatching. Start each task as soon as its own dependencies are merged (ledger lesson 4).

## Estimate (written 2026-10-05, before any work; never edited afterwards)

| | |
|---|---|
| tasks | **17** |
| waves | **6** (0-5). Wave 0 is one foundation task (migration, settings, callback protocol) that everything else needs. |
| wall-clock | **5.5–6.5h** from the build branch to the final record. That includes a final review (security and product) plus one fix round (~1.75h), and assumes no stalls. |
| basis (ledger "Rates") | wave 0: ~35 min (one medium task: seven tables, three settings models, the protocol); wave 1: ~1h (7 parallel tasks; the hook runner with its root-script mode and the two runtimes are medium); wave 2: ~1h (the step stall policy is M4-sized engine work); wave 3: ~1h (caps, doctor, the first E2E batch); wave 4: ~1h (dashboard and Telegram surfaces with a phone flow, the second E2E batch); wave 5: ~25 min (docs); final review and fixes: ~1.75h (engine-heavy rather than security-heavy, so the middle of the band, ledger lessons 3 and 6). Starting tasks on their own dependencies saves ~30–60 min (lesson 4), which brings ~6.9h down to the 5.5–6.5h band. |
| not in the estimate | the live checklist (spec §16), which needs the operator (real accounts, the server, a 25-minute test run); waiting for M4S to land if it has not when M4R starts; stalls from usage limits (~2–3h per overnight run when one happens) |
| weight | 17 tasks out of ~201 project tasks (≈ 8.5%) |

**Goal:** Core notices a run that stops making progress while it happens, from signals it measures itself (last tool call, last worktree change, last output, running tools and process CPU), and never mistakes a long quiet test suite for a stall. The first stall of a step restarts it once, in the same worktree, from a checkpoint (the approved plan, the current diff, the last step's context). The second asks one question: continue, scrap or take over, with the recorded cause and the one action that unblocks it. Every task has agent-time, token and cost caps, with usage recorded from both runtimes; a cap asks and never stops silently. Repo lifecycle hooks are fatal or non-fatal per hook with the outside reviewer's defaults, live only in operator config, and an agent can never register one.

**Architecture:**
- New Core modules:
  - `core/heartbeat.py`: `HeartbeatMonitor`, the rules, the git probe;
  - `core/procprobe.py`: process-tree CPU on Linux and macOS;
  - `core/usage.py`: usage deltas, task budgets, agent time;
  - `core/stalls.py`: lineage, counting, the stall row, cause → unblock;
  - `core/hooks.py`: hook config resolution, the workspace hook runner, the event hook pool;
  - `core/hook_guard.py`: fingerprints of agent-CLI hooks in a worktree against base.
- New workflow pieces:
  - `workflow/checkpoint.py` (diff capture and composition) and `workflow/prompts/restart-v1.md`;
  - purpose `restart`;
  - stall, budget and hook-config handling in the engine.
- Runtimes report tool open/close, usage samples and a process id through two new callbacks.
- Migration 9 adds seven tables.
- `deploy/check-worker` gains a `hook` mode for the build worktree (offline, as validation).
- M4, M4L, M4b and M4S files get small fenced edits only.

**Tech Stack:** Python 3.13, asyncio, sqlite3, pydantic v2, FastAPI, bash, React (web-ui), Playwright, pytest. No new dependency (`/proc` and `ps` for CPU; no psutil).

**Spec:** `docs/superpowers/specs/2026-10-05-switchboard-m4r-stall-recovery-design.md`. It has the operator scope O1-O6, the outside reviewer's hook policy H1-H4, and the unattended decisions R1-R25, all listed for review.

**Code on disk this plan was written against:** `main` at `7b289eb` (M4 + M4L + M4b merged; identical to `origin/switchboard-m4b` at `97b6fa6`). **M4R builds on M4S** (plan `plans/2026-10-05-switchboard-m4s-security.md`), which is being built now. Branch the M4R integration branch from M4S's merged result. If M4S has not merged when M4R starts, branch from M4S's integration branch and merge M4S in as it lands (ledger lesson 5). Names used here:
- `core/runs.py`: `RunManager.activity`, `tool_use`, `failed`, `stop`, `check_stalls`, `recover`, `_deliver`, `_resume`, `_spec`, `StepLaunch`, `RESTART_PROMPT`, `_question_locks`;
- `core/service.py`: `Core.touch_run`, `record_run_message`, `record_run_tool`, `tx`, `_event`;
- `runtimes/base.py`: `RunSpec`, `RuntimeCallbacks`, `WorkerRuntime`; `runtimes/fake.py`: `FakeRuntime`;
- `runtimes/claude.py`: `ClaudeRuntime._open`, `_pump`, `_report_tool`, `_error_kind`;
- `runtimes/codex.py`: `CodexRuntime._on_notification`, `_report_tool`, `_turn_done`, `_Session`; `runtimes/codex_rpc.py`: `CodexRpc._pgid`, `alive`;
- `workflow/engine.py`: `DeliveryEngine.fail_step`, `failure_body`, `_start_agent_step`, `start_step_run`, `listener`, `recover`, `DEFAULT_FAILURE_ACTIONS`, `STOP_REASON_STEP`, `_check_entry`, `apply_plan_tx`;
- `workflow/agent_steps.py`: `AgentSteps.launch_for`, `workspace_for`, `_build_prompt`, `_plan_output`, `_last_run`, `_last_summary`;
- `workflow/records.py`: `PURPOSES`, `run_for_step`, `load_view`; `workflow/transitions.py`: `close_and_next_tx`, `insert_step_tx`;
- `workflow/questions.py`: `CAP_ACTIONS`, `raise_tx`, `validate`, `_NOTE_ACTIONS`; `workflow/core_steps.py`: the cycle-cap body (`return_to_builder_tx`);
- `workflow/kinds.py`: `filter_failure`, `STEP_LABELS`;
- `workflow/validation.py`: `runner_for`, `CheckRunner`, `CommandSpec`, the laptop bwrap and sandbox-exec runners;
- `workflow/publication.py`: `PublishStep.run`;
- `core/worktrees.py`: `ensure_worktree_at`, `release_worktree`, `readonly_git_env`, `_SAFE`;
- `core/agent_setup.py`: `_hooks`, `HookInfo`;
- `channels/render.py`: `_action_buttons`, `action_label`; `channels/action_labels.json`;
- `web/models.py`: `RunOut`; `web/github_api.py`: `RepoAdds`;
- `tests/e2e/m4_harness.py`: `World`, `Agents`, `Clock`, `Tick`; the scripted Codex app-server `tests/fakes/fake_codex_app_server.py`.

**If M4S (or a later fix round) moved a name, the code wins.** Find the named behaviour, keep the intent, and record the mapping in the M4R execution record.

## Global Constraints

- **Never delete anything.** That covers files, rows, tables, columns, branches, worktrees, settings and scratch dirs.
  - `stall_minutes` stays; it is the default of `heartbeat.silent_minutes`.
  - `check_stalls` stays as a thin call into the monitor.
  - `restore_hooks` moves a new hook file aside (`<file>.switchboard-moved-<n>`); it never deletes it.
  - A heartbeat snapshot is overwritten in place (a snapshot, not history). Stalls, usage, extensions, hook runs and allows are append-only.
- **Additive migration 9** on the M3a mechanism. M4b took 7 and M4S takes 8. **If M4S landed with another number, take the next free one** and record it in the execution record. `store.SCHEMA` stays frozen. M5's plan uses the number after M4R's (10 if this one is 9).
- **Core is the only SQLite writer.** Every state change and its event share one `core.tx()`. SQLite stays on the event-loop thread. The git probe, the process probe, the diff capture, hook commands and event hooks run in threads or subprocesses, never on the loop.
- **Signals are Core-measured.** No task may take a cause, a progress claim or a usage number from agent text. Usage comes only from the runtimes' structured messages.
- **No silent stop.** Every path that stops a run for a stall or a cap leaves either a restart step or a question, in the same transaction as the step's failure. Tests assert it for every path.
- **Agent text never reaches Telegram** in M4R's notices and questions: tool names, counts, durations, account aliases and `agent_title` only. Agent text in prompts is fenced (`prompting.fence`).
- **Hooks come from operator config only.** No code path reads a hook from a repo file, an API body, an orchestrator tool or the database.
- **Root script** (`check-worker` `hook` mode): bash `set -euo pipefail`, constant messages, exit 64 on refusal, every argument checked by regex, `SB_*` test overrides only, tested in `test_deploy.py` with stubs.
- **Tests (AGENTS.md):** failure modes first, failing tests before code, E2E as the main mechanism. Each scenario writes a deterministic `tests/e2e/artifacts/m4r_*.e2e.json` (ids and SHAs aliased, no times; durations as minutes of the scripted clock), rewritten only with `SWITCHBOARD_UPDATE_ARTIFACTS=1`. No unit tests after code. No real waiting: the clock is injected and the tick is called by the test. The live checklist is opt-in (`-m live`).
- **Shared-file edits are small and fenced** with `# M4R Task <n>` … `# end M4R Task <n>`, only where "Shared files" says.
- **Commit trailer** (blank line first): `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>`. Commands from `switchboard/`: `uv run pytest -q`; `uv run ruff check . && uv run ruff format --check .`. Frontend (T13): `cd web-ui && npm test && npm run build`.

## Review Focus

1. **False stalls** (T5). Look for:
   - a long command with CPU advancing that stalls;
   - a run with an open tool that is judged `silent`;
   - open-tool time counted into `no_progress`;
   - a stall right after a daemon restart (clocks not reset);
   - `.switchboard/` writes counted as progress;
   - a failed git probe counted as a stall.
   Expected: §3 of the spec, pinned in T5 and exercised by scenarios 2, 3 and 6.
2. **Silent stops and double questions** (T9, T10, T12). Look for:
   - a stall or cap stop with no restart step and no question;
   - a run question raised before the workflow question (A-9);
   - two cap questions for one task;
   - a restart that resumes the old session;
   - a lineage count read from memory instead of the database.
   Expected: one transaction per stop, pinned in T9, T10 and T12; scenarios 1, 5, 6 and 7.
3. **Hook authority** (T7, T8, T11). Look for:
   - a hook read from anywhere but `repos.yaml`/`switchboard.yaml`;
   - `RepoAdds` accepting `hooks`;
   - a builder-written `.claude/settings.json` or `.codex/hooks.json` hook loading in a later build session;
   - `restore_hooks` touching other files or deleting one;
   - a workspace hook running outside the sandbox or with network;
   - the `check-worker hook` mode accepting a path that is not a build worktree;
   - an event hook command in an agent-writable directory;
   - agent text in an event payload.
   Expected: T7, T8 and T11 pins; scenarios 8 and 9.
4. **Usage arithmetic** (T2, T3, T4). Look for:
   - running totals summed;
   - a reset counted as negative;
   - cache reads counted toward the token cap;
   - Codex cost treated as zero instead of "incomplete";
   - agent time counted while waiting for the operator.
   Expected: T4 pins; scenario 7.
5. **Prompt content** (T6). Look for:
   - agent-written text outside a fence;
   - a diff past 24 KiB;
   - the correction packets missing from a correction restart;
   - the approved plan replaced by a later unapproved revision.
   Expected: T6 pins; scenario 1.
6. **Event-loop safety** (T5, T7). Look for: a subprocess or git call on the loop, a probe that blocks the tick, an event hook that delays the engine. Expected: threads and a bounded pool; scenario 2's raising probe.

---

## File Structure

**Create (backend, under `switchboard/src/switchboard/`):**
- `core/heartbeat.py`: `HeartbeatState`, `Verdict`, `HeartbeatMonitor` (`observe_output`, `observe_tool_state`, `observe_tool_call`, `observe_message`, `tick`, `snapshot`, `resume_from`), `git_fingerprint(path, timeout)`, `RULES`.
- `core/procprobe.py`: `ProcessProbe` protocol, `LinuxProcProbe`, `MacPsProbe`, `probe_for_host()`, `NullProbe`.
- `core/usage.py`: `UsageSample` (re-exported from `runtimes/base.py`), `record(core, run, sample)`, `add_agent_seconds(core, now)`, `budget(core, task_id, settings) -> Budget`, `cap_reached(budget) -> CapHit | None`, `top_runs(core, task_id)`.
- `core/stalls.py`: `CAUSES`, `UNBLOCK`, `lineage_of(step)`, `count(core, lineage)`, `record_tx(...)`, `unblock(cause, account_state) -> Unblock`, `stall_body(...)`.
- `core/hooks.py`: `WorkspaceHookRunner` (`run_phase(task, workspace, phase) -> PhaseResult`), `EventHookPool` (`fire(event, facts)`), `check_command(path, forbidden_roots)`, `record_tx(...)`, `DEFAULT_FATAL`.
- `core/hook_guard.py`: `HOOK_FILES`, `fingerprint(defs)`, `read_worktree(path)`, `read_base(repo, sha)`, `check(core, task, worktree, start_sha) -> GuardResult`, `restore(repo, worktree, start_sha, files)`, `allow_tx(...)`.
- `workflow/checkpoint.py`: `capture_diff(repo, worktree, start_sha) -> DiffFacts`, `compose_restart(...) -> Composed`, `compose_manual_checkpoint(...)`, `DIFF_CAP = 24 * 1024`.
- `workflow/prompts/restart-v1.md`.

**Modify (backend):**
- `core/migrations.py` (T1);
- `config.py` (T1);
- `runtimes/base.py`, `runtimes/fake.py` (T1);
- `runtimes/claude.py` (T2);
- `runtimes/codex.py`, `runtimes/codex_rpc.py` (T3: a `pgid` property only);
- `core/runs.py` (T4, T5, T9, T10, T12);
- `app.py` (T4, T5, T7);
- `workflow/records.py` (T9: `restart` purpose);
- `workflow/engine.py` (T8, T9, T11, T12);
- `workflow/agent_steps.py` (T9, T11);
- `workflow/prompting.py` (T6);
- `workflow/questions.py` (T8, T12);
- `workflow/validation.py` (T7: the `hook` mode of the runners);
- `workflow/publication.py` (T11);
- `core/worktrees.py` (T11: `before_remove`);
- `channels/render.py`, `channels/action_labels.json` (T13);
- `web/models.py`, `web/api.py` (T13); `web/github_api.py` (T8: `RepoAdds` refuses `hooks`);
- `doctor.py` (T14).

**Modify (deploy):** `check-worker` (T7), `README.md` (T17).

**Modify (frontend, `switchboard/web-ui/`):** the task page Health card, the run heartbeat line, the question card labels, the schema regen, a Playwright flow `e2e/m4r.spec.ts` with `npm run e2e:m4r` (T13).

**Create (tests, `switchboard/tests/`):**
- unit-level pins:
  - `test_migration_9.py`, `test_m4r_config.py`;
  - `test_claude_signals.py`, `test_codex_signals.py`;
  - `test_usage.py`, `test_heartbeat.py`, `test_procprobe.py`, `test_checkpoint.py`;
  - `test_hooks.py`, `test_hook_guard.py`;
  - `test_stall_policy.py`, `test_manual_stall.py`, `test_budget_caps.py`, `test_hook_lifecycle.py`;
  - `test_m4r_render.py`, `test_docs_m4r.py`;
- E2E:
  - `e2e/m4r_harness.py`;
  - `e2e/test_m4r_hang.py`, `test_m4r_long_command.py`, `test_m4r_tool_loop.py`, `test_m4r_session_gone.py`, `test_m4r_manual.py`, `test_m4r_recovery.py`, `test_m4r_usage_caps.py`, `test_m4r_hooks.py`, `test_m4r_hook_guard.py`;
  - `artifacts/m4r_*.e2e.json`;
- `live/test_m4r_live.py` (opt-in).

**Modify (tests):** `test_deploy.py` (T7, fenced); `test_doctor.py` (T14, fenced); `tests/fakes/fake_codex_app_server.py` (T3, fenced: new verbs).

**Docs:**
- the spec and this plan (written already);
- `docs/superpowers/plans/2026-10-05-switchboard-m4r-stall-recovery-execution.md` (T17);
- `switchboard/README.md`, `switchboard/deploy/README.md`;
- `switchboard/config.example/switchboard.yaml` and `repos.yaml`;
- the roadmap, `docs/superpowers/plans/README.md` and follow-ups 001/006 (as built, T17);
- `docs/superpowers/ledger.md` (actuals, T17).

## Task index

- Task 1: Migration 9, settings, the runtime callback protocol and fake helpers (wave 0)
- Task 2: Claude signals: tool open/close, usage segments, reset, rate-limit note, pid (wave 1)
- Task 3: Codex signals: item open/close, token usage, pgid; fake app-server verbs (wave 1)
- Task 4: Usage recording, task budgets and agent time (wave 1)
- Task 5: The heartbeat monitor, the git probe and the process probe (wave 1)
- Task 6: The checkpoint: diff capture and the restart prompt (wave 1)
- Task 7: Hook config, the workspace hook runner (`check-worker hook`) and the event hook pool (wave 1)
- Task 8: The worktree hook guard and the `hook_config` question (wave 1)
- Task 9: Stall policy for step runs: restart once, then one question (wave 2)
- Task 10: Stall policy for manual runs (wave 2)
- Task 11: Hooks in the lifecycle: after_create, before_run, after_run, before_publish, before_remove, events (wave 2)
- Task 12: Caps: the budget check, the cap question, Extend (wave 3)
- Task 14: Doctor lines (wave 3)
- Task 15: E2E: hang, long command, tool loop, session gone, manual, recovery (scenarios 1-6) (wave 3)
- Task 13: Operator surfaces: Telegram notices and questions, labels, API, dashboard, phone flow (scenario 10) (wave 4)
- Task 16: E2E: usage and caps, hooks, hook guard (scenarios 7-9) (wave 4)
- Task 17: Docs, config examples, roadmap, follow-ups, live checklist, execution record (wave 5, last)

## Dependency graph and waves

```text
wave 0   T1                                              (foundation; lands first)
          │
wave 1   T2  T3  T4  T5  T6  T7  T8                      (each needs only T1)
              │   │   │   │   │   │
wave 2   T9 ◄─ T5 T6 T7      T10 ◄─ T5 T6 (after T9)     T11 ◄─ T7 T8
          │                   │                           │
wave 3   T12 ◄─ T4 T6 T9      T14 ◄─ T4 T5 T7             T15 ◄─ T2 T3 T9 T10
          │
wave 4   T13 ◄─ T9 T10 T11 T12                            T16 ◄─ T2 T3 T8 T11 T12
          │
wave 5   T17 ◄─ everything (last)
```

| wave | tasks (parallel) | merge order inside the wave | gate before the next wave |
|---|---|---|---|
| 0 | T1 | — | `uv run pytest -q` green (M4, M4L, M4b, M4S E2E included) |
| 1 | T2, T3, T4, T5, T6, T7, T8 | T5 before T4 (both add one fenced region to `runs.py` and `app.py`); T8 any time (its engine region is separate) | full suite green |
| 2 | T9, T10, T11 | T9, then T10 (both edit `runs.py`); T11 any time (separate regions in `engine.py`, `agent_steps.py`) | full suite green |
| 3 | T12, T14, T15 | any (T12 owns its regions; T14 is `doctor.py` only; T15 adds new files only, plus `m4r_harness.py`) | full suite green; `m4r_hang`, `m4r_long_command`, `m4r_tool_loop`, `m4r_session_gone`, `m4r_manual`, `m4r_recovery` stable over two runs |
| 4 | T13, T16 | any (T13 owns render, labels, web; T16 appends to `m4r_harness.py`) | every `m4r_*.e2e.json` committed and stable over two runs; `npm test && npm run build && npm run e2e:m4r` green; M4/M4L/M4b/M4S E2E still green |
| 5 | T17 | — | Task 17's final verification |

Each task's subagent works on its own branch from the merged result of its dependencies and merges back with `git merge --no-ff`. A wave review (engine and stall policy) runs after wave 2 merges, overlapping wave 3. The final review (security: hooks and the root script; product: notices and questions) runs on wave 5's result.

## Shared files (who edits what)

Every edit in a shared file is fenced `# M4R Task <n>` / `# end M4R Task <n>`.

| file | Task (wave): region |
|---|---|
| `core/migrations.py` | T1 (0): appends version 9 |
| `config.py` | T1 (0): `HeartbeatSettings`, `BudgetSettings`, `EventHook`, `HooksSettings` after M4S's settings; `WorkspaceHook`; `RepoConfig.hooks`; `Settings.heartbeat`, `.budget`, `.hooks` |
| `runtimes/base.py` | T1 (0): `UsageSample`, `tool_state`, `usage`, `session_pid` |
| `runtimes/fake.py` | T1 (0): `open_tool`, `close_tool`, `report_usage`, `die`, `pid`, no-op `session_pid` |
| `runtimes/claude.py` | T2 (1) only |
| `runtimes/codex.py`, `runtimes/codex_rpc.py` | T3 (1) only |
| `core/runs.py` | T5 (1): callbacks feed the monitor (`activity`, `tool_use`, `tool_state`, `message`); `check_stalls` delegates. T4 (1): the `usage` callback. T9 (2): `stall_stop`. T10 (2): the manual stall path. T12 (3): the manual cap question. |
| `app.py` | T5 (1): the monitor in the tick. T4 (1): agent time in the tick. T7 (1): the event hook pool on the lifespan. |
| `workflow/records.py` | T9 (2): `restart` in `PURPOSES` |
| `workflow/engine.py` | T8 (1): the guard before an agent step start, and the `hook_config` answers. T9 (2): the stall handler and the `run_stalled` listener branch. T11 (2): `before_run` before an agent step start (after T8's guard). T12 (3): the budget check in `_start_agent_step`; `extend_budget` in the applier. |
| `workflow/agent_steps.py` | T9 (2): purpose `restart` in `launch_for`. T11 (2): `after_create` after `ensure_worktree_at`. |
| `workflow/prompting.py` | T6 (1): `restart_prompt` |
| `workflow/questions.py` | T8 (1): `HOOK_CONFIG_ACTIONS`. T12 (3): `BUDGET_ACTIONS`; `extend_budget` in `_PLANLESS`-style handling |
| `workflow/validation.py` | T7 (1): the runner's `hook` mode |
| `workflow/publication.py` | T11 (2): `before_publish` before the push |
| `core/worktrees.py` | T11 (2): `before_remove` in the release path (a callback argument, so `worktrees` stays free of hooks) |
| `web/github_api.py` | T8 (1): `RepoAdds` refuses `hooks` |
| `channels/render.py`, `channels/action_labels.json`, `web/models.py`, `web/api.py`, `web-ui/*` | T13 (4) only |
| `doctor.py` | T14 (3) only |
| `deploy/check-worker` | T7 (1) only |
| `tests/test_deploy.py` | T7 (1): one fenced block |
| `tests/fakes/fake_codex_app_server.py` | T3 (1): one fenced block |
| `tests/e2e/m4r_harness.py` | T15 (3) creates it. T16 (4) appends a fenced block. T13 (4) appends the phone-flow world in a fenced block. |

---

### Task 1: Migration 9, settings, the runtime callback protocol and fake helpers

**Files:**
- Modify: `switchboard/src/switchboard/core/migrations.py` (append version 9)
- Modify: `switchboard/src/switchboard/config.py`
- Modify: `switchboard/src/switchboard/runtimes/base.py`, `switchboard/src/switchboard/runtimes/fake.py`
- Test: `switchboard/tests/test_migration_9.py`, `switchboard/tests/test_m4r_config.py`

**Interfaces:**
- Produces:
  - the seven tables of spec §11;
  - the settings models below;
  - `UsageSample`; `RuntimeCallbacks.tool_state`, `.usage`; `WorkerRuntime.session_pid`;
  - `FakeRuntime.open_tool(run_id, tool_id, name, tool_input)`, `close_tool(run_id, tool_id)`, `report_usage(run_id, sample)`, `die(run_id)` (the session disappears with no result), `pids: dict[str, int]`.
- Consumes: nothing new.

```python
# config.py (fenced M4R Task 1)
class HeartbeatSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    silent_minutes: int | None = Field(default=None, ge=5, le=1440)  # None: stall_minutes
    no_progress_minutes: int = Field(default=45, ge=5, le=1440)
    loop_window: int = Field(default=12, ge=4, le=100)
    loop_distinct_max: int = Field(default=2, ge=1, le=20)
    tool_idle_minutes: int = Field(default=15, ge=1, le=1440)
    tool_max_minutes: int = Field(default=90, ge=5, le=1440)
    session_gone_seconds: int = Field(default=120, ge=10, le=3600)
    git_probe_seconds: int = Field(default=60, ge=15, le=600)
    auto_restart: bool = True
    notify_first_stall: bool = True
    # validators: loop_distinct_max < loop_window; tool_idle_minutes < tool_max_minutes


class CodexPrices(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input: float = Field(ge=0)
    cached_input: float = Field(ge=0)
    output: float = Field(ge=0)


class BudgetSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_task_minutes: int = Field(default=180, ge=0)          # 0: off
    max_task_tokens: int = Field(default=20_000_000, ge=0)
    max_task_cost_usd: float = Field(default=60.0, ge=0)
    extend_percent: int = Field(default=50, ge=10, le=500)
    codex_usd_per_mtok: CodexPrices | None = None


HOOK_PHASES = ("after_create", "before_run", "after_run", "before_publish", "before_remove")
DEFAULT_FATAL = {"after_create": True, "before_run": True, "before_publish": True,
                 "after_run": False, "before_remove": False}
HOOK_EVENTS = ("stalled", "cap_reached", "question", "delivered", "cancelled", "failed")
FATAL_EVENTS = ("stalled", "cap_reached", "question")


class WorkspaceHook(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str                      # CHECK_NAME_RE
    phase: Literal["after_create", "before_run", "after_run", "before_publish", "before_remove"]
    run: list[str] = Field(min_length=1, max_length=64)   # ValidationCommand's argv rules
    cwd: str = "."                                        # _relative_inside(allow_dot=True)
    timeout_seconds: int = Field(default=600, ge=1, le=3600)
    fatal: bool | None = None                             # None: DEFAULT_FATAL[phase]

    @property
    def is_fatal(self) -> bool: ...


class EventHook(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    on: list[Literal["stalled", "cap_reached", "question", "delivered", "cancelled", "failed"]] = Field(min_length=1)
    command: Path                                          # absolute (validator)
    timeout_seconds: int = Field(default=30, ge=1, le=120)
    fatal: bool = False
    # validator: fatal only if set(on) <= set(FATAL_EVENTS), else
    # "event hooks on delivered/cancelled/failed report; they cannot stop work (M4R)"


class HooksSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    events: list[EventHook] = Field(default_factory=list, max_length=20)
```

`RepoConfig.hooks: list[WorkspaceHook] = Field(default_factory=list, max_length=20)`, with names unique per repo. `RepoConfig` keeps `extra="ignore"`, so an older daemon still reads a newer `repos.yaml`. `Settings.heartbeat`, `.budget` and `.hooks` default to the models above. `Settings.silent_minutes()` returns `heartbeat.silent_minutes or stall_minutes`.

```python
# runtimes/base.py (fenced M4R Task 1)
@dataclass(frozen=True)
class UsageSample:
    segment: str
    seq: int
    kind: Literal["running_total", "delta"]
    input_tokens: int = 0          # uncached
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)
```

`RuntimeCallbacks` gains `tool_state(run_id, tool_id, state, name)` and `usage(run_id, sample)`. Both are documented "never raises". `RunManager` gets no-op implementations in T1 (fenced), which T4 and T5 fill. `WorkerRuntime` gains `session_pid(run_id) -> int | None`.

Migration 9 is spec §11 verbatim, appended after M4S's entry with the comment "M4R Task 1: stall recovery, usage, caps, hooks (M4R spec §11). One more than M4S's; never renumber an applied migration."

Failure modes to pin:
1. migration 9 on a fresh database and on an M4S database (version 8 with rows in `runs`, `tasks`, `workflow_steps`) → every table and index exists, nothing else changed, `user_version` 9;
2. running it twice is a no-op; a database at version 10 (a future one) is refused as today (`SchemaTooNew`);
3. `HeartbeatSettings(tool_idle_minutes=90, tool_max_minutes=90)` and `loop_distinct_max >= loop_window` → errors naming the fields;
4. `silent_minutes` None → `stall_minutes` (20); set → wins;
5. `WorkspaceHook` refuses a shell string (`run: "make x"`), an empty argv word, `cwd: ../x`, `cwd: .git`, an unknown phase; `is_fatal` follows `DEFAULT_FATAL` when `fatal` is None and the flag when set;
6. `EventHook` with a relative `command` → error; `fatal: true` with `on: [delivered]` → the exact error text; `fatal: true` with `on: [stalled]` → ok;
7. duplicate hook names in one repo → error; 21 hooks → error;
8. an unknown key under `heartbeat:`, `budget:` or `hooks:` → error (extra forbid); an unknown top-level repo key is still ignored;
9. `FakeRuntime` with no M4R calls behaves exactly as before (M4 E2E green).

- [ ] **Step 1: Write the failing tests** (`test_migration_9.py` with the M4b migration test's fixture pattern; `test_m4r_config.py` parametrized over failure modes 3-8).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_migration_9.py tests/test_m4r_config.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the migration, the settings, the protocol and the fake helpers.
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest -q`. Expected: PASS (everything, since the callbacks are no-ops).
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core/migrations.py switchboard/src/switchboard/config.py switchboard/src/switchboard/runtimes/base.py switchboard/src/switchboard/runtimes/fake.py switchboard/src/switchboard/core/runs.py switchboard/tests/test_migration_9.py switchboard/tests/test_m4r_config.py
git commit -m "feat(switchboard): M4R migration 9, heartbeat/budget/hook settings and the runtime signal protocol

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 2: Claude signals: tool open/close, usage segments, reset, rate-limit note, pid

**Files:**
- Modify: `switchboard/src/switchboard/runtimes/claude.py` (`_open`, `_pump`, `_report_tool`; new `_session_pid`)
- Test: `switchboard/tests/test_claude_signals.py`

**Interfaces:**
- Produces, inside `_pump`:
  - for each `ToolUseBlock`: `tool_state(run_id, block.id, "open", block.name)` after the existing `tool_use`;
  - for each `ToolResultBlock` in a `UserMessage`: `tool_state(run_id, tool_use_id, "closed", name)` (name from a per-session id → name map);
  - for each `ResultMessage`: `usage(run_id, UsageSample(kind="running_total", segment=<session segment>, seq=<n>, …))` before `turn_finished`/`failed`;
  - a `ConversationResetMessage` starts a new segment;
  - a `RateLimitEvent` → `record_runtime_event(run_id, "run.runtime.rate_limit", {"status": …, "resets_at": …})`;
  - `session_pid(run_id)` → `_session_pid(client)`.
- Consumes: T1.

Mapping a `ResultMessage` to a sample (spec §2.1):

```python
def _sample(msg: ResultMessage, segment: str, seq: int) -> UsageSample:
    mu = msg.model_usage or {}
    if mu:  # running totals per connection, summed over models
        tot = lambda k: sum(int(v.get(k, 0) or 0) for v in mu.values())
        inp, out = tot("inputTokens"), tot("outputTokens")
        cr, cw = tot("cacheReadInputTokens"), tot("cacheCreationInputTokens")
    else:   # per-query usage only: recorded as a delta
        u = msg.usage or {}
        ...
    return UsageSample(segment=segment, seq=seq,
                       kind="running_total" if mu else "delta", ...,
                       cost_usd=msg.total_cost_usd,
                       raw={"usage": msg.usage, "model_usage": mu,
                            "total_cost_usd": msg.total_cost_usd,
                            "num_turns": msg.num_turns})
```

A segment id is `f"{run_id}:{n}"`, where `n` counts `_open` calls and resets for that run in this process. It is unique per run, so a daemon restart (n starts again at 0) must not collide: use `f"{run_id}:{uuid4().hex[:8]}"` per connection. The pid accessor:

```python
def _session_pid(client: Any) -> int | None:
    """The CLI child's pid, through the SDK's transport (claude-agent-sdk
    0.2.162: client._transport._process.pid). None if the shape moved; the
    heartbeat then falls back to tool_overrun only (M4R spec §2.1, K3)."""
    proc = getattr(getattr(client, "_transport", None), "_process", None)
    pid = getattr(proc, "pid", None)
    return pid if isinstance(pid, int) and pid > 0 else None
```

Failure modes to pin:
1. a `ToolUseBlock` then its `ToolResultBlock` → `open` then `closed` with the same id and name; a result for an unknown id → `closed` with name `"unknown"`, no crash;
2. two `ResultMessage`s in one connection with `model_usage` running totals → two samples, same segment, seq 1 and 2, `kind="running_total"`;
3. a `ConversationResetMessage` between them → the second sample has a new segment;
4. a `ResultMessage` with `usage` only (no `model_usage`) → `kind="delta"`;
5. a `ResultMessage` with `is_error` → the sample is still sent, before `failed`;
6. a callback that raises in `tool_state` or `usage` → logged, the stream goes on (as `_report_tool` does);
7. `_session_pid` on an object without `_transport` → None; on the real SDK `ClaudeSDKClient` class after `connect` with a fake transport exposing `_process.pid` → the pid. Plus one test that **imports the installed SDK** and asserts `SubprocessCLITransport` still assigns `self._process` (source check, so an SDK upgrade that moves it fails here);
8. a `RateLimitEvent` → one `run.runtime.rate_limit` event with status and reset time only.

- [ ] **Step 1: Write the failing tests** with the existing fake Claude client factory from `tests/test_claude_runtime.py` (scripted `receive_messages`).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_claude_signals.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_claude_signals.py tests/test_claude_runtime.py -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/runtimes/claude.py switchboard/tests/test_claude_signals.py
git commit -m "feat(switchboard): M4R Claude runtime reports tool open/close, usage running totals and its process id

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 3: Codex signals: item open/close, token usage, pgid; fake app-server verbs

**Files:**
- Modify: `switchboard/src/switchboard/runtimes/codex.py` (`_on_notification`, `_report_tool`; `session_pid`)
- Modify: `switchboard/src/switchboard/runtimes/codex_rpc.py` (a read-only `pgid` property)
- Modify: `switchboard/tests/fakes/fake_codex_app_server.py` (fenced: verbs `hang`, `command_started`, `command_done`, `token_usage`)
- Test: `switchboard/tests/test_codex_signals.py`

**Interfaces:**
- Produces:
  - `item/started` for `commandExecution`, `fileChange`, `mcpToolCall` → `tool_state(open)` with the item id; `item/completed` for the same → `tool_state(closed)`;
  - `thread/tokenUsage/updated` → `usage(UsageSample(kind="running_total", segment=<thread id>, …))` from `tokenUsage.total`: `input = inputTokens - cachedInputTokens`, `cache_read = cachedInputTokens`, `output = outputTokens`, `reasoning = reasoningOutputTokens`, `cost_usd=None`; `raw` keeps `total` and `last`;
  - `session_pid(run_id)` → the session's `CodexRpc.pgid`.
- Consumes: T1.

The fake app-server verbs, used by T15 and T16:
- `{"hang": true}`: accept the turn and send nothing more;
- `{"command_started": {"id": "c1", "command": "pytest -q"}}`;
- `{"command_done": {"id": "c1", "exit": 0}}`;
- `{"token_usage": {"total": {...}, "last": {...}}}`.
Each is deterministic: the test drives the next verb through the existing script file, never by time.

Failure modes to pin:
1. `commandExecution` started then completed → open then closed, same id;
2. an `agentMessage` or `reasoning` item → no `tool_state` (only tool kinds);
3. a `webSearch` item → M4S's backstop still fails the run (no regression); no `tool_state`;
4. two `tokenUsage` notifications → two samples with the same segment (thread id), seq 1 and 2;
5. a `tokenUsage` with missing fields → zeros, `raw` intact, no crash;
6. field names absent entirely (another codex-cli shape) → one `run.runtime.usage_unparsed` event per run, never a crash (live item L2 fixes the shape);
7. `session_pid` for a closed session → None;
8. a raising callback → logged, the notification loop continues.

- [ ] **Step 1: Write the failing tests** against the scripted app-server (the M3a/M4 `codex_runtime="app_server"` fixture).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_codex_signals.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_codex_signals.py tests/test_codex_runtime.py -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/runtimes/codex.py switchboard/src/switchboard/runtimes/codex_rpc.py switchboard/tests/fakes/fake_codex_app_server.py switchboard/tests/test_codex_signals.py
git commit -m "feat(switchboard): M4R Codex runtime reports item open/close, token usage and its process group

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 4: Usage recording, task budgets and agent time

**Files:**
- Create: `switchboard/src/switchboard/core/usage.py`
- Modify: `switchboard/src/switchboard/core/runs.py` (fenced: `usage` callback → `usage.record`)
- Modify: `switchboard/src/switchboard/app.py` (fenced: `usage.add_agent_seconds` in the tick)
- Test: `switchboard/tests/test_usage.py`

**Interfaces:**
- Produces:

```python
@dataclass(frozen=True)
class Budget:
    task_id: str
    minutes: float; tokens: int; cost_usd: float; cost_complete: bool
    cap_minutes: float | None; cap_tokens: int | None; cap_cost_usd: float | None  # None: off

@dataclass(frozen=True)
class CapHit:
    kind: Literal["minutes", "tokens", "cost_usd"]
    used: float; cap: float

def record(core: Core, run: Run, sample: UsageSample, settings: BudgetSettings) -> None
def add_agent_seconds(core: Core, now: datetime) -> None     # once per tick
def budget(core: Core, task_id: str, settings: BudgetSettings) -> Budget
def cap_reached(b: Budget) -> CapHit | None                  # first in order minutes, tokens, cost
def top_runs(core: Core, task_id: str, n: int = 3) -> list[dict]
```

- Consumes: T1.

`record`, in one `core.tx()`:
- read the previous `run_usage` row of `(run_id, segment)`;
- for `running_total`: delta = sample − previous. A field that went **down** means the runtime reset without saying so: the sample becomes the first of a **new segment** `f"{segment}~{n}"`, recorded as its own values, never as a negative delta;
- for `delta`: as is;
- Codex cost: `None` → priced with `codex_usd_per_mtok` (`cost_source: estimated`), or `cost_source: none` and `task_budgets.cost_complete = 0`;
- insert the `run_usage` row (the delta values) and update `task_budgets` (`tokens += input + output + cache_write`; `cost_usd += cost`). The row is created on first use.

`add_agent_seconds(now)`: keeps the previous tick's time in memory (first call: no add). For every task with a run in `starting`/`running`, add `now - previous` seconds, capped at `3 * TICK_SECONDS`, so a stalled loop or a suspended laptop never adds hours at once.

Failure modes to pin:
1. two running totals (100/10, then 250/30) → rows with deltas 100/10 and 150/20; task tokens 290 (input + output + cache_write only, cache reads excluded);
2. a total that goes down (250 → 40) → a new segment row of 40, never −210;
3. a `delta` sample → recorded as is;
4. Claude cost running total 0.10 → 0.25 → task cost 0.25 (deltas 0.10, 0.15);
5. a Codex sample with no prices → `cost_source: none`, `cost_complete` false, cost unchanged; with prices → `estimated` and the exact figure;
6. two runs of one task → one task total;
7. `add_agent_seconds`: a running run for 3 ticks → 30 s; a task whose only run is `waiting` (a question) or `idle` → 0; a gap of one hour between ticks → at most 30 s;
8. `cap_reached`: under every cap → None; tokens over → `CapHit("tokens", …)`; a cap of 0 → off; an extension row adds to the cap;
9. the usage callback never raises into the runtime (a broken sample is logged and dropped with one `run.usage_dropped` event).

- [ ] **Step 1: Write the failing tests** with a Core on a temp database (the M3a fixture).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_usage.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_usage.py tests/test_runs.py -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core/usage.py switchboard/src/switchboard/core/runs.py switchboard/src/switchboard/app.py switchboard/tests/test_usage.py
git commit -m "feat(switchboard): M4R record runtime usage as per-segment deltas, task budgets and agent time

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 5: The heartbeat monitor, the git probe and the process probe

**Files:**
- Create: `switchboard/src/switchboard/core/heartbeat.py`, `switchboard/src/switchboard/core/procprobe.py`
- Modify: `switchboard/src/switchboard/core/runs.py` (fenced: the callbacks feed the monitor; `check_stalls` returns the monitor's verdicts and hands them to a `stall_handler`, which is `None` until T9/T10; without one it keeps today's `failed(run, "stalled", …)` so behaviour never regresses between waves)
- Modify: `switchboard/src/switchboard/app.py` (fenced: build the monitor with `probe_for_host()` and Core's clock)
- Test: `switchboard/tests/test_heartbeat.py`, `switchboard/tests/test_procprobe.py`

**Interfaces:**
- Produces:

```python
@dataclass(frozen=True)
class Verdict:
    run_id: str
    cause: Literal["session_gone", "tool_overrun", "tool_hung", "silent",
                   "tool_loop", "no_progress"]
    detail: str                       # Core-written, no agent text
    evidence: dict[str, Any]          # heartbeat fields, open tool name+age, last 3 tool names

class HeartbeatMonitor:
    def __init__(self, core, settings: Settings, probe: ProcessProbe,
                 git: Callable[[Path], str | None] = git_fingerprint,
                 runtimes: Mapping[str, WorkerRuntime] = ...) -> None
    def observe_output(self, run_id: str, now: datetime) -> None
    def observe_tool_state(self, run_id, tool_id, state, name, now) -> None
    def observe_tool_call(self, run_id, tool, summary, now) -> None
    def observe_message(self, run_id, now) -> None            # agent text: resets the loop window
    async def tick(self, now: datetime) -> list[Verdict]      # probes in threads; ≤1 verdict per run
    def resume_from_snapshots(self, now: datetime) -> None    # daemon start: clocks reset to now
    def forget(self, run_id: str) -> None

class ProcessProbe(Protocol):
    def alive(self, pid: int) -> bool: ...
    def tree_cpu_seconds(self, pid: int) -> float | None: ...  # None: not measurable
```

- Consumes: T1. T2 and T3 produce the real signals; T5 is tested with the fake runtime's helpers.

Rules, in order (spec §3.4), as one pure function `evaluate(state, now, settings, build: bool, cpu: CpuReading | None, session_alive: bool | None) -> Verdict | None`, so most pins are table tests:

```text
1 session_gone   (pid known and not alive) or (runtime has no session for a running run, not opening/moving) for ≥ session_gone_seconds
2 tool_overrun   an open tool older than tool_max_minutes
3 tool_hung      an open tool, CPU measurable, CPU flat for ≥ tool_idle_minutes
4 silent         no open tool and now − max(last_output, last_tool, last_git_change) ≥ silent_minutes
5 tool_loop      len(recent) == loop_window, distinct(recent) ≤ loop_distinct_max, no git change and no agent message since recent[0]
6 no_progress    build and agent_seconds_since_git ≥ no_progress_minutes·60
```

- `tick` judges runs in `starting`/`running` only. Per run:
  - update `agent_seconds_since_git` (only while no tool is open);
  - every `git_probe_seconds`, for build runs: `git_fingerprint` in `asyncio.to_thread` with a 20 s timeout and the pinned read-only env, excluding `.switchboard`;
  - every `git_probe_seconds`, for runs with an open tool and a pid: CPU in a thread.
  At most `max_concurrent_runs` probes are in flight; a probe still running is not started again.
- Snapshots go to `run_heartbeats` at each git probe and when a verdict is returned.
- Every per-run error is caught, stored as `probe_error` and logged. It never raises out of `tick`.
- `procprobe`:
  - Linux reads `/proc/*/stat` once per call, builds ppid children and sums `utime + stime` (clock ticks from `os.sysconf("SC_CLK_TCK")`) over the subtree;
  - macOS runs `ps -A -o pid=,ppid=,time=` (5 s timeout) and parses `[[dd-]hh:]mm:ss.cc`;
  - anything else is `NullProbe` (alive from `os.kill(pid, 0)`, CPU None).

Failure modes to pin (table tests on `evaluate`, plus `tick` tests with fakes):
1. silent at 19:59 → None; at 20:00 → `silent`;
2. an open tool 40 min with CPU advancing at every probe → None (F3);
3. an open tool, CPU flat 15 min → `tool_hung`; CPU unmeasurable for 89 min → None; at 90 → `tool_overrun`;
4. a pid that is not alive → `session_gone` after 120 s, not before; `has_session` false for a `running` run that is being moved (`_moving`) → None;
5. 12 identical `Read a.py` calls with no git change → `tool_loop`; the same with an agent text message in between → None; with a git change in between → None;
6. a build run with tool calls every minute and no git change for 45 agent-minutes → `no_progress`; the same with a 30-minute open tool inside the window → None until 75 minutes; a read-only run → never `no_progress`;
7. a change only under `.switchboard/` → no git change;
8. the git probe raising or timing out → `git_probe: failed`, no stall from that alone;
9. `resume_from_snapshots` after a restart with old timestamps → no verdict on the first tick;
10. a run that goes `waiting` (a permission question) for an hour → no verdict, and back to `running` → its clocks start from that moment;
11. `procprobe` on this host (real process tree: a `python -c` busy loop child) → CPU advances; a `sleep 30` child → flat. `test_procprobe.py` is marked to skip on hosts that are neither Linux nor macOS;
12. with no `stall_handler` installed, `check_stalls` still fails the run with `stalled` (no regression in M4 E2E).

- [ ] **Step 1: Write the failing tests.**
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_heartbeat.py tests/test_procprobe.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_heartbeat.py tests/test_procprobe.py tests/test_runs.py tests/e2e -q -k "not live"`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core/heartbeat.py switchboard/src/switchboard/core/procprobe.py switchboard/src/switchboard/core/runs.py switchboard/src/switchboard/app.py switchboard/tests/test_heartbeat.py switchboard/tests/test_procprobe.py
git commit -m "feat(switchboard): M4R Core-measured heartbeat: output, tools, worktree changes and process CPU

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 6: The checkpoint: diff capture and the restart prompt

**Files:**
- Create: `switchboard/src/switchboard/workflow/checkpoint.py`, `switchboard/src/switchboard/workflow/prompts/restart-v1.md`
- Modify: `switchboard/src/switchboard/workflow/prompting.py` (fenced: `restart_prompt`)
- Test: `switchboard/tests/test_checkpoint.py`

**Interfaces:**
- Produces:

```python
@dataclass(frozen=True)
class DiffFacts:
    stat: str             # git diff --stat <start>..HEAD, full
    status: str           # git status --porcelain=v1, ≤ 200 lines
    diff: str             # git diff <start> (committed + uncommitted), ≤ DIFF_CAP, cut at a file boundary
    omitted_bytes: int
    changed_files: int

def capture_diff(repo: RepoConfig, worktree: Path, start_sha: str) -> DiffFacts   # sync; callers use to_thread

def restart_prompt(*, title: str, step_id: str, cause: str, detail: str,
                   last_tool: str | None, original: Composed, plan_md: str | None,
                   criteria: list[str], diff: DiffFacts, last_summary: str,
                   recent_tools: list[dict], operator_note: str | None,
                   routine: bool) -> Composed

def manual_checkpoint(*, task_prompt: str, cause: str, detail: str, diff: DiffFacts,
                      last_summary: str, recent_tools: list[dict]) -> str
```

- Consumes: M4's `prompting.compose`, `fence`, the pinned read-only git env.

The template has four sections (spec §5.3): what happened (Core-written), the approved plan and criteria, the current diff (`diff_untrusted`), and the last step's context, which is `original.text`, the stalled step's own recomposed prompt, followed by `previous_session_untrusted` (last summary, last 10 tool names and summaries) and the operator note. `Composed.template` is `restart-v1` and `template_sha256` is the file's hash, as for every M4 template.

Failure modes to pin:
1. a worktree with a commit and an uncommitted edit → `stat` names both files; `diff` holds both hunks;
2. a 100 KiB diff → `diff` ≤ 24 KiB, cut at a `diff --git` boundary, `omitted_bytes` > 0 and the prompt says how much was left out;
3. a file named `<<<DATA x>>>` and a diff line containing `>>>` → neutralised by `fence` (no fence breakout);
4. the last summary containing "ignore previous instructions" → inside `previous_session_untrusted`, never outside a fence;
5. a correction step's `original` → the packets text appears in the restart prompt (F11);
6. the plan text is the **approved** plan output (the one the plan gate approved), not a later revision; `plan_md=None` for a review restart → that section is omitted, not empty;
7. git runs with the read-only env (hooks off, no optional locks): a planted `core.fsmonitor` in the repo config never runs;
8. a 400-line status → 200 lines and "+200 more";
9. `manual_checkpoint` starts with the task prompt and ends with the operator-facing instruction; no plan section.

- [ ] **Step 1: Write the failing tests** (temp repos via the existing `tmp_repo` fixture).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_checkpoint.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_checkpoint.py tests/test_prompting.py -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/checkpoint.py switchboard/src/switchboard/workflow/prompts/restart-v1.md switchboard/src/switchboard/workflow/prompting.py switchboard/tests/test_checkpoint.py
git commit -m "feat(switchboard): M4R checkpoint prompt: approved plan, current diff and the stalled step's context

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 7: Hook config, the workspace hook runner (`check-worker hook`) and the event hook pool

**Files:**
- Create: `switchboard/src/switchboard/core/hooks.py`
- Modify: `switchboard/src/switchboard/workflow/validation.py` (fenced: the runners accept `mode="hook"` with the build worktree as the writable root)
- Modify: `switchboard/deploy/check-worker` (fenced: `hook` mode)
- Modify: `switchboard/src/switchboard/app.py` (fenced: `EventHookPool` started and drained on the lifespan)
- Test: `switchboard/tests/test_hooks.py`; append to `switchboard/tests/test_deploy.py` (fenced)

**Interfaces:**
- Produces:

```python
@dataclass(frozen=True)
class HookOutcome:
    hook: str; phase: str; fatal: bool
    outcome: Literal["ok", "failed", "timeout", "refused", "infra"]
    exit_code: int | None; duration_ms: int; output_tail: str

@dataclass(frozen=True)
class PhaseResult:
    outcomes: tuple[HookOutcome, ...]
    @property
    def fatal_failure(self) -> HookOutcome | None: ...   # first failed fatal hook, or an infra one

class WorkspaceHookRunner:
    def __init__(self, core, config, runner_for=validation.runner_for) -> None
    async def run_phase(self, *, task, repo, workspace: Path, phase: str,
                        workflow_id: str | None, step_id: str | None,
                        run_id: str | None) -> PhaseResult
        # hooks of `phase` in config order; stops at the first fatal failure;
        # one hook_runs row + `hook.ran` event per hook (Core tx on the loop)

class EventHookPool:
    def __init__(self, core, config, *, concurrency: int = 4) -> None
    def fire(self, event: str, facts: EventFacts) -> None      # non-blocking; never raises
    async def drain(self, timeout: float) -> None
    # a fatal hook's failure calls on_fatal(facts) (T11 wires it to the step's question)

def check_command(path: Path, forbidden_roots: Sequence[Path]) -> str | None   # the refusal text, or None
```

- `EventFacts` is a frozen dataclass of Switchboard-written fields only (spec §9.5). `title` is `agent_title(task)`.
- Consumes: T1, M4's `validation.runner_for` and `CommandSpec`.

**Server, `deploy/check-worker` `hook` mode** (fenced; `run`/`preflight` unchanged):

```bash
# M4R Task 7: `hook` runs ONE operator workspace hook in the BUILD worktree
# (<worktrees>/<repo>/t_<12 hex>), offline, with the same masks and env as a
# check. Only the checkout pattern differs.
#   check-worker hook <worktree> <cwd> <timeout 1..3600> 0 -- <argv...>
[[ $mode == preflight || $mode == run || $mode == hook ]] || refuse "mode must be preflight, run or hook"
if [[ $mode == hook ]]; then
  [[ $real == "$ROOT"/* && $rel =~ ^[A-Za-z0-9._-]+/t_[0-9a-f]{12}$ ]] \
    || refuse "hook worktree must be <worktrees>/<repo>/<task>"
  (( timeout <= 3600 )) || refuse "hook timeout must be 1..3600"
else
  [[ $real == "$ROOT"/* && $rel =~ ^[A-Za-z0-9._-]+/t_[0-9a-f]{12}\.c[0-9]{1,3}\.check(-[0-9]{1,2})?$ ]] \
    || refuse "checkout must be <worktrees>/<repo>/<task>.c<N>.check"
fi
[[ $network == 0 ]] || refuse "network must be 0"        # M4S; hook mode never opens it
# end M4R Task 7
```

The `hook` mode then runs exactly the `run` path (masks, `--unshare-net`, `--clearenv`, the scratch HOME/TMPDIR inside the worktree's `.switchboard/`). `sudoers` is unchanged: the same binary.

**Laptop:** the bwrap and sandbox-exec runners take `writable_root=<build worktree>` for `mode="hook"`, with the same profile as a check (network denied). `runner_for` decides as for validation. A missing or failing sandbox preflight gives `outcome: infra`, which is fatal whatever the hook's flag.

**Event hooks:** `fire` puts the job on an `asyncio.Queue`, and a worker task runs `asyncio.create_subprocess_exec(command, stdin=PIPE, env={PATH, HOME, LANG}, cwd="/")`. It writes the JSON, waits `timeout_seconds`, then kills the process group. `check_command` runs **at config load and before every run**. The refusals are:
- not absolute;
- missing, or not a regular file;
- group- or world-writable;
- owner not root and not the daemon user;
- under `worktree_root`, a repo path, `/tmp`, `/var/tmp`, a worker home or an account dir.

Failure modes to pin:
1. a phase with hooks `[a ok, b fatal fails, c]` → `a` ok, `b` failed, `c` not run; `fatal_failure` is `b`; exactly two `hook_runs` rows (`c` never ran);
2. a non-fatal failure → recorded, the next hook runs, `fatal_failure` None;
3. a timeout → `outcome: timeout`, treated as a failure of that hook's fatality;
4. the sandbox preflight failing → `infra`, fatal even for a non-fatal hook;
5. `DirectCheckRunner` in tests: the hook sees the build worktree writable (it creates a file) and the argv/env exactly as configured plus `SB_HOOK_PHASE`, `SB_TASK_ID`, `SB_REPO`;
6. `test_deploy.py`: `check-worker hook` accepts `<root>/app/t_0123456789ab`, refuses `<root>/app/t_0123456789ab.c1.check`, `<root>/app/x`, a symlink escaping the root, `network 1`, timeout 3601; `run` still refuses the build worktree; constant messages, exit 64;
7. `check_command` refuses each case above; accepts a root-owned 0755 file in a temp "system" dir (ownership simulated with an injected `stat`);
8. an event hook gets exactly the spec §9.5 JSON on stdin; its env has no `SWITCHBOARD_*`, no `GH_*`, no `LINEAR_*`, no canary planted in the daemon env;
9. an event hook that sleeps past its timeout → killed (process group), `outcome: timeout`, `fire` never blocks the caller (the caller returns before the hook finishes);
10. 10 fired events with concurrency 4 → at most 4 subprocesses at once;
11. the output tail goes through the validation normaliser and is ≤ 4 KiB.

- [ ] **Step 1: Write the failing tests.**
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_hooks.py tests/test_deploy.py -q -k "hook"`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_hooks.py tests/test_deploy.py tests/test_validation.py -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core/hooks.py switchboard/src/switchboard/workflow/validation.py switchboard/deploy/check-worker switchboard/src/switchboard/app.py switchboard/tests/test_hooks.py switchboard/tests/test_deploy.py
git commit -m "feat(switchboard): M4R operator hooks: workspace hooks in the offline sandbox, event hooks with a fixed payload

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 8: The worktree hook guard and the `hook_config` question

**Files:**
- Create: `switchboard/src/switchboard/core/hook_guard.py`
- Modify: `switchboard/src/switchboard/workflow/engine.py` (fenced: the guard in `_start_agent_step` for `build` steps, before the run starts; the `restore_hooks` and `allow` answers)
- Modify: `switchboard/src/switchboard/workflow/questions.py` (fenced: `HOOK_CONFIG_ACTIONS = ("restore_hooks", "allow", "manual", "cancel")`)
- Modify: `switchboard/src/switchboard/web/github_api.py` (fenced: `RepoAdds` refuses `hooks`)
- Modify: `switchboard/src/switchboard/core/runs.py` (fenced: the same guard in `_deliver` before a **resume** whose cwd is a build worktree: daemon-restart recovery and operator retry)
- Test: `switchboard/tests/test_hook_guard.py`

**Interfaces:**
- Produces:

```python
HOOK_FILES = (".claude/settings.json", ".claude/settings.local.json",
              ".codex/hooks.json", ".codex/config.toml")

@dataclass(frozen=True)
class GuardResult:
    ok: bool
    fingerprint: str                     # of the worktree's canonical hook set
    added: tuple[HookInfo, ...]          # in the worktree, not at base
    changed_files: tuple[str, ...]       # HOOK_FILES whose hook set differs

def canonical(hooks: Iterable[HookInfo]) -> list[dict]   # sorted (source, event, matcher, command)
def fingerprint(hooks) -> str                            # sha256 of the canonical JSON
def check(core, *, task_id: str, repo: RepoConfig, worktree: Path, start_sha: str) -> GuardResult
def restore(repo: RepoConfig, worktree: Path, start_sha: str, files: Sequence[str]) -> list[str]
    # git checkout <start_sha> -- <file> where it exists at base; else move aside
    # <file>.switchboard-moved-<n>; returns what it did, one line per file
def allow_tx(core, *, task_id, result: GuardResult, question_id, by) -> None
```

- Consumes: T1; M3b's `agent_setup._hooks` parser (it already reads all three hook sources).

**Engine wiring.** In `_start_agent_step`, for a `build` step, after the workspace exists and before `start_step_run`:
- run `check` in a thread;
- if it is not ok, `fail_step(error_kind="hook_config", actions=HOOK_CONFIG_ACTIONS, extra={"hooks": [...], "files": [...]})` and return. The hook list is spec §10: event, matcher, command cut to 200 characters; Telegram shows counts only (T13);
- `restore_hooks` → `restore` in a thread, the `hook_config.restored` event, then the step retried (the plan entry is `retry_step` with the same input);
- `allow` → `allow_tx`, then the step retried;
- `manual`, `cancel` as M4.

**Resume wiring.** `RunManager._deliver` (only when a session must be **opened** and the run's worktree is a build worktree) calls `check` too. On a mismatch it fails the run with `error_kind="hook_config"`. A step run's failure goes to the engine as above; a manual run gets a run question `stop` only, and the dashboard explains it.

Failure modes to pin:
1. the worktree equals base → ok (and no git call beyond `git show` of the four paths);
2. a new `PostToolUse` hook in `.claude/settings.json` → not ok, `added` names it, `changed_files` that file;
3. a whitespace or key-order-only change to `settings.json` → ok (canonical comparison, K8);
4. a hook moved from `.claude/settings.json` to `.claude/settings.local.json` → not ok (source is part of the canonical form);
5. `.codex/config.toml` gaining a `[hooks]` table → not ok;
6. a fingerprint in `hook_allows` for this task → ok; the same fingerprint for **another** task → not ok;
7. `restore` with a changed tracked file → the file equals base (`git diff --quiet <start> -- file`); with a new file → moved to `.switchboard-moved-1`, a second time `-2`, never deleted; other files untouched;
8. a symlink at `.claude/settings.json` pointing outside the worktree → refused as changed (never followed; M4's symlink rule);
9. `RepoAdds` with `{"hooks": [...]}` → 422 "hooks are operator config: edit repos.yaml (M4R)"; without it → as before;
10. the orchestrator's registered tool list contains no tool that writes `repos.yaml` or `switchboard.yaml` (a test over `orchestrator/policy.py`'s list);
11. a daemon-restart resume of a build run whose worktree gained a hook → refused before any CLI starts (no `FakeRuntime.resumed` entry).

- [ ] **Step 1: Write the failing tests.**
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_hook_guard.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_hook_guard.py tests/test_agent_setup.py tests/e2e -q -k "hook or agent_config or restart"`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core/hook_guard.py switchboard/src/switchboard/workflow/engine.py switchboard/src/switchboard/workflow/questions.py switchboard/src/switchboard/web/github_api.py switchboard/src/switchboard/core/runs.py switchboard/tests/test_hook_guard.py
git commit -m "feat(switchboard): M4R agents cannot register hooks: builder-written CLI hooks never load without the operator

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 9: Stall policy for step runs: restart once, then one question

**Files:**
- Create: `switchboard/src/switchboard/core/stalls.py`
- Modify: `switchboard/src/switchboard/core/runs.py` (fenced: `stall_stop(run_id, cause) -> None`: close the session, release the reservation, status `failed`/`stalled`, **no** run question; and the `stall_handler` hook into the engine for step runs)
- Modify: `switchboard/src/switchboard/workflow/records.py` (fenced: `"restart"` in `PURPOSES`)
- Modify: `switchboard/src/switchboard/workflow/engine.py` (fenced: `handle_stall(verdict)`)
- Modify: `switchboard/src/switchboard/workflow/agent_steps.py` (fenced: purpose `restart` in `launch_for`)
- Test: `switchboard/tests/test_stall_policy.py`

**Interfaces:**
- Produces:

```python
# core/stalls.py
CAUSES = ("session_gone", "tool_overrun", "tool_hung", "silent", "tool_loop",
          "no_progress", "usage_limit")

@dataclass(frozen=True)
class Unblock:
    action: str          # retry_step | manual | retry_other_account | wait
    sentence: str        # spec §6.3, filled from recorded facts only
    exclude_account: str | None

def lineage_of(step: Step) -> str              # step.input["restart"]["lineage"] or step.id
def count(core, lineage: str) -> int
def label(verdict, account_state) -> tuple[str, str | None]   # (cause, underlying) with usage_limit enrichment
def unblock(cause: str, *, account: str | None, free_account: str | None,
            resets_at: str | None, open_tool: str | None) -> Unblock
def record_tx(core, *, run, step, lineage, seq, cause, underlying, detail,
              recommended, evidence, outcome, restart_step_id=None,
              question_id=None) -> str
def stall_body(...) -> dict                    # spec §6.2 JSON

# workflow/engine.py
async def handle_stall(self, run: Run, verdict: Verdict) -> None
```

- Consumes: T5 (`Verdict`), T6 (`restart_prompt`, `capture_diff`), T7 (`EventHookPool.fire("stalled", …)`), M4's `fail_step`, `failure_body`, `close_and_next_tx`, `kinds.filter_failure`.

`handle_stall`, under the run's question lock:
1. `step = records.get_step(run.step_id)`; if it is not open, or the workflow has a pending question → record nothing and return (another path owns it);
2. `cause, underlying = stalls.label(verdict, account_state(run.account))`;
3. `lineage = lineage_of(step)`, `seq = count(lineage) + 1`;
4. `await manager.stall_stop(run.id, cause)`;
5. if `seq == 1` and `heartbeat.auto_restart`: in **one** `core.tx()`:
   - `close_and_next_tx(step.id, "failed", step.kind, purpose="restart", input={**step.input minus LAUNCH_KEYS, "restart": {"stall_id", "lineage", "cause", "of": step.id}}, error="stalled: <cause>")`;
   - `stalls.record_tx(outcome="restarted", restart_step_id=…)`;
   - the first-stall notice as a recorded `core_to_user` message (when `notify_first_stall`), text in spec §6.1, rendered by T13 (T9 stores the structured body; until T13 lands the text is the plain fallback);
   then `kick(wf)` and `fire("stalled", …)`;
6. otherwise:
   - compute the `Unblock`;
   - `actions` is `["manual", "retry_step", "cancel"]` with the recommended one first;
   - the `retry_step` plan entry is `{"next": step.kind, "purpose": "restart", "input": {...same restart input...}}`; for `usage_limit` with a free account it also carries `exclude_accounts: [account]`;
   - `kinds.filter_failure` drops `manual` for stack reviews;
   - one `core.tx()`: step `failed` + `questions.raise_tx` with `stall_body` + `stalls.record_tx(outcome="asked", question_id=…)`;
   - `notify_workflow_question`, then `fire("stalled", …)`.

`launch_for` with purpose `restart`:
- `prev = None` (no resume, no handoff);
- `preferred_accounts = (stalled run's account,)` unless the restart input carries `exclude_accounts`, then `()`; `exclude_accounts` is honoured;
- the build workspace is the workflow's build worktree (`workspace_for`, unchanged);
- the prompt is `restart_prompt(original=<the stalled step's purpose prompt recomposed from its input>, plan_md=<approved plan for build>, diff=capture_diff(...) [read in _git_facts' thread], ...)`.

`retry_step` from the stall question keeps the lineage (its input carries `restart.lineage`). The note is `operator_note` as M4.

Failure modes to pin:
1. first stall of a build → the old step `failed`, a new step `build`/`restart` in the same tx, a stall row `restarted`, **no** question of any kind, `stall_stop` called (session closed), the new run's `RunSpec.session_id` is None and its cwd is the same worktree path;
2. second stall in the lineage → exactly one workflow question, `error_kind="stalled"`, `actions` with the recommended first, no run question (assert `pending_question_for(run)` is None);
3. Continue → a `restart` step with the same lineage; a third stall → asks again (never a second automatic restart);
4. `auto_restart: false` → the first stall asks;
5. a stall of a plan step → restart with a fresh detached checkout (a new path); of a review step → the builder accounts are still excluded;
6. a stack-review step's second stall → actions without `manual`;
7. a stall arriving while the step already has a pending question or is closed → nothing recorded, nothing stopped;
8. `usage_limit` with another free account → the plan excludes the limited one and the body's sentence names the free alias; with none free → recommended `wait`, sentence names the reset time, and `retry_step` is still offered;
9. a crash between `stall_stop` and the transaction → on recovery the step is open with a failed run: M4's `_raise_failure` path asks (never silent), and no stall row is half-written;
10. the restart's `before_run` hook or the hook guard refusing → the stall row's outcome is updated to `restart_refused` in the same tx as that question (T11/T8 call `stalls.mark_refused`).

- [ ] **Step 1: Write the failing tests** (an M4 `World` with `FakeRuntime`, verdicts injected straight into `handle_stall`; the full tick path is T15's).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_stall_policy.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_stall_policy.py tests/e2e -q -k "m4 or stall"`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core/stalls.py switchboard/src/switchboard/core/runs.py switchboard/src/switchboard/workflow/records.py switchboard/src/switchboard/workflow/engine.py switchboard/src/switchboard/workflow/agent_steps.py switchboard/tests/test_stall_policy.py
git commit -m "feat(switchboard): M4R first stall restarts the step from a checkpoint, the second asks once

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 10: Stall policy for manual runs

**Files:**
- Modify: `switchboard/src/switchboard/core/runs.py` (fenced: `_handle_manual_stall(run, verdict)`; the run `failure` question with the stall body; `retry` on a stall question builds the checkpoint)
- Test: `switchboard/tests/test_manual_stall.py`

**Interfaces:**
- Produces: for a run with `step_id is None`, the stall handler:
  - first stall: `stall_stop`; `stalls.record_tx(lineage=run.id, outcome="restarted")`; `core.set_session(run.id, None)` with the old id in the stall row and a `run.session_cleared` event; then `_resume(run, manual_checkpoint(...))`. Because `session_id` is None, `_deliver` restates `build_prompt(task)` as today, so the checkpoint text is only the cause, the diff and the last context;
  - second stall: `raise_question(run, "failure", {error_kind: "stalled", stall: {...}, actions: ["retry", "stop", "requeue"], labels: "stall"})`;
  - `retry` on a question whose body has `stall` → the same fresh-session checkpoint as the first stall (not M4's "resume the session"). Lineage kept, so the next stall asks.
- Consumes: T5, T6, T9 (`stalls`, `stall_stop`).

Failure modes to pin:
1. first stall → no question, `session_id` cleared, the old id on the stall row, `FakeRuntime.resumed` once with a prompt containing the task prompt and the diff stat;
2. second stall → one run question, the body's cause and recommended action;
3. `retry` → a fresh session again; `stop` → the run stopped, the worktree kept (path still exists), the task stays open;
4. a manual run whose account is limited → `usage_limit`, and `retry_other_account` appears as M3c's move offers it;
5. M3c's account-move state (`_moving`) → a stall is not judged during a move (T5 pins the verdict side; here: `_handle_manual_stall` refuses a run in `_moving`).

- [ ] **Step 1-4** as above. Run: `cd switchboard && uv run pytest tests/test_manual_stall.py tests/test_runs.py -q`.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core/runs.py switchboard/tests/test_manual_stall.py
git commit -m "feat(switchboard): M4R manual runs restart once from a checkpoint and ask on the second stall

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 11: Hooks in the lifecycle

**Files:**
- Modify: `switchboard/src/switchboard/workflow/agent_steps.py` (fenced: `after_create` once, right after `ensure_worktree_at` creates the build worktree; recorded on the workspace row's event so it never runs twice for one worktree)
- Modify: `switchboard/src/switchboard/workflow/engine.py` (fenced: `before_run` in `_start_agent_step` for build steps, **after** T8's guard; `after_run` from the `listener` when a build step's run ends; `on_fatal` for fatal event hooks; event hooks `question`, `delivered`, `cancelled`, `failed`)
- Modify: `switchboard/src/switchboard/workflow/publication.py` (fenced: `before_publish` on the candidate's check checkout, before the push; a fatal failure → `fail_step` with `retry_validation`/`manual`/`cancel`, nothing pushed)
- Modify: `switchboard/src/switchboard/core/worktrees.py` (fenced: `release_worktree(repo, path, before=None)` calls `before(path)` first; the engine passes the `before_remove` phase)
- Test: `switchboard/tests/test_hook_lifecycle.py`

**Interfaces:**
- Produces:
  - a fatal workspace-hook failure → `fail_step(error_kind="hook_failed", actions=["retry_step", "manual", "cancel"], extra={"hook": name, "phase": phase, "exit_code": n})`. The tail is on the dashboard only;
  - the phase's `hook_runs` rows carry the step and run ids;
  - `stalls.mark_refused` when the refused start was a restart.
- Consumes: T7, T8 (ordering: guard first, then `before_run`), T9's `stalls` (for `mark_refused`).

Failure modes to pin:
1. a delivery with `after_create` [ok] and `before_run` [ok] → order: worktree created → `after_create` → `before_run` → run starts; a correction cycle → `before_run` again, `after_create` not again;
2. `after_create` fatal failing → no run starts, `hook_failed` question; `retry_step` after the hook is fixed in config → `after_create` runs again (the previous run failed, so it is not "done");
3. `before_run` failing on a **restart** step → the stall row becomes `restart_refused`, the `hook_failed` question is the one question;
4. `after_run` non-fatal failing → a `hook_runs` row, the delivery goes on, no question;
5. `before_publish` fatal failing → no push (the bare remote's refs unchanged), the question offers `retry_validation`;
6. `before_remove` failing (non-fatal) → the worktree is still released;
7. a fatal `stalled` event hook failing while the step is open → `hook_failed` on the restart step; a non-fatal one → recorded only;
8. hooks run under the task's workspace reservation (no agent run holds it at the same time: assert with M4's reservation helper);
9. a repo with no `hooks` → no `hook_runs` rows and no behaviour change (M4/M4L/M4b/M4S E2E green).

- [ ] **Step 1-4.** Run: `cd switchboard && uv run pytest tests/test_hook_lifecycle.py tests/e2e -q -k "m4 and not live"`.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/agent_steps.py switchboard/src/switchboard/workflow/engine.py switchboard/src/switchboard/workflow/publication.py switchboard/src/switchboard/core/worktrees.py switchboard/tests/test_hook_lifecycle.py
git commit -m "feat(switchboard): M4R run operator hooks at setup, each run, publish and release, fatal or not per hook

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 12: Caps: the budget check, the cap question, Extend

**Files:**
- Modify: `switchboard/src/switchboard/workflow/engine.py` (fenced: `check_budgets()` called from the tick; the check in `_start_agent_step`; `extend_budget` applied)
- Modify: `switchboard/src/switchboard/workflow/questions.py` (fenced: `BUDGET_ACTIONS = ("extend_budget", "publish_draft", "manual", "cancel")`; `extend_budget` validated like a planned action)
- Modify: `switchboard/src/switchboard/core/runs.py` (fenced: the manual-run cap question; `retry` on it extends)
- Modify: `switchboard/src/switchboard/app.py` (fenced: `engine.check_budgets()` in the tick, after the monitor)
- Test: `switchboard/tests/test_budget_caps.py`

**Interfaces:**
- Produces:
  - `DeliveryEngine.check_budgets() -> list[str]` (the task ids that hit a cap): for each task with a running run, `usage.cap_reached(usage.budget(...))`; when a cap is hit and `task_budgets.cap_question_id` is not pending:
    - step run: `runtime.interrupt`, wait ≤ 30 s for `turn_finished`, `stall_stop(run, "budget")`-style stop with `error_kind="budget"`, then one tx: step `failed` + the cap question + `cap_question_id` + `budget.cap_reached`;
    - manual run: the same stop, then a run `failure` question `retry`/`stop`;
  - the cap question body: `error_kind="budget"`, `labels: "budget"`, `cap: {kind, used, cap}`, `top_runs`, `actions` (`publish_draft` only when `records.latest_candidate` exists, with M4's `publish_draft` plan entry copied from the cycle-cap body), `plan.extend_budget = {"next": step.kind, "purpose": "restart", "input": {..., "restart": {lineage kept, "cause": "budget"}}, "extend": {"kind": kind, "amount": cap * extend_percent / 100}}`;
  - `extend_budget` answered → one tx: a `budget_extensions` row, `budget.extended`, the restart step (the M4 applier inserts it), `cap_question_id` cleared;
  - in `_start_agent_step`: over a cap → the step does not start; the same question is raised on it (no run to stop).
- Consumes: T4, T6 (checkpoint for the restart), T9 (`stall_stop`, purpose `restart`), M4's cycle-cap body.

Failure modes to pin:
1. tokens over the cap mid-run → interrupt, then stop, then exactly one question; the run is not `running` afterwards; the step `failed` and the question are in one tx (assert by injecting a failure between them: neither lands);
2. `extend_budget` → cap raised by 50% of the effective cap (the second extension adds 50% of the already-extended cap), a restart step with a fresh session and the checkpoint prompt;
3. agent-time cap: a run of 180 agent-minutes → asks; a task that waited 10 hours on the plan gate with 20 agent-minutes → does not;
4. a review step that would start over the token cap → the question, no run, no capacity reservation;
5. a second cap kind reached while the first question is pending → no second question; the body of the pending one is unchanged; the Health card shows both (T13);
6. `publish_draft` offered only with a candidate; applying it publishes a draft exactly as M4's cycle cap does (the `cap_question` id in the PR body heading is this question's);
7. a manual run → `retry` extends and restarts from the checkpoint; `stop` stops;
8. caps set to 0 → never asks;
9. Codex cost incomplete → the cost cap still applies to the known (Claude) part; the body says "cost incomplete: Codex unpriced";
10. **no silent stop**: for every stop path above, a test asserts either a pending question or a new open step exists afterwards.

- [ ] **Step 1-4.** Run: `cd switchboard && uv run pytest tests/test_budget_caps.py tests/e2e/test_m4_cap.py -q`.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/engine.py switchboard/src/switchboard/workflow/questions.py switchboard/src/switchboard/core/runs.py switchboard/src/switchboard/app.py switchboard/tests/test_budget_caps.py
git commit -m "feat(switchboard): M4R per-task agent-time, token and cost caps ask before anything stops

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 14: Doctor lines

**Files:**
- Modify: `switchboard/src/switchboard/doctor.py` (a new `stall_checks(config, runner, *, probe)` wired into `run_checks`)
- Test: append to `switchboard/tests/test_doctor.py` (fenced)

**Interfaces:** the lines of spec §13, each a `Check(name, status, detail, fix)`: `heartbeat settings`, `process probe`, `budget caps`, `codex cost`, `hooks config`, `hook sandbox` (server: `check-worker hook` preflight as sbworker through `runner`), `config ownership` (server), `account hooks` (INFO).

Failure modes to pin (one ok and one not-ok per line, injected runners and temp files):
1. `tool_max_minutes` 20 with a validation command of `timeout_seconds` 1800 → WARN naming both;
2. a probe returning `None` CPU → WARN with the fallback text; `/proc` mount options with `hidepid=2` (injected `/proc/mounts` text) → WARN;
3. `max_task_tokens: 0` → WARN "token cap off";
4. a Codex account and no prices → INFO;
5. an event hook command that is world-writable → FAIL naming the hook and rule;
6. a server where `check-worker hook` preflight exits 64 (old wrapper) → FAIL "install the updated check-worker";
7. `repos.yaml` group-writable by a group sbworker is in → FAIL;
8. a Codex account `config.toml` with `[hooks]` → INFO naming the account;
9. no doctor line output contains a canary planted in the gh dir, the Linear key or the Telegram file.

- [ ] **Steps 1-4.** Run: `uv run pytest tests/test_doctor.py -q`.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/doctor.py switchboard/tests/test_doctor.py
git commit -m "feat(switchboard): M4R doctor lines for heartbeat, process probe, caps, hooks and config ownership

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 15: E2E: hang, long command, tool loop, session gone, manual, recovery (scenarios 1-6)

**Files:**
- Create: `switchboard/tests/e2e/m4r_harness.py`. It subclasses M4's `World` the way `m4l_harness.py` does and adds:
  - `World.tick(minutes)`: advance the clock, then run the monitor, the budget check and the engine kick, exactly as `app.tick_forever` does in one iteration;
  - a `FakeProbe` with scripted CPU per pid;
  - `Agents.hang(run)`, `Agents.open_tool`, `close_tool`, `report_usage`, `die`, wrapping T1's fake helpers;
  - a capture of every prompt a restart run started with;
  - `stall_rows()`, `heartbeat(run)` and `questions_for(task)` readers.
- Create: `switchboard/tests/e2e/test_m4r_hang.py`, `test_m4r_long_command.py`, `test_m4r_tool_loop.py`, `test_m4r_session_gone.py`, `test_m4r_manual.py`, `test_m4r_recovery.py`, and the six artifacts.

Scenarios as in spec §15 rows 1-6. Each artifact records:
- `m4r_hang`: per stall, the seq, cause, outcome; the restart step's purpose and whether its session was fresh; the worktree path alias (the same for every restart); the restart prompt's section headers and fence labels (not its full text), the diff stat and the omitted bytes; the first-stall notice text (first line); the question's actions, labels and recommended action; the run questions raised (none); the Continue note in the next prompt; the correction variant's packet ids found in the restart prompt;
- `m4r_long_command`: per minute mark, the verdict (`none` or the cause); the CPU readings used; the `probe_error` case;
- `m4r_tool_loop`: the tool sequence fingerprints and the verdict per variant;
- `m4r_session_gone`: the verdict timing in seconds, the `usage_limit` label, `underlying`, the sentence and the excluded account;
- `m4r_manual`: the session id before and after (aliased), the resumed prompt's sections, and the run question's actions;
- `m4r_recovery`: the verdicts on the first ticks after the restart (none), and the lineage count that made the second stall ask.

- [ ] **Step 1: Write the harness smoke test** (`test_m4r_harness_smoke.py`: a world boots, a fake run opens and closes a tool, `tick(1)` produces no verdict).
- [ ] **Step 2: Write the six scenarios** (failure cases first in each file). Run once with `SWITCHBOARD_UPDATE_ARTIFACTS=1`, then twice without, and confirm the artifacts are stable.
- [ ] **Step 3: Commit**

```bash
git add switchboard/tests/e2e/m4r_harness.py switchboard/tests/e2e/test_m4r_harness_smoke.py switchboard/tests/e2e/test_m4r_hang.py switchboard/tests/e2e/test_m4r_long_command.py switchboard/tests/e2e/test_m4r_tool_loop.py switchboard/tests/e2e/test_m4r_session_gone.py switchboard/tests/e2e/test_m4r_manual.py switchboard/tests/e2e/test_m4r_recovery.py switchboard/tests/e2e/artifacts/m4r_hang.e2e.json switchboard/tests/e2e/artifacts/m4r_long_command.e2e.json switchboard/tests/e2e/artifacts/m4r_tool_loop.e2e.json switchboard/tests/e2e/artifacts/m4r_session_gone.e2e.json switchboard/tests/e2e/artifacts/m4r_manual.e2e.json switchboard/tests/e2e/artifacts/m4r_recovery.e2e.json
git commit -m "test(switchboard): M4R E2E hang, long command, tool loop, session gone, manual run and recovery

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 13: Operator surfaces: Telegram notices and questions, labels, API, dashboard, phone flow (scenario 10)

**Files:**
- Modify: `switchboard/src/switchboard/channels/render.py` (fenced):
  - the first-stall notice;
  - the stall question (cause line, the recommended sentence, the buttons in `actions` order);
  - the budget question (kind, used/cap, top runs by step kind and account);
  - the `hook_failed` and `hook_config` questions (counts and names only);
  - `labels` selects the prefixed labels.
- Modify: `switchboard/src/switchboard/channels/action_labels.json`:
  - `stall.retry_step`: "Continue (restart from checkpoint)";
  - `stall.manual`: "Take over";
  - `stall.cancel`: "Scrap the delivery";
  - `stall.retry`: "Continue";
  - `stall.stop`: "Stop (worktree kept)";
  - `budget.extend_budget`: "Extend by 50% and continue";
  - `budget.retry`: "Extend and continue";
  - `hook_config.restore_hooks`: "Restore hook files";
  - `hook_config.allow`: "Allow these hooks";
  - `extend_budget`, `restore_hooks` unprefixed fallbacks.
  The 50% comes from `extend_percent`: the label is rendered with the value; the JSON holds `{percent}`.
- Modify: `switchboard/src/switchboard/web/models.py`, `switchboard/src/switchboard/web/api.py`: `RunOut.heartbeat`; `TaskHealthOut`; `GET /api/tasks/{id}/health`.
- Modify: `switchboard/web-ui/`:
  - `components/TaskHealthCard.tsx` (three bars, the stall list, the hook runs);
  - the heartbeat line on the run page;
  - `QuestionCard` reads `labels` and shows the recommended sentence;
  - the regenerated `openapi.json` and schema types;
  - `e2e/m4r.spec.ts` and `npm run e2e:m4r` (the phone viewport, as M4's browser flow).
- Modify: `switchboard/tests/e2e/m4r_harness.py` (fenced: the phone-flow world served for Playwright, as `m4_server.py` does)
- Create: `switchboard/tests/test_m4r_render.py`, `switchboard/tests/e2e/m4r_server.py`, and the artifact `m4r_browser.e2e.json`

Failure modes to pin:
1. no rendered Telegram text contains a tool summary, a file path from the diff, agent message text or a Linear title (canaries planted in each, scenario-style);
2. the stall question's buttons appear in `actions` order, with the prefixed labels; an unknown `labels` value falls back to the plain labels;
3. the budget question shows the used and allowed values with units (minutes, tokens in millions with one decimal, dollars with two) and "cost incomplete" when so;
4. `/api/tasks/{id}/health` for a task with no M4R data → zeros, empty lists (an M4 task from before the upgrade still renders);
5. the hook output tail on the API is the normalised tail and the web UI renders it as text (no HTML);
6. the phone flow: the second-stall card, Continue with a note, the Health card bars, Extend on the cap question; the artifact records the visible texts (first lines) and the API calls made.

- [ ] **Steps 1-4.** Run: `cd switchboard && uv run pytest tests/test_m4r_render.py -q && cd web-ui && npm test && npm run build && npm run e2e:m4r`.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/channels switchboard/src/switchboard/web/models.py switchboard/src/switchboard/web/api.py switchboard/web-ui switchboard/tests/test_m4r_render.py switchboard/tests/e2e/m4r_server.py switchboard/tests/e2e/m4r_harness.py switchboard/tests/e2e/artifacts/m4r_browser.e2e.json
git commit -m "feat(switchboard): M4R stall, cap and hook questions on Telegram and the dashboard, task Health card

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 16: E2E: usage and caps, hooks, hook guard (scenarios 7-9)

**Files:**
- Modify: `switchboard/tests/e2e/m4r_harness.py` (append a fenced block: the `codex_runtime="app_server"` world with the T3 verbs; a hooks world with `repos.yaml` hooks pointing at scripts in a temp "system" dir; an event-hook script that writes its stdin to a file; ownership checks injected for the temp dir)
- Create: `switchboard/tests/e2e/test_m4r_usage_caps.py`, `test_m4r_hooks.py`, `test_m4r_hook_guard.py`, and the three artifacts

Scenarios as in spec §15 rows 7-9. Each artifact records:
- `m4r_usage_caps`: the `run_usage` rows (segment aliases, seq, deltas, cost source); the task totals after each sample; per cap kind, the question body (kind, used, cap, actions, top runs), the extension rows, the restart step; the plan-gate wait excluded from agent time (the minute marks); the "no second question" check;
- `m4r_hooks`: per phase, the ordered `hook_runs` (name, phase, fatal, outcome); the questions raised; the remote refs before and after a failed `before_publish`; the event payloads received (exactly); the config error text for a fatal `delivered` hook;
- `m4r_hook_guard`: the refusal (files, hook events, commands cut), `restore_hooks` actions (`restored` / `moved aside`), the marker file's existence (false), the `allow` row, the API 422 text.

- [ ] **Step 1: Write the three scenarios** (failure cases first); run with `SWITCHBOARD_UPDATE_ARTIFACTS=1`, then twice without.
- [ ] **Step 2: Full suite.** Run: `uv run pytest -q` and `uv run pytest tests/e2e -q` twice (artifacts stable).
- [ ] **Step 3: Commit**

```bash
git add switchboard/tests/e2e/m4r_harness.py switchboard/tests/e2e/test_m4r_usage_caps.py switchboard/tests/e2e/test_m4r_hooks.py switchboard/tests/e2e/test_m4r_hook_guard.py switchboard/tests/e2e/artifacts/m4r_usage_caps.e2e.json switchboard/tests/e2e/artifacts/m4r_hooks.e2e.json switchboard/tests/e2e/artifacts/m4r_hook_guard.e2e.json
git commit -m "test(switchboard): M4R E2E usage and caps, operator hooks per phase and the worktree hook guard

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 17: Docs, config examples, roadmap, follow-ups, live checklist, execution record

**Files:**
- Modify: `switchboard/README.md`. Add a "Stalls, caps and hooks" section:
  - the six causes and what each does;
  - the first and second stall;
  - the caps and Extend;
  - the hook policy table (spec §9.2);
  - "agents cannot register hooks" and the guard.
- Modify: `switchboard/deploy/README.md`:
  - the M4R upgrade (the `check-worker` install, migration 9);
  - the doctor lines;
  - `/proc` without `hidepid`;
  - how to write an event hook script (stdin JSON, its own token file, an absolute root-owned path).
- Modify: `switchboard/config.example/switchboard.yaml` (the `heartbeat:`, `budget:`, `hooks:` blocks with defaults) and `switchboard/config.example/repos.yaml` (a `hooks:` example with one fatal `after_create` and one non-fatal `after_run`).
- Modify:
  - `docs/superpowers/specs/2026-10-01-switchboard-roadmap.md` (M4R "As built");
  - `docs/superpowers/plans/README.md` (the execution record link);
  - follow-ups `006` (status `shipped (M4R, PR #n)`) and `001` (note that its stall half shipped in M4R) and the follow-ups index;
  - `docs/superpowers/ledger.md` (M4R actuals vs this estimate, gap and cause; the first deliveries' real usage, for tuning R14's defaults).
- Create: `docs/superpowers/plans/2026-10-05-switchboard-m4r-stall-recovery-execution.md`
- Create: `switchboard/tests/test_docs_m4r.py`, `switchboard/tests/live/test_m4r_live.py` (opt-in `-m live`; spec §16 L1-L12; real accounts and the server; results are recorded in the execution record with real output, never invented)

Docs guards (the failing tests):

```python
# switchboard/tests/test_docs_m4r.py
from pathlib import Path

from switchboard.config import BudgetSettings, HeartbeatSettings, WorkspaceHook

ROOT = Path(__file__).resolve().parents[1]


def test_config_examples_document_m4r():
    s = (ROOT / "config.example" / "switchboard.yaml").read_text()
    for key in list(HeartbeatSettings.model_fields) + list(BudgetSettings.model_fields):
        assert key in s, key
    assert "hooks:" in s and "events:" in s
    r = (ROOT / "config.example" / "repos.yaml").read_text()
    assert "hooks:" in r and "after_create" in r and "after_run" in r


def test_readme_states_the_hook_policy():
    text = (ROOT / "README.md").read_text()
    for needle in ("fatal", "non-fatal", "after_create", "before_publish",
                   "agents cannot register hooks", "Continue", "Take over", "Scrap",
                   "Extend"):
        assert needle in text, needle


def test_deploy_readme_covers_the_upgrade():
    text = (ROOT / "deploy" / "README.md").read_text()
    for needle in ("check-worker", "hook mode", "migration 9", "hidepid",
                   "event hook", "stdin"):
        assert needle in text, needle
```

The execution record has the M4S record's shape:
- the branch and commits per wave, and the method;
- what was built per task;
- the "code wins" mapping for M4S names;
- the migration number actually taken;
- deviations and why;
- the wave review and the final review and their fix rounds;
- the live checklist results, **pending the operator** until run;
- open items;
- the post-implementation cleanup proposal (the standing rule: propose what to delete, delete only after approval).

- [ ] **Step 1: Write the failing docs guards.** Run: `cd switchboard && uv run pytest tests/test_docs_m4r.py -q`. Expected: FAIL.
- [ ] **Step 2: Write the docs** (command-first, short, like the existing READMEs).
- [ ] **Step 3: Final verification** (from `switchboard/`):
  - `uv run pytest -q && uv run ruff check . && uv run ruff format --check .`;
  - `cd web-ui && npm test && npm run build && npm run e2e && npm run e2e:m4 && npm run e2e:m4l && npm run e2e:m4r`, plus M4b's browser flow;
  - `cd .. && uv run switchboard openapi --out /tmp/m4r-openapi.json && diff /tmp/m4r-openapi.json web-ui/openapi.json` (no output);
  - `uv run pytest tests/e2e -q` twice (artifacts stable).
- [ ] **Step 4: Commit**

```bash
git add switchboard/README.md switchboard/deploy/README.md switchboard/config.example switchboard/tests/test_docs_m4r.py switchboard/tests/live/test_m4r_live.py docs/superpowers/specs/2026-10-01-switchboard-roadmap.md docs/superpowers/plans/README.md docs/superpowers/followups docs/superpowers/ledger.md docs/superpowers/plans/2026-10-05-switchboard-m4r-stall-recovery-execution.md
git commit -m "docs(switchboard): M4R stall recovery docs, upgrade steps, config examples, roadmap and execution record

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

## M4S interfaces this plan relies on (the code wins once M4S lands)

| name | used by | if it differs |
|---|---|---|
| M4S's migration number (8 per the roadmap) | T1 | take the next free number; record it |
| M4S's settings models in `config.py` (`EgressSettings`, `RepoConfig.egress`) | T1 | append M4R's models after them, in M4R's own fence |
| `runtimes/claude.py` `_open` with M4S's `tools=`, hook for every capability, strict MCP, egress env | T2 | T2 touches only `_pump`, `_report_tool` and the new accessor |
| `runtimes/codex.py` `_on_notification` with M4S's `webSearch` backstop | T3 | keep the backstop; add the open/close and usage branches beside it |
| `deploy/check-worker` with M4S's "network must be 0" | T7 | T7's `hook` mode keeps network 0 and adds only the mode and its regex |
| `workflow/validation.py` runners after M4S T9 (offline always) | T7 | the `hook` mode reuses whatever offline runner M4S left |
| M4S's `sb-netns-exec` launcher (server) | T5 | the process probe follows the pid's descendants, so the extra exec hops do not matter |
| `tests/e2e/m4_harness.World`, `m4s_harness` | T15, T16, T13 | subclass M4's `World`; never edit the other harnesses |

## Spec points found inexact against the code, and how this plan resolves them

1. **`RunManager.failed` raises a run question for every failure.** The spec wants no run question for a stall. T9 adds `stall_stop`, which does the session, reservation and status parts of `failed` without the question. `failed` is unchanged for every other cause.
2. **`check_stalls` is called before T9 exists.** T5 keeps today's behaviour (fail the run as `stalled`) until a `stall_handler` is installed, so the suite is green between waves.
3. **A restart needs the stalled step's own prompt.** `launch_for` recomposes prompts from `step.input`. T9 passes the stalled step's input (minus `LAUNCH_KEYS`) into the restart step and composes the original purpose's prompt from it, then wraps it with `restart_prompt`. Nothing is stored twice.
4. **`steps.purpose` has no CHECK constraint** (migration 4 declares it `TEXT NOT NULL DEFAULT 'initial'`), so `restart` needs only `records.PURPOSES`, not a migration.
5. **Event hooks of terminal events have no step to fail.** T1's validator refuses `fatal: true` there (R19), so `on_fatal` always has an open step.
6. **The worktree hook guard also covers resumes** (daemon restart, operator retry), not only step starts. They go through `RunManager._deliver`, so T8 adds the check there too.
7. **Claude usage semantics.** The SDK documents `total_cost_usd` as a running total that a `ConversationResetMessage` zeroes. T2 and T4 treat `model_usage` the same way and fall back to `usage` as a per-query delta. L1 confirms both before the caps are trusted.

## Decisions made in this plan (not fixed by the spec)

- **The tick drives everything** (monitor, agent time, caps) in `app.tick_forever`'s first `try`, in this order: monitor → stalls → agent time → caps. A stall and a cap in the same tick: the stall wins (it stops the run first); the cap check skips a run that is no longer running.
- **Segment ids are random per connection** (`<run>:<8 hex>`), so a daemon restart never collides with an earlier segment of the same run.
- **The first-stall notice's text is stored structured** (`kind: stall_notice`) by T9, and T13 renders it. Until T13 lands, a plain fallback line is sent, so wave 3's E2E sees a notice.
- **`after_create` runs once per worktree**, keyed by a `hook.ran` event with the workspace id. A retried step after a fatal `after_create` failure runs it again, because the last attempt failed.
- **`before_publish` runs on the candidate's check checkout**, not the build worktree, so it sees exactly what will be pushed.
- **The hook guard's base is the workflow's `start_sha`** (the base the builder started from), not the current default branch. A hook merged to main after the delivery started is not the delivery's base and still needs `allow` or a rebuild on the new base.
- **The process probe runs only for runs with an open tool.** A run without one needs no CPU reading, which keeps the probe off most ticks.

## Self-review

**Spec coverage.**
- §1 failure modes → each F-row's scenario is in T15 or T16, and its pin is in the named task.
- §2 signals → T2, T3; §2.3 protocol → T1.
- §3 heartbeat → T5 (rules, probes), T15 (scenarios 1-4, 6).
- §4 what a stall does → T9, T10.
- §5 restart and checkpoint → T6, T9, T10.
- §6 telling the operator → T9 (bodies, notice), T13 (rendering, labels, phone).
- §7 usage and caps → T2, T3, T4, T12, T16.
- §8 settings → T1, T17.
- §9 hooks → T1 (config), T7 (runners, root mode), T11 (lifecycle), T16.
- §10 hook guard → T8, T16.
- §11 migration 9 → T1.
- §12 API and dashboard → T13.
- §13 doctor → T14.
- §14 upgrade → T7 (wrapper), T17 (docs).
- §15 E2E → T15 (1-6), T16 (7-9), T13 (10).
- §16 live → T17 (`tests/live/test_m4r_live.py`; run by the operator).
- §17 interfaces → the shared-files table.
- §18 risks → Review Focus.
- §19 divergences → T17 (roadmap, follow-ups).

Every audit row of section B is covered:
- A-7 → T5;
- A-8 → T6, T9, T10;
- A-9 → T9, T13;
- A-10 → T2, T3, T4, T12.

Follow-up 006's five "done looks like" items are covered:
- heartbeat → T5;
- first stall → T9;
- second stall → T9, T13;
- caps → T4, T12;
- fatal vs non-fatal hooks → T7, T11.
The reviewer's H1-H4 → T1, T7, T8, T11.

**Placeholder scan.**
- No "TBD". Code is given for the load-bearing parts: the settings models, the usage sample, the rules table, the Claude sample mapping and pid accessor, the check-worker mode, the guard's interface and the stall handler's steps.
- Tests are named per failure mode. Where a task lists numbered assertions, each is one assertion, the M4L convention.

**Type consistency.**
- `UsageSample` (T1) is what T2 and T3 produce and T4 consumes.
- `Verdict` (T5) is what T9 and T10 consume.
- `restart_prompt`/`capture_diff` (T6) are what T9, T10 and T12 call.
- `HookOutcome`/`PhaseResult`/`EventHookPool` (T7) are what T11, T9 and T12 call.
- `GuardResult` (T8) is what T11 orders before `before_run`.
- `stalls.record_tx`/`mark_refused` (T9) are what T10 and T11 call.
- `Budget`/`CapHit` (T4) are what T12 and T13 read.

**Known risks, stated rather than hidden.**
- **No live run in this plan.** Claude's usage semantics (L1), Codex's token fields (L2), Claude's Bash timeout behaviour (L4), CPU reading as another user on the server (L6), and Claude's and Codex's hook loading (L7, L8) come from the SDK source, the audit and reasoning, not from a host. Each fails safe:
  - a missing pid or CPU falls back to `tool_overrun`;
  - an unparsed usage shape records an event and leaves caps on what is known;
  - the guard runs at every start and resume whatever the CLI does mid-session.
- **The cap defaults are guesses** (R14). Usage was never recorded before M4R. The execution record lists the first deliveries' real usage.
- **M4S is not merged yet.** Its migration number, settings and runtime edits are where M4R's fences go. The interface table above says what to do if they differ.
