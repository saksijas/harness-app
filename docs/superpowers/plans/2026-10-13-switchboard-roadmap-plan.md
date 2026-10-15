# Switchboard roadmap (phases 0–7) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the roadmap in [`../followups/README.md`](../followups/README.md) phase by phase: Phase 1 in full detail here, phases 2–7 as task lists that get their own detailed plan when the phase starts.

**Architecture:** Every item lands inside the existing daemon (Core owns state in SQLite; workflow engine; runtimes; channels). No new services. New state goes in additive migrations; new periodic work goes through one small job runner on the existing 10 s tick; operator-facing text uses Switchboard's own titles, never untrusted ones.

**Tech Stack:** Python 3.13 + uv, SQLite (`sb/core/migrations.py`), pydantic config, FastAPI web API, React + Vite web-ui with Playwright, pytest E2E worlds in `switchboard/tests/e2e/`.

**Spec:** [`docs/superpowers/followups/README.md`](../followups/README.md) (the roadmap; Phase 1 = items 018, 007, CC2, CC10, 001) and the radar [2026-10-13 worktree isolation](../research/reports/2026-10-13-worktree-resource-isolation.md). Code facts below were checked against `main` on 2026-10-13 and override the roadmap text where they differ (see "Corrections to the roadmap").

Paths: `sb/` = `switchboard/src/switchboard/`, `tests/` = `switchboard/tests/`, `web-ui/` = `switchboard/web-ui/`.

## Global Constraints

- **Testing (AGENTS.md):** E2E first. Each task's test is a scenario in an existing world (`M4RWorld`, `RPWorld`) with a deterministic artifact `tests/e2e/artifacts/p1_<name>.e2e.json` compared with the committed file. The scenario docstring lists the failure modes first. No unit tests written after the code; a pure function may get a table test written *before* its code.
- **Commands (from `switchboard/`):** `uv run pytest -q`, `uv run pytest -q tests/e2e/<file>.py`, `uv run ruff check .`; artifacts: `SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest -q tests/e2e/<file>.py`. Web: `pnpm test`, `pnpm build`, `pnpm e2e:p1`.
- **Migrations:** additive only, one `(version, statements)` entry appended to `MIGRATIONS` in `sb/core/migrations.py`. Numbers are reserved per task so parallel tasks don't collide: **13** Task 7 (`backlog`), **14** Task 9 (`workflows(updated_at)` index), **15** Task 2 (`port_leases`), in merge order: `migrate` applies by `user_version`, so a lower number merged later would be skipped.
- **Single writer:** every write goes through `Core.tx()`; `*_tx` helpers assert `in_transaction`.
- **Sandbox env:** sudo `env_reset` and bwrap `--clearenv` drop env vars. Values for hooks and checks travel as **argv** through a prefix like `HOOK_PREFIX` (`sb/core/hooks.py:87-90`); for agents through `RunSpec` plus `deploy/sudoers` `env_keep`, `deploy/sb-netns-exec` and Codex `shell_environment_policy` (`pin_env_policy`, `sb/runtimes/codex.py:372`).
- **Operator text:** Core values only (`agent_title`), never raw `task.title` (M4L ruling D2).
- **Doctor:** every WARN or FAIL ends with `; fix: …` (`sb/doctor.py:3410`).
- **Fences:** edits to shared files are fenced `# P1 Task <n>` … `# end P1 Task <n>` (AGENTS.md "Parallel execution").
- **World helpers:** scenarios use `w.read_worktree(path)`, `w.worktree_of(task_id)` and `w.restart()`. If `M4RWorld` lacks one, the first task that needs it adds it to `tests/e2e/m4r_harness.py` (fenced), and later tasks reuse it.
- **Config:** new config models use `extra="forbid"`; paths are validated by `_relative_inside` (`sb/config.py:115`).

## Review Focus

1. **Two deliveries on one repo at the same time** must get different `SB_PORT_BASE`, `SB_DB_NAME` and `COMPOSE_PROJECT_NAME`. Pinned in Task 2 (`test_two_tasks_same_repo_distinct_resources`).
2. **Core down while a task closes** (cancelled from the CLI while the daemon is stopped, or a crash inside `close_task`): on the next start the lease is freed and `before_remove` runs exactly once. Pinned in Task 2 (`test_sweep_after_crash_in_close`).
3. **The port range runs out:** the delivery waits with a plain note, never fails or crashes, and starts once a block frees. Pinned in Task 2 (`test_port_range_exhausted_waits`).
4. **Stale or missing usage data:** CC2's window stays closed and the capacity view shows the reading's age, not a confident 0%. Pinned in Task 5 (`test_capacity_view_stale_age`) and Task 7 (`window_open` table).
5. **A copy-list entry that escapes the repo** (`../`, an absolute path, a symlink pointing outside, a missing file) fails the delivery at create with a question naming the entry, and copies nothing. Pinned in Task 3 (`test_copy_list_rejects_escape`).

---

## Corrections to the roadmap (apply in Task 4's docs step)

- **018 lease owner:** the build worktree is per **task** (`worktree_root/<alias>/<task_id>`, `sb/core/worktrees.py:742`) and outlives runs. Key the lease by task; free it in `RunManager.close_task` (`sb/core/runs.py:2592`) and in the new sweep.
- **018 "fold into the G5 sweep":** no such sweep exists. Task 2 builds it.
- **018 item 6 (kill the process group):** already true for hooks and checks: `execute` (`sb/workflow/validation.py:703`) kills the group on timeout and on normal exit. So a hook cannot leave a dev server running; recipes start servers from the agent's own commands or inside the check command. The remaining gap (an agent process that calls `setsid`) needs a cgroup and moves to phase 7.
- **007:** the Claude SDK already exposes `rate_limit_type` and `utilization` (`claude_agent_sdk/types.py:1392-1417`); the draft's fact-check task is dropped. The 90% is the setting `usage_skip_percent` (`sb/config.py:828`). Use `Kind = session|weekly` (`sb/core/account_state.py:22`). Migration numbers in the drafts (11, 12) are taken.
- **001:** the "PR opened" notice uses raw `view.task.title[:120]` (`sb/workflow/publication.py:696`); Task 10 switches it to `agent_title`.
- **CC10:** no job mechanism exists; Task 7 builds a minimal one in Phase 1, so CC10 no longer waits for phase 5.

---

## Master plan: phases and tasks

| Phase | Tasks | Detailed plan |
| --- | --- | --- |
| 0 | Operator runs live checklists | none (checklists live in the execution records) |
| 1 | Tasks 1–10 below | **this file** |
| 2 | 2a: P2.1–P2.4 (built, Phase 2a PR) · 2b: P2.5 (010, built) · 2e built (Phase 2e PR #61) · 2c built (Phase 2c PR #64) · P2.6 moves to phase 4 | 2a: [PR watcher plan](2026-10-13-switchboard-p2-pr-watcher.md), built (Phase 2a PR; [execution record](2026-10-13-switchboard-p2-execution.md)); 2b: [GitHub issues plan](2026-10-14-switchboard-p2b-github-issues.md), built (Phase 2b PR #63; [execution record](2026-10-14-switchboard-p2b-github-issues-execution.md)); 2c: [helper agents plan](2026-10-14-switchboard-p2c-helper-agents.md), built (Phase 2c PR #64; [execution record](2026-10-14-switchboard-p2c-helper-agents-execution.md)); 2e: [UI overhaul plan](2026-10-14-switchboard-p2e-ui-overhaul.md), built (Phase 2e PR #61); 2d moved to phase 5 as 5a |
| 3 | P3.1–P3.5 (008 and CC5: built, Phase 3 PR #60) | [evals plan](2026-10-14-switchboard-p3-evals.md), built; the first real set and baseline are Phase 0 item L-P3 |
| 4 | P4.1–P4.7 | written when phase 3 ships |
| 5 | 5a: bucket list, Scout, Miner, UX reviewer, Improve page, CC6, 004 jobs · 5b: CC7, 009, 003, P5.7 | 5a: [learning loop stage A plan](2026-10-14-switchboard-p5a-learning-loop.md), built (Phase 5a PR #TBD; [execution record](2026-10-14-switchboard-p5a-learning-loop-execution.md); CC6 and the 004 jobs still to plan); 5b: written when phase 3 ships |
| 6 | P6.1–P6.5 (P6.1 can run any time) | written when due |
| 7 | pulled item by item | one small plan per pulled item |

**Rule:** when a task ships, its roadmap item section is deleted in the same PR and one line goes to the roadmap's Done list.

### Phase 0: prove v1.0.0 live (operator; parallel with everything)

- [ ] **P0.1** M4S live checklist L1–L28 on the server; record pass/fail with dates in the M4S execution record.
- [ ] **P0.2** M4R live checklist L1–L13; same.
- [ ] **P0.3** M5 live checklist L1–L5; same.
- [ ] **P0.5** L-P3: harvest harness-app, approve the shortlist (`eval accept`), freeze the split, run one dev baseline and an A/A rerun; done when a baseline exists and A/A reads "no clear change".
- [ ] **P0.4** Each failure becomes a numbered roadmap item (019+) in the right phase; update the v1.0.0 release note line.

### Phase 1: capacity, cost and isolation (detailed below)

| Task | Item | Wave | Depends on |
| --- | --- | --- | --- |
| 1 | 018 W1 run identity env | A | none |
| 5 | 007a Claude usage + capacity view | A | none |
| 7 | Job runner + CC2 spare-quota backlog | A | none (reads 5's usage when merged) |
| 9 | 001a work report read model | A | none |
| 2 | 018 W2+W6 port lease + startup sweep | B | 1 |
| 3 | 018 W3+W5 copy-list + serial repos | B | 1 |
| 6 | 007b auto-move on limit + "provider out" notice | B | 5 |
| 8 | CC10 cache-TTL check as a monthly job | B | 7 |
| 10 | 001b report and digest surfaces | B | 9 |
| 4 | 018 W4 doctor checks + cookbook + roadmap corrections | C | 2, 3 |

Controller gate after each wave: full `uv run pytest -q`, `uv run ruff check .`, `pnpm test && pnpm build`.

### Phase 2: the PR loop

- **P2.1 (017 core watcher, design from CC1):** Core-owned watch per published PR: code-only poll every 5 min (state, head, review comments, compare since the commented commit), backoff 5→10→20→40 min, park after 5 errors, stop on merged/closed or all findings fixed. No model call on a poll.
- **P2.2 (017 judge):** only a thread with a new reply queues a judgement; one long-lived cheap-model session, FIFO, one at a time, answering into a file bound to the head SHA (other heads refused); `fixed` is sticky; diff capped at 200 lines.
- **P2.3 (017 audit):** the agent-history audit of re-invented watchers on this machine, and a rule that agents call Core's watcher instead.
- **P2.4 (CC9 delta re-review):** fix-commit detection (message names a finding key, or every hunk near a posted finding); otherwise a re-review after N new lines and a quiet period; per-day cap; off by default.
- **P2.5 (010 GitHub Issues intake):** the M4L Linear path for GitHub Issues, sharing P2.1's GitHub plumbing. Start from the [010 delivery plan](followups/2026-10-07-followup-010-delivery-plan.md). Built in Phase 2b (backend, CLI, doctor, API and dashboard).
- **P2.6 (002a):** PR reviewer bot, reviewer-fix and auto-merge (needs 015 from phase 4 for the checklist; may slip to after P4.1).

### Phase 3: measure

Done (Phase 3 PR #60): 008 and CC5 are built and their sections are gone from the roadmap. Done line: *008 Private evals (with CC5): shipped in Phase 3.* See the [evals plan](2026-10-14-switchboard-p3-evals.md). The first real set and the baseline are the operator's (Phase 0, P0.5).

### Phase 4: better reviews and builders

- **P4.1 (015 W1–W4):** the Builder sees the review contract and checklist; starter checklist; Builder turn discipline; sharper plan.
- **P4.2 (015 W5–W8):** model tiers (judged by phase 3), target documents, orchestrator sequencing, optional critic.
- **P4.3 (CC4 triage + coverage):** code-only risk triage and checklist choice; the reviewer returns a `checked` list for every item; a checked item naming a defect becomes a draft finding.
- **P4.4 (CC4 refute + filter):** a refutation pass in the same session; drop confidence < 0.5; cap unproven "high" at medium; zero findings with unchecked items forces one more pass.
- **P4.5 (CC8 stop hook):** block a turn that ends in an unasked question or an unexecuted recommendation, once.
- **P4.6 (013 parallel plan execution):** waves of independent tasks, light checks per task, a gate per wave, Core merges, one PR. Uses Phase 1's isolation and capacity.
- **P4.7 (016 review/builder salvage):** the test-selection and review rows from the salvage map.

### Phase 5: the learning loop

Stage **5a** (no evals needed; the former "2d") covers P5.1, P5.2's mining, P5.3 and an early slice of P5.6, plus the bucket list, Scout, the UX reviewer and the Improve page: [plan](2026-10-14-switchboard-p5a-learning-loop.md). Stage **5b** (after phase 3) covers P5.2's instruction edits, P5.4, P5.5, the rest of P5.6 and P5.7.


- **P5.1 (004 job catalogue):** scheduled self-maintenance jobs on Task 7's runner and backlog (security self-review, dependencies, flaky tests, dead code, docs drift).
- **P5.2 (CC3 error mining):** cluster failed tool calls from 7 days of transcripts with wasted tokens; cheap-model labelling; size-capped instruction edits (≤ 40 lines added, file ≤ 120 lines) as a PR.
- **P5.3 (CC6 `send_feedback`):** an MCP tool for agents; triage in a session with no tools; a code guard downgrades risky "taken" to "needs the operator".
- **P5.4 (CC7 operator memory):** 6,000-char file per role (Rules / Facts / Patterns / Inbox), fed from "remember this" on dismissals; folded in when idle; judged by phase 3.
- **P5.5 (009 improvement lane):** agent PRs that edit only skills, CLAUDE.md and AGENTS.md, gated by phase 3 numbers.
- **P5.6 (003 self-improvement):** proposals from run evidence, operator friction (CC7 inbox) and the radar.
- **P5.7 (CC10 follow-through):** re-check the TTL decision after runtime changes.

### Phase 6: security and tools

- **P6.1 (CC11 audit, S, run early):** prove an agent process cannot call the dashboard/API over loopback or the tailnet without auth, and no test can touch `~/switchboard-state`. Fix what fails.
- **P6.2 (014):** the injection-hardening items, one task each (narrative isolation, hidden-content stripping, hash-bound approvals, audit log, MCP drift, install quarantine, per-PR tokens, replay suite).
- **P6.3–P6.4 (012 tool gateway):** CLI-first host-side door; per-role policy and audit first, then discovery on demand.
- **P6.5 (002b):** per-account OS users within one runtime.

### Phase 7: salvage and leftovers

Pull one item at a time from the 016 map and 002c, each with its own small plan and a new number. Includes the cgroup-based kill for agent processes that escape their group (from the 018 correction).

---

## Phase 1 file map

| File | Task | Responsibility |
| --- | --- | --- |
| `sb/core/workspace_env.py` (new) | 1, 2 | run identity: slug, env dict, argv prefix |
| `sb/core/hooks.py` | 1 | hook argv prefix carries the identity |
| `sb/workflow/validation.py` | 1 | check commands get the same prefix |
| `sb/runtimes/base.py`, `sandbox.py`, `claude.py`, `codex.py`, `deploy/sudoers`, `deploy/sb-netns-exec` | 1 | agent env carries the identity |
| `sb/core/port_lease.py` (new) | 2 | lease, free, list |
| `sb/core/workspace_sweep.py` (new) | 2 | startup sweep of closed tasks |
| `sb/config.py` | 2, 3, 6, 7, 10 | settings and repo fields (fenced) |
| `sb/core/workspace_copy.py` (new) | 3 | operator copy-list |
| `sb/workflow/intake.py` | 3 | `concurrency: serial` admission |
| `sb/doctor.py` | 4 | three WARNs |
| `docs/…/isolation-cookbook.md` (new), `HOW-IT-WORKS.md`, roadmap | 4 | recipes and corrections |
| `sb/runtimes/claude_signals.py`, `sb/core/account_state.py` | 5 | Claude usage windows |
| `sb/core/capacity_view.py` (new), `sb/core/snapshot.py`, `sb/channels/telegram.py`, `web-ui/src/components/AccountsCapacity.tsx` (new) | 5 | one capacity view |
| `sb/core/runs.py` | 6 | auto-move on limit, provider-out notice |
| `sb/jobs/runner.py`, `sb/jobs/spare_quota.py`, `sb/jobs/backlog.py` (new), `sb/app.py`, `sb/cli.py` | 7 | job runner, window, backlog |
| `sb/tools/cache_ttl.py` (new), `sb/jobs/cache_ttl_job.py` (new) | 8 | TTL analysis and monthly job |
| `sb/report/model.py`, `sb/report/digest.py` (new) | 9 | read model |
| `sb/report/render.py` (new), `sb/web/report_api.py` (new), `web-ui/src/pages/ReportPage.tsx` (new), `sb/workflow/publication.py` | 10 | surfaces |

---

### Task 1: Run identity env (018 W1)

**Files:**
- Create: `sb/core/workspace_env.py`
- Modify: `sb/core/hooks.py:80-90` (prefix), `sb/workflow/validation.py:248` (`CommandSpec.from_config` wraps with the prefix), `sb/runtimes/base.py:39` (`RunSpec.env`), `sb/runtimes/sandbox.py:142-152`, `sb/runtimes/claude.py:392-400`, `sb/runtimes/codex.py:372,909-914`, `deploy/sudoers:25,32`, `deploy/sb-netns-exec`
- Test: `tests/e2e/test_p1_workspace_env.py`, artifact `p1_workspace_env.e2e.json`; `tests/test_deploy.py` (pinned files)

**Interfaces:**
- Produces:
  - `slug_for(alias: str, task_id: str) -> str`: lowercase; every char outside `[a-z0-9_]` becomes `_`; runs of `_` collapse; result `sb_<alias>_<task_id>` with the alias part cut so the whole is ≤ 48 chars (the task id is never cut).
  - `@dataclass(frozen=True) class WorkspaceIdentity: task_id: str; slug: str; worktree: Path; repo_root: Path; port_base: int | None`
  - `identity_env(ident: WorkspaceIdentity) -> dict[str, str]` → keys `SB_RUN_SLUG`, `SB_WORKTREE`, `SB_REPO_ROOT`, `SB_DB_NAME` (= slug), `COMPOSE_PROJECT_NAME` (= slug), and `SB_PORT_BASE` only when `port_base` is set. (`SB_TASK_ID` and `SB_REPO` already exist in the hook prefix and stay.)
  - `identity_argv_prefix(env: dict[str, str]) -> list[str]`: a `sh -c 'export K="$1" …; shift N; exec "$@"'` prefix in the style of `HOOK_ENV_SH`; key order is sorted so argv is deterministic.
  - `identity_for(core, task_id: str) -> WorkspaceIdentity` (Task 2 fills `port_base`).
  - `RunSpec.env: dict[str, str] = field(default_factory=dict)`.

- [ ] **Step 1: Write the failing scenario** `test_identity_reaches_hooks_checks_and_agent` in an `M4RWorld` with an `after_create` hook `["sh","-c","env | grep -E '^(SB_|COMPOSE_)' | sort > .sb-env"]`, a validation command doing the same into the check checkout, and a delivery driven to validation. Assert:
  ```python
  hook_env = w.read_worktree(".sb-env")
  assert "SB_RUN_SLUG=sb_app_" + task_id in hook_env
  assert "COMPOSE_PROJECT_NAME=sb_app_" + task_id in hook_env
  assert "SB_DB_NAME=sb_app_" + task_id in hook_env
  assert f"SB_WORKTREE={w.worktree_of(task_id)}" in hook_env
  spec, _ = w.runtime.started[-1]
  assert spec.env["SB_RUN_SLUG"] == "sb_app_" + task_id
  ```
  Record the three env sets (with paths aliased) in the artifact.
- [ ] **Step 2: Add a table test for `slug_for`, written before its code:** `("harness-app","t_0123456789ab") -> "sb_harness_app_t_0123456789ab"`; `("A..B--c","t_0123456789ab") -> "sb_a_b_c_t_0123456789ab"`; a 60-char alias gives a length of 48 ending in `_t_0123456789ab`.
- [ ] **Step 3: Run** `uv run pytest -q tests/e2e/test_p1_workspace_env.py`. Expected: FAIL (`ModuleNotFoundError: switchboard.core.workspace_env`).
- [ ] **Step 4: Implement `workspace_env.py`**, then thread the env through:
  - **Hooks:** `hook_command` appends `identity_argv_prefix(...)` after the existing `HOOK_PREFIX` values.
  - **Checks:** `CommandSpec.from_config` wraps `cmd.run` the same way, with `SB_WORKTREE` set to the **check checkout** path. Document that meaning in the docstring.
  - **Agents:** the step builder sets `RunSpec.env`. Claude merges it into `isolation["env"]`; Codex merges it into the `_open` env and adds its keys to `pin_env_policy`'s include list.
  - **Deploy:** add the six names to both `env_keep` lines in `deploy/sudoers` and to the kept names in `deploy/sb-netns-exec`, then update `test_deploy.py`'s pinned copies.
- [ ] **Step 5: Run** `SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest -q tests/e2e/test_p1_workspace_env.py tests/test_deploy.py`, then run it again without the flag. Expected: PASS. Then `uv run pytest -q tests/e2e/test_m4r_hooks.py`. Expected: PASS, because the existing hook argv still holds.
- [ ] **Step 6: Commit** `feat(switchboard): run identity env for hooks, checks and agents (018 W1)`.

### Task 2: Port lease and startup sweep (018 W2 + W6)

**Files:**
- Create: `sb/core/port_lease.py`, `sb/core/workspace_sweep.py`
- Modify: `sb/core/migrations.py` (migration **15**), `sb/config.py` (`Settings.port_range`, `Settings.port_block`), `sb/workflow/agent_steps.py:313,680` (lease before `after_create`), `sb/core/runs.py:958` (manual tasks), `sb/core/runs.py:2592-2645` (`close_task` frees), `sb/app.py:470` (sweep after `engine.recover()`), `sb/core/workspace_env.py` (`identity_for` reads the lease)
- Test: `tests/e2e/test_p1_port_lease.py`, artifact `p1_port_lease.e2e.json`

**Interfaces:**
- Consumes: `identity_for`, `identity_env` (Task 1).
- Produces:
  - Migration 15: `CREATE TABLE port_leases(task_id TEXT PRIMARY KEY, base INTEGER NOT NULL UNIQUE, leased_at TEXT NOT NULL)`.
  - `Settings.port_range: tuple[int, int] = (20000, 29999)`, `Settings.port_block: int = 10`. Validator: `1 <= port_block`, `hi - lo + 1 >= port_block`, `1024 <= lo`.
  - `lease_ports_tx(conn, task_id: str, settings) -> int | None`: returns the existing lease if the task has one (idempotent); otherwise the lowest free base in `range(lo, hi - block + 2, block)`; `None` when the range is exhausted.
  - `free_ports_tx(conn, task_id: str) -> bool`.
  - `sweep_closed_workspaces(core, lifecycle, now) -> list[str]`: for every lease or kept build worktree whose task is `done`/`cancelled`: run `before_remove` if the worktree dir still exists, `release_worktree`, `free_ports_tx`, record event `workspace.swept {task_id, ran_before_remove}`. Returns the swept task ids.

- [ ] **Step 1: Write failing scenarios** in one file. The docstring lists these failure modes: collision, crash in close, exhaustion, double sweep.
  - `test_two_tasks_same_repo_distinct_resources`: two deliveries on one repo reach build. Their `SB_PORT_BASE` values differ by ≥ 10, and their slugs differ.
  - `test_lease_freed_on_close`: after delivery the lease row is gone, and the next task reuses base 20000.
  - `test_sweep_after_crash_in_close`: monkeypatch `release_worktree` to raise once inside `close_task`, then restart the world (`w.restart()`). `before_remove` ran exactly once in total (count `hook_runs` rows for that phase), the lease is gone, and the event `workspace.swept` was recorded once. A second restart sweeps nothing.
  - `test_port_range_exhausted_waits`: `port_range=(20000,20019)`, `port_block=10`, three deliveries. The third waits with note `"waiting for a free port block (2 of 2 leased)"` and starts after the first closes.
- [ ] **Step 2: Run** them. Expected: FAIL (`no such table: port_leases`).
- [ ] **Step 3: Implement** the migration, settings, lease and free helpers, and the sweep:
  - **Waiting:** a `None` lease turns into the step's existing capacity-style wait (reuse the `waiting_note` pattern at `sb/core/capacity.py:273`) and is re-tried on tick.
  - **Order:** in `close_task`, `before_remove` runs before `free_ports_tx`.
  - **Startup:** the sweep runs once in `lifespan`, after `engine.recover()`.
- [ ] **Step 4: Run** with `SWITCHBOARD_UPDATE_ARTIFACTS=1`, then without it. Expected: PASS. Also run `tests/e2e/test_p1_workspace_env.py`. Expected: PASS, and `SB_PORT_BASE` now appears in its artifact; update the artifact.
- [ ] **Step 5: Commit** `feat(switchboard): per-task port lease and startup workspace sweep (018 W2, W6)`.

### Task 3: Operator copy-list and serial repos (018 W3 + W5)

**Files:**
- Create: `sb/core/workspace_copy.py`
- Modify: `sb/config.py:605` (`RepoConfig.workspace`, `RepoConfig.concurrency`), `sb/workflow/agent_steps.py:680` (copy before `after_create`), `sb/core/runs.py:958`, `sb/workflow/intake.py:609` (`check_admission`)
- Test: `tests/e2e/test_p1_workspace_copy.py`, artifact `p1_workspace_copy.e2e.json`

**Interfaces:**
- Consumes: `identity_for` (Task 1), for `repo_root` and `worktree`.
- Produces:
  - `class WorkspaceConfig(BaseModel, extra="forbid"): copy: list[str] = []`. Each entry must pass `_relative_inside`.
  - `RepoConfig.workspace: WorkspaceConfig = WorkspaceConfig()`, `RepoConfig.concurrency: Literal["parallel", "serial"] = "parallel"`.
  - `copy_workspace_files(repo_root: Path, worktree: Path, entries: list[str]) -> list[str]`: validates every entry first, then copies. Raises `WorkspaceCopyError(entry: str, reason: str)` when the source is missing, a symlink, outside `repo_root` after `resolve()`, or the destination already exists (a tracked file). Returns the copied entries. Copies keep the file mode, never follow links, and never read the repo's `.worktreeinclude`.

- [ ] **Step 1: Write failing scenarios:**
  - `test_copy_list_copies_ignored_file`: `workspace.copy: [".env.test"]` with that file in the repo checkout. It is present in the worktree before `after_create` runs (the hook `cat`s it).
  - `test_copy_list_rejects_escape`: parametrised over `["../x", "/etc/hosts", "link-out" (a symlink to /tmp), "missing.env"]`. Config entries that fail `_relative_inside` are rejected at config load with a message naming the entry. Runtime failures (symlink, missing) fail the delivery at create with a question whose text contains the entry and the reason, and nothing is copied.
  - `test_repo_worktreeinclude_ignored`: a `.worktreeinclude` in the repo lists `.env.secret`, and that file is not copied.
  - `test_serial_repo_admits_one`: `concurrency: serial` with two deliveries. The second is held with reason `"repo app is serial; delivery <title> is open"` until the first is delivered.
- [ ] **Step 2: Run.** Expected: FAIL (`extra fields not permitted: workspace`).
- [ ] **Step 3: Implement.** Copy right after the worktree is ensured and before `hooks.after_create`. Record a `workspace.copied {entries}` event. The serial check goes in `check_admission`: one open delivery per serial repo.
- [ ] **Step 4: Run** with and without `SWITCHBOARD_UPDATE_ARTIFACTS=1`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(switchboard): operator copy-list and serial repos (018 W3, W5)`.

### Task 4: Doctor checks, isolation cookbook, roadmap corrections (018 W4)

**Files:**
- Create: `docs/superpowers/reference/isolation-cookbook.md`
- Modify: `sb/doctor.py:3753` (`_hooks_config`), `switchboard/HOW-IT-WORKS.md` (one paragraph + link), `docs/superpowers/followups/README.md` (apply "Corrections to the roadmap"; delete the 018 section when this task ships and add its Done line)
- Test: `tests/e2e/test_p1_doctor_isolation.py`, artifact `p1_doctor_isolation.e2e.json`

**Interfaces:**
- Consumes: `RepoConfig.workspace.copy` (Task 3), `Settings.port_range` (Task 2).
- Produces: three `Check(..., ok=True, warn=True)` lines per repo:
  - `isolation copy <alias>`: a copy entry matches `SECRET_COPY = re.compile(r"(^|/)(\.env(\.(local|prod\w*))?|.*secret.*|.*credential.*|.*\.pem|.*\.key|id_rsa\w*)$", re.I)`. The fix line: `"; fix: copy only non-secret files (e.g. .env.test); secrets stay out of worktrees"`.
  - `isolation port <alias>`: a hook or validation argv contains `HARDCODED_PORT = re.compile(r"\b(localhost|127\.0\.0\.1|0\.0\.0\.0):\d{2,5}\b|--port[ =]\d{2,5}\b|-p\s*\d{2,5}:\d{2,5}")`. The fix line: `"; fix: use $SB_PORT_BASE (+0..9)"`.
  - `isolation teardown <alias>`: `after_create` hooks exist and `before_remove` hooks don't. The fix line: `"; fix: add a before_remove hook that drops what after_create creates"`.

- [ ] **Step 1: Write the failing scenario** `test_doctor_isolation_warnings`. One repo trips all three checks, and a clean repo trips none. Run doctor through `run_cli(["doctor"])` and assert the three WARN lines verbatim, including their fix text.
- [ ] **Step 2: Run.** Expected: FAIL (no `isolation` lines).
- [ ] **Step 3: Implement** the checks in `_hooks_config`.
- [ ] **Step 4: Write the cookbook.** Recipes:
  - SQLite copy in `after_create`;
  - Postgres `createdb -T <template> "$SB_DB_NAME"` in `after_create` and `dropdb --if-exists "$SB_DB_NAME"` in `before_remove`;
  - `docker compose -p "$COMPOSE_PROJECT_NAME"`, marked "needs Docker access; not available inside offline validation (M4S)";
  - ports `$SB_PORT_BASE`…`+9`.

  State that hooks can't keep servers running (their process group is killed). Every recipe must be idempotent, because the sweep can re-run `before_remove`. Add `concurrency: serial` as the escape hatch.
- [ ] **Step 5: Apply the roadmap corrections** and the 018 Done line. Run `uv run pytest -q -k doc` (the docs tests check the roadmap). Expected: PASS.
- [ ] **Step 6: Commit** `feat(switchboard): isolation doctor checks and cookbook (018 W4)`.

### Task 5: Claude usage windows and one capacity view (007a)

**Files:**
- Create: `sb/core/capacity_view.py`, `web-ui/src/components/AccountsCapacity.tsx`
- Modify: `sb/runtimes/claude_signals.py:192` (`rate_limit_data` keeps `rate_limit_type`, `utilization`), `sb/core/runs.py:1289` (`record_runtime_event` → `account_state.record_usage`), `sb/core/snapshot.py:107,373` (`accounts` in status), `sb/channels/telegram.py:733` (`/status` lines), the web-ui status page
- Test: `tests/e2e/test_p1_capacity_view.py`, artifact `p1_capacity_view.e2e.json`; `web-ui/e2e/p1.spec.ts` with `playwright.p1.config.ts`

**Interfaces:**
- Produces:
  - `windows_from_rate_limit(info: dict) -> list[UsageWindow]`. It maps `five_hour` → `session`, `seven_day`/`seven_day_opus`/`seven_day_sonnet` → `weekly`, and anything else → `other`. `used_percent` comes from `utilization`; read the SDK docstring at `types.py:1392` for its scale and store 0–100.
  - `@dataclass class AccountCapacity: alias: str; runtime: str; state: str; windows: list[UsageWindow]; usage_age_s: int | None; cooldown_until: datetime | None`
  - `capacity_view(core, now) -> list[AccountCapacity]`, sorted by runtime then alias.
  - `GET /status` JSON gains `accounts: [...]`.
  - Telegram `/status` gains one line per account: `claude-a · session 42% (resets 14:00) · weekly 61% (Mon) · 3m old`. A reading older than `USAGE_FRESH` (6 h) shows `stale 7h` instead of percentages.

- [ ] **Step 1: Write the failing scenarios:**
  - `test_claude_rate_limit_event_records_windows`: a fake Claude runtime emits a rate-limit event with `five_hour` 0.42 and `seven_day` 0.61, and `account_state` then holds session 42 and weekly 61.
  - `test_capacity_view_stale_age`: a reading 7 h old shows `stale 7h` in Telegram `/status` and `usage_age_s=25200` in the API.
  - `test_status_lists_both_runtimes`: one Claude and one Codex account both appear.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement** the windows function, the recording in `record_runtime_event` and the view. The web component renders `accounts` from `/status`. Add a Playwright check in `p1.spec.ts` that two account rows render and one shows "stale".
- [ ] **Step 4: Run** the pytest scenarios (with artifact update, then without), then `pnpm test && pnpm build && pnpm e2e:p1`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(switchboard): Claude usage windows and one capacity view (007)`.

### Task 6: Auto-move on a usage limit, and a "provider out" notice (007b)

**Files:**
- Modify: `sb/config.py` (`Settings.auto_move_on_limit: bool = True`), `sb/core/runs.py:1488-1556` (`failed`), `:2260` (`_other_accounts`), `:2400` (`_retry_other_account`), `:2913` (the `answered_by` reader), `sb/core/capacity.py:200` (where the "provider out" state is decided)
- Test: `tests/e2e/test_p1_auto_move.py`, artifact `p1_auto_move.e2e.json`

**Interfaces:**
- Consumes: `capacity_view` (Task 5).
- Produces:
  - Event `run.auto_moved {task_id, from_account, to_account, reason}`.
  - Kv key `capacity.out.<runtime>`: set when no account of a runtime can start work while ≥ 1 task waits, and cleared when one can again.
  - A notice once per episode: `Claude accounts are all at their limit. Waiting: <agent_title> (resumes ~14:00), …`.

- [ ] **Step 1: Write the failing scenarios:**
  - `test_limit_moves_build_to_other_account`: account A hits a usage limit mid-build. The run resumes on account B with no question asked, and `run.auto_moved` is recorded.
  - `test_review_never_moves_to_builder_account`: the only other account is that task's builder account, so the existing question is asked and nothing moves (`excluded_accounts`, `engine.py:2002,2025`).
  - `test_auto_move_off_asks`: with `auto_move_on_limit: false`, today's question appears.
  - `test_provider_out_notice_once`: both Claude accounts are at their limit with two tasks waiting. Exactly one Telegram notice arrives, naming both tasks by `agent_title` with resume times; nothing more arrives on later ticks; after an account frees and is exhausted again, a second notice is sent.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.** In `failed`'s rate-limit branch, after the cooldown is applied: if the setting is on and `_other_accounts` returns an eligible account, call `_retry_other_account` directly and record the event. Audit every reader of `answered_by` (start at `runs.py:2913`) so a Core-made move doesn't count as an operator answer.
- [ ] **Step 4: Run** with and without the artifact flag, then `uv run pytest -q tests/e2e/test_m4_capacity.py tests/e2e/test_m5_capacity.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(switchboard): auto-move on usage limit and provider-out notice (007)`.

### Task 7: Job runner and spare-quota backlog (CC2)

**Files:**
- Create: `sb/jobs/__init__.py`, `sb/jobs/runner.py`, `sb/jobs/spare_quota.py`, `sb/jobs/backlog.py`
- Modify: `sb/core/migrations.py` (migration **13**), `sb/app.py:416` (`tick_forever` calls `JobRunner.tick`, fenced), `sb/cli.py` (`backlog` group), `sb/channels/telegram.py` (`/backlog`)
- Test: `tests/test_spare_quota_window.py` (a table test written first), `tests/e2e/test_p1_backlog.py`, artifact `p1_backlog.e2e.json`

**Interfaces:**
- Consumes: `account_state` usage windows (`UsageWindow`), and Task 5's Claude windows once it is merged (Codex windows already exist).
- Produces:
  - `@dataclass(frozen=True) class Job: name: str; every: timedelta; run: Callable[[Core, datetime], Awaitable[None]]`
  - `class JobRunner: register(job: Job) -> None; async tick(now: datetime) -> list[str]` runs the due jobs one at a time, stamps kv `jobs.<name>.last_run` (ISO) after each run, and returns the names it ran. A raising job is logged, stamped and recorded as event `job.failed {name, error}`; it never stops the tick.
  - `window_open(now: datetime, reset_at: datetime | None, used_pct: float | None, data_age: timedelta | None, *, lead: timedelta = timedelta(hours=24), max_used: float = 85.0, max_age: timedelta = timedelta(hours=6)) -> bool`. It returns True only when every input is present, `data_age <= max_age`, `0 <= reset_at - now <= lead`, and `used_pct <= max_used`.
  - Migration 13: `CREATE TABLE backlog(id TEXT PRIMARY KEY, position INTEGER NOT NULL, repo TEXT NOT NULL, persona TEXT NOT NULL, prompt TEXT NOT NULL, created_at TEXT NOT NULL, task_id TEXT, finished_at TEXT)`.
  - CLI: `switchboard backlog add --repo R --persona P "prompt"`, `backlog list`, `backlog move ID POS`, `backlog rm ID`. Telegram: `/backlog` lists the items, and `/backlog add <repo> <prompt>` adds one with the default persona.
  - Job `spare_quota` every 10 min. When an account's **weekly** window is open, no delivery is queued or waiting, a global slot is free and no backlog task is running, it starts the top unstarted item as a manual task pinned to that account. Starting goes through the manual-task path; if that path has no account parameter, add `account: str | None = None` to it. It records `backlog.started {id, task_id, account}`, and `finished_at` is set when the task closes.

- [ ] **Step 1: Write the `window_open` table test first:**
  - far from reset (48 h) → False;
  - 20 h before reset at 86% → False;
  - at 85.0% with exactly 24 h left → True;
  - data 6 h 1 s old → False;
  - `reset_at` in the past → False;
  - any None input → False.
- [ ] **Step 2: Write the failing scenarios:**
  - `test_backlog_runs_only_in_window`: 30 h before reset, nothing starts; tick the clock to 23 h before reset at 60%, and the top item starts on that account.
  - `test_backlog_never_delays_delivery`: with a delivery queued, nothing starts.
  - `test_backlog_one_at_a_time`.
  - `test_job_failure_does_not_stop_tick`: a raising job is registered and the others still run.
  - `test_backlog_cli_and_telegram`: add, list, move and rm all show up in `run_cli` output and in the `/backlog` reply.
- [ ] **Step 3: Run.** Expected: FAIL.
- [ ] **Step 4: Implement.** Register `spare_quota` in `lifespan`. The runner's tick sits inside `tick_forever` behind a fence.
- [ ] **Step 5: Run** with and without the artifact flag. Expected: PASS.
- [ ] **Step 6: Commit** `feat(switchboard): job runner and spare-quota backlog (CC2)`.

### Task 8: Prompt-cache TTL check as a monthly job (CC10)

**Files:**
- Create: `sb/tools/__init__.py`, `sb/tools/cache_ttl.py`, `sb/jobs/cache_ttl_job.py`, `tests/fixtures/cache_ttl/` (small synthetic transcripts)
- Modify: `sb/cli.py` (`cache-ttl`), `sb/app.py` (register the job)
- Test: `tests/e2e/test_p1_cache_ttl.py`, artifact `p1_cache_ttl.e2e.json`

**Interfaces:**
- Consumes: `Job`, `JobRunner` (Task 7).
- Produces:
  - `analyze(roots: list[Path], now: datetime, days: int = 14) -> TtlReport`, where `TtlReport` has `calls: int`, `files: dict[str, int]`, and `groups: dict[str, GroupCost]`. `GroupCost` has `calls`, `usd_cur`, `usd_cf`, `ev_5_60`, `ev_5_60_tok`, `e1`.
  - `recommend(report: TtlReport) -> tuple[bool, str]` returns True only when the total `usd_cf` is ≥ 5% below `usd_cur`.
  - CLI `switchboard cache-ttl [--root DIR …] [--json]`. Its default roots are each Claude account's `<config_dir>/projects`.
  - A job named `cache_ttl` runs every 30 days and sends a Telegram note of at most 3 lines.

- [ ] **Step 1: Check the licence** of `github.com/kuzyakiev/agents`. If it allows reuse, port `cache_ttl_analyze.py` and credit it in the module docstring. If it doesn't, re-implement from SKILL.md's described method only.

  The port must keep the method:
  - 5m writes cost 1.25×, 1h writes 2×, and reads are priced per model.
  - A cache expiry counts after a gap of more than 300 s and a rewrite of at least 2,000 tokens.
  - Gaps are bucketed as 5–60 min or over 60 min.
  - Shared-prefix savings count for a subagent's first call.

  Add `claude-sonnet-5-5` to `PRICES`.
- [ ] **Step 2: Write the failing scenario.** Use fixture transcripts with:
  - one subagent file whose calls are 10 min apart, so it has 5–60 min expiries;
  - one bursty file with gaps under 5 min;
  - one main-thread file.

  Assert `ev_5_60 == 2` for subagents, that the totals are deterministic (round to 4 dp in the artifact), and that `recommend(...)`'s text follows the 5% rule. Also assert the CLI's JSON output and that the job sends one note through `FakeApi`.
- [ ] **Step 3: Run.** Expected: FAIL.
- [ ] **Step 4: Implement.** Bound memory by streaming each JSONL line, never loading a whole file. Never write next to the module; write only to stdout or the given path.
- [ ] **Step 5: Run** with and without the artifact flag. Expected: PASS.
- [ ] **Step 6: Commit** `feat(switchboard): prompt-cache TTL check as a monthly job (CC10)`.

### Task 9: Work report read model (001a)

**Files:**
- Create: `sb/report/__init__.py`, `sb/report/model.py`, `sb/report/digest.py`
- Modify: `sb/core/migrations.py` (migration **14**: `CREATE INDEX IF NOT EXISTS workflows_updated_at ON workflows(updated_at)`)
- Test: `tests/e2e/test_p1_report_model.py`, artifact `p1_report_model.e2e.json`

**Interfaces:**
- Consumes: `records.steps_of` / `verdicts_of` / `ops_of` / `pending_question` / `load_view` (`sb/workflow/records.py:349-554`); `stalls` (`sb/core/stalls.py`); `usage.budget` / `top_runs` (`sb/core/usage.py:399,451`); `hook_runs`.
- Produces:
  - `@dataclass class StepTime: step: str; seconds: int; usual_seconds: int | None; slow: bool; causes: list[str]`
  - `@dataclass class TaskReport`:
    - `task_id: str; title: str`, where `title` is the agent title;
    - `pr_url: str | None; pr_state: str | None; commits: int; commit_range: str | None`;
    - `checks_passed: int; checks_failed: int`, from Core receipts;
    - `verdicts: list[tuple[str, int]]`, as (verdict, findings count);
    - `steps: list[StepTime]; corrections: int; cost_usd: float | None; wall_seconds: int`;
    - `blocked: list[str]`, as question text plus the card link path;
    - `issues: list[str]`, covering failures and stalls with their cause.
  - `build_task_report(core, task_id: str) -> TaskReport`. A step is **slow** when it took over 2× the median of the same step kind across the last 30 delivered tasks, or over 30 min when fewer than 5 samples exist. Its causes come only from recorded rows:
    - `waiting for capacity (<account>, until <t>)`;
    - `usage limit`;
    - `account switch`;
    - `retries ×n`;
    - `correction cycles ×n`;
    - `validation infra error`;
    - `idle (no output)`.
  - `@dataclass class Digest: since: datetime; until: datetime; delivered: list[TaskReport]; in_progress: list[TaskReport]; blocked: list[TaskReport]; failed: list[TaskReport]`
  - `build_digest(core, since: datetime, now: datetime) -> Digest`.

- [ ] **Step 1: Write the failing scenarios** with `RPWorld`'s scripted build, which covers every step kind:
  - `test_report_completed_delivery`: PR link, commit count, check receipts and verdicts all match the recorded rows.
  - `test_report_slow_step_has_recorded_cause`: a capacity wait of 40 min on the build step yields `slow=True` with cause `waiting for capacity (claude-a, until …)`. Text the agent wrote about the delay never appears.
  - `test_report_blocked_shows_question`.
  - `test_digest_buckets`: one task each delivered, in progress, blocked and failed since T0.
  - `test_report_uses_agent_title`: an untrusted title containing `<script>` never appears.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement** the model and digest as read-only queries. They write nothing.
- [ ] **Step 4: Run** with and without the artifact flag. Expected: PASS.
- [ ] **Step 5: Commit** `feat(switchboard): work report read model and digest (001)`.

### Task 10: Report and digest surfaces (001b)

**Files:**
- Create: `sb/report/render.py`, `sb/web/report_api.py`, `web-ui/src/pages/ReportPage.tsx`
- Modify: `sb/workflow/publication.py:696` (`agent_title` plus a one-line summary), `sb/channels/telegram.py` (`/report`, `/digest`, and the "back after silence" hook), `sb/cli.py` (`report`, `digest`), `sb/config.py` (`Settings.digest_after_silence_hours: int = 8`), `web-ui` routes and `web-ui/e2e/p1.spec.ts`
- Test: `tests/e2e/test_p1_report_surfaces.py`, artifact `p1_report_surfaces.e2e.json`

**Interfaces:**
- Consumes: `build_task_report`, `build_digest`, `TaskReport`, `Digest` (Task 9).
- Produces:
  - `render_telegram_report(r: TaskReport) -> str`, at most 12 lines, with links.
  - `render_telegram_digest(d: Digest) -> str`, at most 20 lines. It lists the blocked items first with their one unblocking action.
  - `render_markdown_digest(d: Digest) -> str`, for execution records.
  - `GET /api/tasks/{id}/report` and `GET /api/digest?since=<iso>`.
  - CLI `switchboard report <task>` and `switchboard digest --since <iso> [--format md|text]`.
  - The decisions behind these defaults are recorded in the roadmap's 001 open questions:
    - A digest is sent on demand (`/digest`, CLI) and **when the operator comes back**: their first Telegram message after `digest_after_silence_hours` of silence gets the digest before the reply.
    - Only Switchboard deliveries are covered, not the controller's own waves.

- [ ] **Step 1: Write the failing scenarios:**
  - `test_pr_opened_notice_uses_agent_title_and_summary`: the notice contains the agent title and a one-line summary, and never the raw title.
  - `test_report_command`: `/report <task>` and `run_cli(["report", task])` give the same facts.
  - `test_digest_after_silence`: 9 h of silence, then an operator message, gets the digest first and then the normal reply. At 7 h there's no digest.
  - `test_digest_markdown`: the `--format md` output is stable and goes into the artifact.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement** the renderers, the API, the CLI and the Telegram hooks. The `ReportPage` shows the four report sections, with blocked first. Add a Playwright check that the page renders a fixture task's PR link and its slow step.
- [ ] **Step 4: Run** the pytest scenarios (with and without the artifact flag), then `pnpm test && pnpm build && pnpm e2e:p1`. Expected: PASS.
- [ ] **Step 5: Update the roadmap.** Answer 001's open questions with the decisions above. Delete the 001, 007, CC2 and CC10 sections when their tasks have all shipped, and add their Done lines.
- [ ] **Step 6: Commit** `feat(switchboard): work report and digest on Telegram, CLI, API and dashboard (001)`.

---

## Phase 1 done means

- All ten tasks are merged, the full suite and ruff are green, and every `p1_*.e2e.json` artifact is committed.
- An execution record `2026-10-13-switchboard-p1-execution.md` holds what was built, the decisions taken and a `switchboard digest --format md` of the build itself.
- The roadmap has lost its 018, 007, CC2, CC10 and 001 sections (each now a Done line), and Phase 1 is deleted from it.
- The next step: write the Phase 2 detailed plan from the P2.x list above, checked against the code at that time.
