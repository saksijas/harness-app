# Switchboard Phase 7 (salvage and leftovers) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Clear the roadmap's Phase 7: make the full test suite run in parallel (55 minutes serial today), fix the flaky test 019, work off the leftover lists 020 to 027 and the 002c items in coherent groups, port the small, self-contained 016 salvage items, and list every large or product-shaped item as an **operator decision** instead of planning it.

**Architecture:**
- **Tests first.** The flaky test and the parallel-test isolation work come before anything else, because parallel runs multiply flakes and every later task is checked by that suite.
- **Leftovers by area, not by bullet.** Each task takes one area (dashboard, watcher, GitHub issues, helpers, Phase 1, security nits, docs) and each bullet in it is **fixed** (with an E2E scenario when behaviour changes) or **dropped with a reason** in the task.
- **No new product surface.** Only tasks 17 and 18 add a command or a job, and both are small, read-only or additive.

**Tech Stack:** Python 3.13 + uv, pytest 9 (+ `pytest-xdist`), SQLite, React + Vite + Vitest + Playwright, the existing E2E worlds in `switchboard/tests/e2e/`.

**Spec:** [followups README](../followups/README.md), Phase 7: 016, 002c ("Leftovers from 002 and 011"), 019, 020, 021, and (on their branches) 022, 023 (`switchboard-p2b`), 024 (`switchboard-p5a`), 025 (`switchboard-p2e`), 026 (`switchboard-p3`, on main), 027 (`switchboard-p2c`). This plan reads the README text of each as it stands on those branches on 2026-10-15; at build time re-read the merged README and drop anything already fixed.

## Global Constraints

- **Build order:** tasks marked `[2b]`, `[2c]`, `[2e]`, `[5a]` touch code that exists only on those phases' branches today (`switchboard-p2b`, `switchboard-p2c`, `switchboard-p2e`, `switchboard-p5a`). Build them after those PRs merge; their file paths below are the branch paths. Tasks without a tag build on main.
- **Testing (AGENTS.md):** E2E first, in the existing worlds (`tests/e2e/m4_harness.py`, `m4r_harness.py`, `p2_harness.py`, `p5a_harness.py` and so on) with fakes only at external boundaries. Each scenario that changes behaviour writes a deterministic `tests/e2e/artifacts/p7_<name>.e2e.json`; `SWITCHBOARD_UPDATE_ARTIFACTS=1` rewrites after an intended change and the diff is read, not trusted. No unit tests written after the code. Each task's report quotes its RED run. Where an item changes no behaviour (a comment, a docstring), no test is written, and the task says so.
- **Commands:** from `switchboard/`: `uv run pytest -q`, `uv run ruff check .`; web: `pnpm test`, `pnpm build`, `pnpm e2e:<suite>`.
- **Migration:** exactly one, owned by Task 7, numbered **the next free number at build time (20 or later)**; Phase 4, 5b and 6 are planned in parallel. Read `LATEST_VERSION + 1` at build time.
- **Artifacts stay byte-identical** unless a task says its scenario changed on purpose (Tasks 8, 9, 10, 11 name them).
- **Fences:** `# P7 Task <n>` around edits to shared files. Commit trailer: the implementing model's own line.
- **Do not edit the followups README until the build ends.** The controller then deletes each shipped item and rewrites 021 to 027 to the bullets that were dropped or deferred, with the reasons recorded in this plan's task reports.
- **Parallel execution (AGENTS.md):** run every unblocked task at once in its own worktree. Tasks 1 to 3 gate the rest only for the final full-suite run; the others do not wait on them to start.

## Review Focus

1. **The parallel suite passes by hiding a real collision.** Two workers write the same artifact, the same `.git` of a shared fixture repo, a fixed port, or a process-global registry, and the suite goes green by luck (a different order next run). Expected: the isolation guard of Task 2 fails the test that touches shared state, and the parity E2E (Task 3) shows identical pass sets and byte-identical artifacts for serial and parallel runs. Pinned in Tasks 2 and 3.
2. **A test fixed for flakiness is made weaker, not correct** (a longer sleep, a retry, a loosened assertion). Expected: Task 1 finds the race, names it, fixes the code or the test where the fault is, and shows 50 consecutive passes serial and 50 under CPU load. No `retries`, no `sleep` increase.
3. **A "small" perf or index change breaks old databases.** Expected: migration N is additive (`CREATE INDEX IF NOT EXISTS`), runs on a database upgraded from every shipped release, and `tests/test_migrations.py` stays green. Pinned in Tasks 7 and 16.
4. **A leftover fix changes a notice or a state the operator sees** (the watcher's counting, the issue write-back, Home's "Ready" row). Expected: the changed scenario's artifact diff is shown in the report and is exactly the intended lines. Pinned per task.
5. **A security nit fix opens a hole:** the `@path` import gate, `strip_hidden`, `parse_issue_ref`. Expected: each new rule has a hostile-input table (symlinks, `..`, absolute paths, Unicode look-alikes, a 1 MB line) in the task's scenario, and a refusal is loud (an event, a doctor line), never silent. Pinned in Task 12.

---

## Decisions (made for this plan; change any)

Each has its cost if wrong.

| # | Question | Pick | Cost if wrong |
| --- | --- | --- | --- |
| D1 | How to run the suite in parallel. | `pytest-xdist` (exact pin at build time), `--dist loadfile` (a test module stays on one worker, so module-level worlds and fixtures keep working), workers `min(CPU count, 6)` (`SB_TEST_WORKERS` overrides; `-n 0` is the serial run). Not the default in `addopts`: `uv run pytest -n auto` or `scripts/test-fast` runs it, serial stays one flag away until Task 3's parity has passed twice. | Making it default later is one line in `pyproject.toml`. |
| D2 | Memory and CPU: each E2E world starts a daemon in-process with git worktrees. | Cap workers at 6 and add `loadgroup` marks (`@pytest.mark.xdist_group("heavy")`) only for files the Task 3 timing report shows dominate the wall time (`test_doctor.py` and `test_deploy_egress.py` are the likely ones). | Under-parallel by a few minutes. |
| D3 | Which tests may not run in parallel. | None by default. A test that cannot be isolated gets `@pytest.mark.serial_only` and runs in a second, serial pytest invocation at the end of `scripts/test-fast` (Task 3). The Task 2 guard produces the list; the target is an empty list. | A short serial tail. |
| D4 | How to hold flaky tests to account. | A script, `scripts/repeat-test` (N runs of a test id, optionally under a CPU burner), whose output is the "50 passes" proof. No retry plugin, ever. | None. |
| D5 | Leftover bullets that are inert or cosmetic. | Dropped with the reason written in the task. Anything that can lose data, duplicate a notice, leak a resource or mislead the operator is fixed. | A dropped cosmetic bug stays; it was listed as such. |
| D6 | Items needing a product call (money, security posture, new operator-visible features, deploy changes). | Not planned here: listed under **Operator decisions** with a recommendation and a cost. | A wait for the operator. |
| D7 | 016 items to plan now. | Only those that are S, self-contained, need no operator input and have a clear test: HTTP timeout test, upgrade-from-release test, resume-parity assertion, generated reference docs with `--check`, `explain` / `stuck` / question dedupe, dead-man's switch with per-kind notice gaps, startup integrity check. The rest are operator decisions. | The operator may want a different first pick from 016's Top items. |
| D8 | 023 (shared `tracker/` base). | Planned (Task 15) as a pure refactor behind unchanged artifacts, built last so nothing else rebases on it. It is skipped if fewer than 40% of the lines match once measured (Step 1 of Task 15 decides, with numbers). | A skipped refactor stays on the list. |
| D9 | 020's open-backlog port block bullet. | A doctor warning at 80% of the port range in use, not an automatic release (a task that stays open is meant to keep its ports). | A manual cleanup when the range fills. |
| D10 | `send` of times with a zone label (020). | Local times in operator text carry the zone abbreviation (`14:00 UTC`); artifacts already run in UTC, so only their strings change. | Strings in operator text. |

---

## Operator decisions (not planned here)

Each entry says what is being decided, what I would pick, and the cost if that is wrong. Pick one and it becomes its own numbered item with its own spec and plan.

| Item | Decision | Recommendation | Cost if wrong |
| --- | --- | --- | --- |
| 016 #1 Claude usage census | Read Claude's 5-hour and weekly percent without running `claude` (one HTTP GET with an access-only token copy). Needs a rule for handling a login token. | Do it first of the big ones; it makes 007's capacity view true for Claude and removes the "warn after the cap" gap. | Capacity for Claude stays estimated from run results. |
| 016 #4 Host permits and host pressure | Hold workers (never kill) when memory is low, with hysteresis. | After 013 (parallel plans) is in use, not before. | Seven full suites at once on one host until then. |
| 016 #5 Long-lived setup tokens | Is a worker holding a long-lived model token acceptable under M4S, or must it stay in the login directory? | Keep the login directory until a login actually expires in practice. | Logins expire and race on servers. |
| 016 #6 Drain-and-resume and a reboot runbook | A safe maintenance state and a tested reboot recovery. | Plan it when the first planned reboot is needed. | A manual restart procedure. |
| 016 #7 Self-update with health probe and rollback | The last step of 003/009. Deploy change, touches the daemon's own checkout. | Not before the improvement lane exists. | None until then. |
| 016 #8 Impact-driven test selection | Defines "light checks" for 013. | Decide with 013, using the parallel suite's timings from Task 3 as the baseline. | Full suites on every parallel task. |
| 016 #9 Eval design | Mostly shipped as Phase 3 (008). | Close it unless Phase 3's report names a gap. | A duplicate item. |
| 016 provider caps (`monthly_spend`, model-specific) | A new hard-cap family with no reset time. | Add when a real `monthly_spend` message is seen. | A stuck account until noticed. |
| 016 worktree reclaim rules | Rules before any reclaim exists. | Write the rule down when a reclaim is first proposed. | None now (nothing reclaims). |
| 016 merge unknown-outcome model | Before 002a's reviewer bot merges. | Part of 002a, not this phase. | Belongs to 002a. |
| 016 CLI naming (16 nouns) | Fix naming before 012 adds `sb-tool`. | Decide in 012's spec. | A rename later with an alias layer. |
| 016 Mermaid export of plans | A cheap plan-in-PR diagram. | Skip until asked. | Nothing. |
| 002c macOS validation sandbox | Deny-default profile, or a VM or container on the Mac. | A VM or container: one policy for both hosts. Laptop mode is best effort and `doctor` says so. | The Mac stays allow-default with denials. |
| 002c cgroup per run | Closes the `setsid` escape. Needs a systemd scope or cgroup delegation, so a sudoers/unit change. | Do it with the next deploy change; low risk until then (hooks and checks already kill their group). | A `setsid` agent process can outlive its run. |
| 026 Evals on the server box, Codex answer sandbox, `evals: local`, `--personas-from-live`, a dashboard view of eval runs, a blocking Eval delta gate | Whether evals run on a server, and what a Codex worker may read. | Wait for the L-P3 baseline run. The gate becomes blocking only after three stable A/A runs. | Evals are laptop-only for now. |
| 026 review-judge pair-loop cap | The cap value (default `--max-usd` only). | Cap pairs at 200 per run and print when it bites (small; may be folded into Task 7 if the operator agrees). | Judge cost grows with findings x comments. |

---

## File map

| File | Task |
| --- | --- |
| `tests/` flaky tests, `scripts/repeat-test`, `src/switchboard/workflow/stack/*` or the test, `tests/test_account_health.py` | 1 |
| `tests/conftest.py`, `tests/isolation.py`, `tests/e2e/conftest.py`, `tests/test_isolation_rules.py`, `tests/e2e/test_p7_isolation.py` | 2 |
| `pyproject.toml`, `scripts/test-fast`, `scripts/suite-parity`, `tests/e2e/test_p7_parallel.py`, `AGENTS.md`, `switchboard/README.md` | 3 |
| `tests/` hygiene for GitHub and watcher fakes `[2b]`, Phase 1 scenarios | 4 |
| `web-ui/src/**/*.test.tsx`, `web-ui/e2e/*.spec.ts` | 5 |
| `web-ui/src/lib/status.ts`, `pages/Home.tsx`, `pages/TaskPage.tsx`, `components/*` (dashboard polish) `[2e]` | 6 |
| `src/switchboard/core/migrations.py` (N), `web/stage_reads.py`, `web/task_stage.py`, `prwatch/*.py`, `core/workspace_sweep.py`, `evals/*` | 7 |
| `src/switchboard/prwatch/*.py` | 8 |
| `src/switchboard/github_issues/*.py` `[2b]` | 9 |
| `src/switchboard/core/helpers*.py`, `core/runs.py`, `runtimes/{claude,codex}.py` `[2c]` | 10 |
| `src/switchboard/jobs/*.py`, `core/port_lease.py`, `core/workspace_sweep.py`, `channels/*`, `report/*` | 11 |
| `src/switchboard/core/hook_guard.py`, `core/agent_setup.py`, `workflow/repo_instructions.py`, `github_issues/brief.py` `[2b]` | 12 |
| `src/switchboard/linear/*`, `workflow/validation.py`, `web/models.py`, `core/config reload` | 13 |
| comments, docstrings, fences | 14 |
| `src/switchboard/tracker/` `[2b]` | 15 |
| `tests/test_http_client_timeouts.py`, `tests/test_upgrade_from_release.py`, `tests/fixtures/db/`, `src/switchboard/reference_docs.py` | 16 |
| `src/switchboard/cli.py`, `explain.py`, `stuck.py`, `core/questions` | 17 |
| `src/switchboard/jobs/deadman.py`, `channels/notify_limits.py`, `deploy/*`, startup integrity | 18 |
| `src/switchboard/core/model_call.py`, `improve/ux.py`, `web/improve_api.py`, `web-ui/src/pages/Improve.tsx`, `doctor.py` `[5a]` | 19 |

## Waves

A (start together): 1, 2, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 16, 17, 18, 19 (each in its own worktree; they touch different areas, and shared files are fenced). B: 3 (needs 2). C: 14 (docs and comments, after the others so it does not rebase on them). D: 15 (last; refactor behind unchanged artifacts). Then the final full gate with the parallel runner, once serial as a control.

Sizes: T1 S, T2 M, T3 M, T4 M, T5 M, T6 L, T7 M, T8 M, T9 M, T10 M, T11 M, T12 M, T13 M, T14 S, T15 M, T16 M, T17 M, T18 M, T19 M, final review.

---

### Task 1: Flaky tests: 019 and the tests that fail under load

**Files:** Create `scripts/repeat-test`. Modify the cause (code or test) of `tests/test_stack_kind.py::test_a_crash_inside_the_findings_write_leaves_nothing` (line 295), the load-sensitive timeout tests in `tests/test_account_health.py`, and `web-ui/src/components/NewTaskSheet.test.tsx` (025's `waitFor`).

**Interfaces:** `scripts/repeat-test <nodeid> [-n 50] [--load N]` runs the test N times in fresh processes (optionally with N CPU-burning processes alongside) and prints `pass/fail` counts and the first failure's output. Exit non-zero on any failure. This is the proof artifact.

- [ ] **Step 1: Reproduce.** Run `scripts/repeat-test tests/test_stack_kind.py::test_a_crash_inside_the_findings_write_leaves_nothing -n 50` and keep the failure rate (the README says about 1 in 3 on main; the p5a gate saw 4 in 40). Do the same for the two `test_account_health` timeout tests with `--load 4` (they failed under three concurrent suites). RED = a recorded failure.
- [ ] **Step 2: Find the race and name it in the commit message.** The test calls `manager.turn_finished(...)` ("idle, without the kick"), then patches `record_findings_tx` and calls `kind.steps.read(...)` itself; the suspect is a background engine kick or `w.settle()` task that reads the same step output before or between the patch and the direct call, so the "crash" lands in the wrong caller. Confirm with an event trace before changing anything. Fix the code if two readers can both accept the same output (then add the missing single-flight guard under test); fix the test if the test lets a background reader run (then pause it explicitly with the harness's own hook, not a sleep).
- [ ] **Step 3: Make the load-sensitive timeouts deterministic.** Replace wall-clock timeouts in `test_account_health` (the `timeout=0.7` style) with the fake clock or an event the fake CLI sets, so the result does not depend on CPU. The code under test is unchanged.
- [ ] **Step 4: Fix NewTaskSheet's `waitFor`** by waiting on the visible state the assertion is about (a role or label), not on timing.
- [ ] **Step 5: Prove it.** `scripts/repeat-test` on each fixed Python test: 50 of 50 serial and 50 of 50 with `--load 4`; `pnpm test -- NewTaskSheet` 50 times (`vitest --repeat 50` or a loop). Paste the output in the report.
- [ ] **Step 6: Commit** `fix(switchboard): 019 and load-sensitive flaky tests (P7 Task 1)`.

### Task 2: Parallel-test isolation: guard first, then fix what it finds

**Files:** Create `tests/isolation.py` (a pytest plugin), `tests/test_isolation_rules.py`, `tests/e2e/test_p7_isolation.py`. Modify `tests/conftest.py` (`pytest_plugins = ["tests.isolation"]`), `tests/e2e/conftest.py`, and whatever the guard finds.

**Interfaces:** The plugin provides, for every test (Python files under `tests/`):
- `worker_id` aware temp roots: `HOME`, `TMPDIR`, `XDG_CONFIG_HOME` and `XDG_CACHE_HOME` point at a per-worker directory under `tmp_path_factory.getbasetemp()` for the whole session, so nothing reads the operator's real home even in the unit tests (the E2E worlds already do it per world);
- a **bind guard**: `socket.socket.bind` raises `IsolationError` for any fixed port (not 0) unless the test carries `@pytest.mark.fixed_port`; `listen` on a unix socket outside `tmp_path` is refused;
- an **environment guard**: after each test the keys of `os.environ` and `os.getcwd()` equal their values before the test (a leak from `os.environ[...] =` or `chdir` outside `monkeypatch` fails the test that did it);
- a **repo write guard** at session end per worker: `git status --porcelain` of the checkout shows no new or changed file other than `tests/e2e/artifacts/` entries written under `SWITCHBOARD_UPDATE_ARTIFACTS=1`;
- a **registry guard**: a snapshot and restore for process-global registries (`intake.SOURCES` already has its fixture; add the others found by the audit, for example `m5_harness.WORLDS`, module-level caches and in-flight sets), failing a test that leaves one changed.
- `serial_only` and `fixed_port` markers registered in `pyproject.toml`.
A static test, `test_artifact_names_are_unique`, parses every `write_artifact("...")` / `write_world_artifact(..., "...")` literal in `tests/` and fails on a name written by two different test functions.

- [ ] **Step 1: Write the failing scenarios.** In `tests/test_isolation_rules.py` (a pytester-style file; the plugin's own behaviour is the product here): a test binding port 8700 is reported as an isolation failure; one that sets `os.environ["X"]` without monkeypatch fails; a duplicate artifact name fails the static test. In `tests/e2e/test_p7_isolation.py`: two `M4RWorld`s started in the same process on one `tmp_path_factory` base do not share a state dir, a port lease, a `HOME` or a git config (assert distinct paths and that a hook written in one is invisible in the other).
- [ ] **Step 2: Run them**; expected FAIL (no plugin).
- [ ] **Step 3: Implement the plugin.**
- [ ] **Step 4: Run the whole suite once with the plugin on, serial** (`-n 0`), in the background; every failure it reports is a real shared-state use. Write the list in the task report under the headings: fixed port, env leak, cwd leak, repo write, global registry, artifact collision, real `HOME` use. Fix each at its cause (give the test a `tmp_path`, `monkeypatch`, or the world's own dir). A test that truly needs a fixed port or serial order gets `@pytest.mark.fixed_port` / `serial_only` with a one-line reason; the report counts them (target 0).
- [ ] **Step 5: Run** the isolation tests, the touched suites and ruff. **Commit** `test(switchboard): isolation guard for parallel runs (P7 Task 2)`.

### Task 3: Run the suite in parallel with pytest-xdist

**Files:** Modify `pyproject.toml` (dev dependency `pytest-xdist==<exact, at build time>`; marker `parity`), `AGENTS.md` (the "Run the tests" paragraph), `switchboard/README.md` (testing section). Create `scripts/test-fast`, `scripts/suite-parity`, `tests/e2e/test_p7_parallel.py`.

**Interfaces:**
- `scripts/test-fast [pytest args]`: `uv run pytest -n ${SB_TEST_WORKERS:-min(cpus,6)} --dist loadfile -m "not live and not serial_only and not parity" ...`, then a second serial invocation `-m serial_only` if any such tests exist; exit non-zero if either fails. `-n 0` anywhere makes it the old serial run.
- `scripts/suite-parity [--files ...]`: runs pytest serial and parallel with `--junitxml`, compares the sets of node ids by outcome, runs `git diff --exit-code tests/e2e/artifacts`, prints the wall time of each and the speed-up, and exits non-zero on any outcome difference or artifact change.
- `tests/e2e/test_p7_parallel.py` (marker `parity`, excluded from the parallel run itself): spawns `scripts/suite-parity --files <one module per world family: test_m4_delivery.py, test_m4r_recovery.py, test_p2_judge.py, test_p1_port_lease.py, test_p5a_store.py (if present), test_m5_harness_smoke.py>` and asserts exit 0.

- [ ] **Step 1: Write the failing scenario** `test_parallel_matches_serial` (above). RED: `-n` unknown option before the dependency is added.
- [ ] **Step 2: Add the dependency and scripts; run the parity E2E.** It must pass: same outcome sets, artifacts untouched. If a module disagrees, that is Task 2's finding class: fix the shared state, do not exclude the module.
- [ ] **Step 3: Full-suite parity, once, in the background:** serial control (about 55 minutes) and `scripts/test-fast`. Commit the numbers as `docs/superpowers/research/reports/<date>-suite-parallel.md`: wall time serial and parallel, workers, the 30 slowest test files and tests (`--durations=30`), the `serial_only` list (target empty) and the memory high-water mark (`/usr/bin/time -l` on macOS, `-v` on Linux). Add `xdist_group("heavy")` marks only for files that the durations show cap the speed-up.
- [ ] **Step 4: Run it twice more** and show the same pass set both times (an ordering-sensitive test shows up as a difference).
- [ ] **Step 5: Update AGENTS.md** ("Run the tests from `switchboard/`: `scripts/test-fast`, or `uv run pytest -q -n 0` for the serial control") and README; keep the existing wording otherwise.
- [ ] **Step 6: Commit** `test(switchboard): pytest-xdist parallel runner and parity check (P7 Task 3)`.

### Task 4: Test hygiene and missing scenarios `[2b]` (Python)

**Files:** `tests/fakes/fake_gh.py` (or its path on the branch), `tests/e2e/p2_harness.py`, `tests/e2e/test_p2_*.py`, the GitHub issues world (`IssuesWorld`) and its tests, Phase 1 scenario files, `tests/e2e/p2e_tasks.py` `[2e]`.

**Items** (each fixed unless marked dropped):
- **021 fakes:** `fake_gh` keeps one store per PR (merge `pr_reads` and `prs`). Fix.
- **021 missing E2Es:** the delta head-kv rollback and below-minimum memo; hostile plan names and refused admission in merge-next; the job wiring and `judge_enabled`; the live judge on the `worker_cli` path (a `-m live` test only). Add the four scenarios; the last is live-marked.
- **022 tidiness:** `IssuesWorld` uses `setdefault` for `enabled` (it forces True over a caller's False); the restart test's real 120 s fake sleep becomes the world's fake clock; the rewritten `hosts.yml` canary is registered in `planted` and the `labelled by <login>` reason joins the canary list; `edit_and_close` artifact shows the transfer text again; `pytest` import moved to the top of its module. Fix all.
- **022 missing scenarios:** a 410 on POST and a read failure on the sixth attempt (write-back); a foreign marker, nested `<!--`, a fenced comment, `http:` and trailing-path refs, small caps in the brief/ref table. Add as table rows and two scenarios; the `server_mode` scenario gets a full server config and the uid-0 branch.
- **020 Review Focus 2:** a CLI cancel while the daemon is down (one scenario, in the M4R world).
- **025 test world:** `p2e_tasks.py` no longer puts every account on cooldown for the server's life (cooldown only in the scenarios that need it), and a pinned `SWITCHBOARD_E2E_P2E_PORT` no longer keeps a stale seed (reseed on start).
- **Dropped:** 021 "No E2E covers ... the job wiring" if `judge_enabled` wiring is already asserted in the p5a/p2 schedule tests at build time (check, then drop with the test id as the reason).

- [ ] **Step 1: Write each scenario first and see it fail or, for pure cleanups, see the old test pass for the wrong reason** (assert the clock was not slept: the restart test runs in under 2 seconds). RED output in the report.
- [ ] **Step 2: Implement; Step 3: run the touched suites, ruff.**
- [ ] **Step 4: Commit** `test(switchboard): fakes, tidiness and missing scenarios (P7 Task 4)`.

### Task 5: Test hygiene on the web side `[2e]` `[2c]`

**Files:** `web-ui/src/**/*.test.tsx`, `web-ui/e2e/*.spec.ts`, `web-ui/src/lib/status.ts` (test only).

**Items:**
- **025:** `CapacityStrip` stale and no-usage lines; status priority (a task waiting on you and on an account reads "Needs you"); Cancel in the phone sheet; `/settings/agents` at phone width; the decision card's `via`; the report page's https-only guard on the PR link (vitest); `closeTaskPath` pinned against the schema's operation (a vitest reading `openapi.json`); the tap-target check covers `a`, `[role=button]`, `summary` as well as button, input, select, textarea, and the rp spec's tab-bar check is restored to cover phone and desktop separately; `p2e_task_page.e2e.json` stops echoing the spec's own constants: it asserts the sentence for each state from the state table in one place and a mismatch fails (an intentionally wrong sentence in a scratch run shows RED).
- **025 `PreloadedReads` order:** a stable order for equal attempt and `created_at` (tie-break on id); add the test.
- **027 / 025 browser coverage:** Start on an `implement` proposal as a Playwright flow `[2c]`.
- **Dropped:** "Telegram's line cannot say whether Telegram is set up" belongs to Task 6 (needs an endpoint).

- [ ] **Step 1: Write the missing tests**; those pinning existing behaviour pass at once, so for each prove it can fail by breaking the code in a scratch edit and recording the failure (RED) before reverting. **Step 2: Run** `pnpm test`, `pnpm build`, the affected `pnpm e2e:*`. **Step 3: Commit** `test(switchboard-web): missing dashboard tests (P7 Task 5)`.

### Task 6: Dashboard polish `[2e]` `[2c]`

**Files:** `web-ui/src/lib/status.ts`, `pages/Home.tsx`, `pages/Tasks.tsx`, `pages/TaskPage.tsx`, `components/{StatusPill,StatusRing,CrewRow,Sheet,QueueList,CommandPalette,CapacityStrip}.tsx`, `lib/undo.ts`, `pages/settings/General.tsx`, `src/switchboard/web/home_api.py`, `web/health_api.py`.

**Items, fixed unless marked:**
- **Capacity:** the tab badge and Home's "needs you" count come from one function; `USAGE_FRESH_S` is read from the API's `usage_fresh_s` field instead of copied; Settings calls `capacityOf` once (memoised).
- **Task page:** the PR row shows the watch's last error; the phone action bar gets an overflow menu with the secondary actions; `Sheet` gets its own class (the shared `.new-sheet` stays for the new-task sheet).
- **Status:** an idle manual run reads the same word on the task page ("Waiting") as on its row; `StatusPill` and `StatusRing` share one markup helper; `CrewRow` resolves the status once.
- **Touch targets:** the 44 px rule applies to `@media (pointer: coarse)` only; desktop density returns to the compact size.
- **Undo and flush:** a hidden-tab flush awaits the refresh before it resets.
- **Settings:** "Same as all" compares as a set (order-insensitive); Telegram's line states whether Telegram is configured, from a new boolean `telegram_configured` in the existing `/api/health` payload.
- **Decisions dock:** show the decision's `via`; Chat's dock gets a "this run is gone" state when the run behind a decision no longer exists.
- **Command palette:** the `" "` nudge filters until the next keystroke only (no one-render flicker).
- **Up next:** `QueueList`'s row menu becomes the shared `RowMenu` (keyboard accessible).
- **Home listing:** a workflow task with a "finished" item is listed under Moving or Ready, not both: the non-actionable item is dropped from Ready (025's own recommendation).
- **Focus:** the Tasks list's focus marker is cleared after a failed action.
- **Delivered tasks with PR watches off:** Home shows a "Delivered" row (the Ready row no longer needs an open watch).
- **Activity:** a Codex tool result `declined` counts as an error; the live stream refetches only the views that show the changed run (task view and Home), not every list, and at most once per 500 ms.
- **Helper state `[2c]`:** a helper's state change emits a live event (`helper.state`) the task page subscribes to.
- **Dropped:** the "Status priority" and "Capacity strip" test gaps are Task 5.

- [ ] **Step 1: Write the failing tests first**: vitest per item (`status.test.ts`, `Home.test.tsx`, `TaskPage.test.tsx`, `SettingsCards.test.tsx`, `LiveEvents.test.tsx`), one Playwright flow at 390 and 1280 widths for the overflow menu and the live helper event, and a pytest scenario for `telegram_configured` and the `helper.state` event. RED output in the report.
- [ ] **Step 2: Implement; Step 3: run** `pnpm test`, `pnpm build`, `pnpm e2e:p2e`, `pnpm e2e:rp`, the axe check on changed pages, pytest for the API changes, `pnpm gen:api`.
- [ ] **Step 4: Commit** `feat(switchboard-web): dashboard polish from the Phase 2e and 2c leftovers (P7 Task 6)`.

### Task 7: Performance and indexes (owns the migration)

**Files:** `src/switchboard/core/migrations.py` (entry N), `web/stage_reads.py`, `web/task_stage.py`, `prwatch/{delta,poller,gh_reads,store}.py`, `core/workspace_sweep.py`, `core/helpers.py` `[2c]`, `evals/review_judge.py`, `tests/e2e/test_p7_perf.py`.

**Interfaces:** Migration N, additive only: `CREATE INDEX IF NOT EXISTS pr_watches_task ON pr_watches(task_id)`, an index on `publication_ops` for the lookup `_pushed_head` makes (its `url` or `task_id` plus `kind`, whichever the query filters on), and `helper_of(child_id)` / `helpers(parent_task_id)` as needed by `helper_children` `[2c]`. `web/stage_reads.py` gains `stages_for(conn, task_ids) -> dict[str, Stage]` computing stage and next action for many tasks with three batched queries instead of per-task queries; `helper_children` becomes one joined query.

**Items:**
- **025:** stage and next action batched; the 200-task timing check; stack-review snapshots read once per page, not per stack task.
- **027:** `helper_children` one query; closed helper children and orphan helper rows no longer distort `DONE_MAX` and the done count (count rows actually shown).
- **021:** `_pushed_head` no longer scans every `publication_ops` row per poll (indexed lookup); `reviews_page` handles more than 200 reviews by paging; the snapshot's two queries per watch become one; "check now" runs its GitHub reads off the request path (the request returns 202 with the watch's current state and the poll runs as a task); `exists_at` and the delta's `create_draft` / `repo_for` blocking work move to `asyncio.to_thread`.
- **020:** the workspace sweep's `_candidates` is bounded (`LIMIT` per pass with a stored cursor, and only tasks closed more than a minute ago), so an installation with thousands of closed tasks does not scan them every ten minutes.
- **022 `[2b]`:** `Notes` are no longer overwritten per row on a long backlog, and a long backlog's pages are fetched with a cap per poll (the cursor carries on next poll).
- **026:** none here (operator decision).
- **016 section 6 scale fixture:** a 401-task code-generated dashboard fixture (`tests/e2e/p7_scale.py`) used by both the timing check and the browser check.

- [ ] **Step 1: Write the failing scenarios** in `test_p7_perf.py`: seed 200 tasks (and 401 for the browser run) in a world and assert the Home and Tasks API reads execute no more than 12 SQL statements in total, counted by a connection trace (`conn.set_trace_callback`), and complete under a fixed budget measured in statements, not seconds; a watch with 1,000 `publication_ops` rows polls without a table scan (assert the plan with `EXPLAIN QUERY PLAN` uses the index); 250 reviews are all read; "check now" returns before the GitHub fake is called (the fake is gated by an event the test releases); the sweep with 5,000 closed tasks handles at most the page size per pass and finishes all in the expected number of passes. Add a Playwright scale check at 390x844 and 1280x800 for the 401-task fixture (no horizontal scroll, the first row visible).
- [ ] **Step 2: Run them**; FAIL. **Step 3: Implement.**
- [ ] **Step 4: Run** `tests/test_migrations.py` (and the upgrade-from-release test of Task 16 once it exists), the p2, p2e and m4 suites, `pnpm e2e:p2e`, ruff.
- [ ] **Step 5: Commit** `perf(switchboard): batched reads, indexes and bounded scans (P7 Task 7)`.

### Task 8: PR watcher correctness (021)

**Files:** `src/switchboard/prwatch/{poller,notices,store,delta,actions,fixup,merge_next}.py`, `tools/pr_watcher_audit.py`, `core/hook_guard.py` (docstring only), tests in `tests/e2e/test_p2_*.py`. Artifacts that change on purpose are named in the report.

**Items, fixed unless marked:**
- **Watcher:** a failed merge hook is retried (the watch records `merge_hook_pending` and the next poll of the stopped watch retries it up to 5 times, then an event and a notice); a crash between creating a draft and posting its notice is repaired at the next poll (a draft without a notice gets its notice with the Start button); a resent notice carries its buttons; the "at most once" wording in `notices.py` is corrected to what is true ("the notice is sent once; after a crash it may be sent twice, never zero times").
- **Counting and notices:** `OPEN_ITEM_SQL` trims all whitespace, not only spaces (a review whose body is only a newline counts as empty); the comments notice does not fire for an empty APPROVED review; the judge's root query excludes Switchboard's own login; a second reply at the same head after a finished judgement is judged once (a no-duplicates rule keyed on the reply id); a discarded judgement does not move its markers on.
- **Robustness:** `poll_due`'s catch-all counts a failure against the row as it is now, not as it was before the pass; "check now" on a poisoned row returns the row's error, not 500.
- **Fix delivery:** the hook question warns that `restore_hooks` reverts the PR's own committed hook files; the `hook_guard.py` docstring no longer says Claude loads project settings; the kv key `workflow.checkout_sha.<task>` is dropped when the task closes.
- **Audit (`audit pr-watchers`):** `first_page_only` no longer flags `/reviews` and `gh pr view --comments`; `_LOOP` needs a loop construct that polls (`while`, `for ... in`, `watch`, `sleep` together); `_STATE` is anchored; `stops_early` looks at every poll of a watch, not the last; the audit imports public helpers (`cache_ttl` exports them); it prints a path relative to the repo.
- **Smaller:** a stack refusal on Start review writes one event per distinct reason, not one per tap; the jq constant is derived from its endpoint's field list; `pr_checks` reuses `_gh`; the file and compare caps are flagged by a count of what was cut, not by list length.
- **Dropped:** none.

- [ ] **Step 1: Write the failing scenarios**, one per behaviour change in the `p2` world: merge-hook failure then success on the retry; crash between draft and notice (kill the world between the two steps, restart, notice appears once with its button); newline-only review; empty APPROVED; own-login comment; second reply at the same head; discarded judgement; poisoned-row check-now; double tap on a refused Start. Audit heuristics: a fixture per rule (a table of snippets with expected flags).
- [ ] **Step 2: Run**; FAIL. **Step 3: Implement. Step 4: Run** `tests/e2e/test_p2_*`, `tests/test_pr_watcher_audit.py`, ruff; review the artifact diffs.
- [ ] **Step 5: Commit** `fix(switchboard): PR watcher leftovers (P7 Task 8)`.

### Task 9: GitHub issues intake and write-back `[2b]` (022)

**Files:** `src/switchboard/github_issues/{poller,intake,writeback,outbox,brief,gh,refs}.py` (names as on the branch), `core/config.py` (validator message), `evals` config (`eval_config`), tests in `tests/e2e/test_p2b_*.py`.

**Items, fixed unless marked:**
- **Phase 3 `eval_config` turns `github_issues` off.** Fix, with a scenario that an eval world never polls GitHub.
- **Intake and polling:** a label added after a first read is noticed (`needs_confirmation` rows are re-read on a bounded schedule, and a row whose labels are unchanged is not re-read every poll); the cursor stops oscillating when more than 200 static rows sit in the overlap window (advance past rows already seen); a non-`AdmissionRefused` error inside `admit_delivery` rolls the `new` row back or marks it `error` (never leaves it unlinked); Start and deliver answer 409 at once when a poll holds `poll_lock`; the refused-row backoff is stored in kv, so a restart does not reset it to 60 s.
- **Write-back:** `since` comes from GitHub's own server time header (fall back to local minus 1 minute); an edited comment whose marker is no longer last is not posted again after a lost answer (the marker search covers all of the issue's comments by the app login, not only the last); the in-flight set is a DB claim (a row state `posting` with a lease), which protects two daemons on one state dir, and the CAS losing path gets a test; a bare 429 or 408 without retry headers does not count as an attempt (backoff only), and 408 and 409 are uncertain, not certain; a configured draft on a non-default base keeps the "as a draft" wording; a malformed succeeded PR receipt yields `error`, not `stopped`.
- **Brief and text:** `body_cap_chars` larger than `brief_cap_chars` is a config error; `strip_hidden` is idempotent and its note counts only dropped hidden parts; `parse_issue_ref` rejects whitespace, `?`, `#` tails and trailing slashes (strict form `owner/repo#n` or the exact issue URL); the zero-width joiner in the prose "Switchboard: opens" is removed (cosmetic, one line).
- **gh layer:** the status regex anchors to gh's own line (`^gh: .* \(HTTP (\d{3})\)$`); a `TMPDIR` with a space no longer raises (the request body goes by `--input -` on stdin); negative allowlist table entries fail for the reason in the table's label; the validator message names `gh_config_dir` once.
- **Over-cap commit range:** unchanged (fails closed, acceptable; recorded as dropped). A delivery with more than 1,000 commits stays refused for closing words (dropped, none expected).
- **Live items L1 to L6:** operator, in Phase 0 (L-P2b); not planned.

- [ ] **Step 1: Write the failing scenarios first**, in the `IssuesWorld`: late label; cursor with 250 static rows; admit error; 409 on poll lock; restart keeps backoff; skewed clock; edited comment; two daemons (two worlds on one state dir) never post twice; 429 and 408; draft on a non-default base; malformed receipt; strict refs and `strip_hidden` as tables. RED output in the report.
- [ ] **Step 2: Implement; Step 3: run** all `p2b` scenarios and `m4l` (the shared code paths), ruff. Artifact diffs for `edit_and_close` and the write-back scenarios are read and listed.
- [ ] **Step 4: Commit** `fix(switchboard): GitHub issues leftovers (P7 Task 9)`.

### Task 10: Helper agents `[2c]` (027)

**Files:** `src/switchboard/core/{runs,helpers,helper_tests}.py`, `runtimes/{claude,codex}.py`, `web/helpers_api.py`, tests in `tests/e2e/test_p2c_*.py`.

**Items, fixed unless marked:**
- Lent slots count only helpers that are actually running; a test helper's parent and a parent whose request is still `requested` do not lend; an unrelated queued task cannot take a lent slot.
- `_helper_back_tx`'s status write checks the caller's transaction (assert), an outcome delivered after commit is not lost if `_deliver` fails (re-deliver on the next tick from the stored outcome), and the `RunClosed`/`CancelledError` block in `codex.py` and `claude.py` becomes one shared function.
- `_helper_early` entries are dropped when `try_start` returns early; a restarted child with no session keeps its brief (re-sent on start); Codex file-change approvals are checked against the helper rule in `_decide` (**security nit**: a read-only helper cannot approve a file change).
- `recover_tests` calls `rmtree` even when `release_worktree` raises (no disk leak) and has the `_TASK_ID` guard; the output tail and cap are correct when the summary alone fills the cap; a tick can cancel running checks of a test helper over budget.
- The dismiss cancel-failure path is tested; the per-proposal lock map is pruned when a proposal ends; a closed parent with a finished run drops its proposal.
- **Budget enforcement** runs on the helper's own usage events as well as on the tick (the helper stops within one event of its budget, not within one tick).
- **Dropped with reason:** "An approved `implement` delivery cannot use helpers itself (refused as `nested`)": that is the depth-1 rule by design, now documented in the helper section of HOW-IT-WORKS (Task 14); "Closed helper children count toward `DONE_MAX`" is handled in Task 7.

- [ ] **Step 1: Write the failing scenarios** in the 2c world: slot lending table (running, requested, test parent, unrelated queued); a failed `_deliver` then restart redelivers once; a Codex file-change approval from a read-only helper is declined; `release_worktree` raising leaves no directory; a budget crossed mid-run stops the helper at the next event; the dismiss cancel failure; lock pruning. RED output in the report.
- [ ] **Step 2: Implement; Step 3: run** `tests/e2e/test_p2c_*`, `test_m4r_*` (shared runtime code), ruff.
- [ ] **Step 4: Commit** `fix(switchboard): helper agent leftovers (P7 Task 10)`.

### Task 11: Phase 1 leftovers (020)

**Files:** `src/switchboard/core/workspace_sweep.py`, `core/port_lease.py`, `jobs/backlog.py`, `channels/telegram.py`, `report/{digest,render}.py`, `doctor.py`, `src/switchboard/channels/notify.py`, `deploy/sudoers` comment, tests in `tests/e2e/test_p1_*.py`.

**Items:**
- An unregistered repo warns once per change of the closed-task set (kv remembers the list), not every ten minutes, and records an event once.
- The M4S sudoers comment states the real name count (read from the file's own list by a test).
- Callback taps (button presses) count as "back" for the digest-after-silence.
- Lease lifetime (D9): the doctor `isolation` line warns at 80% of the port range leased; no automatic release.
- A transient port wait does not burn a backlog item: the item is marked started only when the run begins; a wait leaves it `ready` with a note "waiting for a free port block".
- Times in the report and digest carry a zone abbreviation (D10).
- A manual start waiting for a port block shows a note on the task ("Waiting for ports") instead of nothing.
- A stale `backlog.pin.<task_id>` kv is cleared when a pinned task stops without finishing.
- (Review Focus 2 scenario is in Task 4. The `_candidates` bound is in Task 7.)

- [ ] **Step 1: Write the failing scenarios** in the P1 world: digest after a callback tap; a backlog item waiting for ports is picked again once ports free up; the manual-start note; the pin kv cleared after a cancel; zone strings in the report (artifact change, named); doctor warns at 80%; sudoers count test. RED output in the report.
- [ ] **Step 2: Implement; Step 3: run** `tests/e2e/test_p1_*`, `tests/test_doctor.py`, `tests/test_deploy.py`, ruff.
- [ ] **Step 4: Commit** `fix(switchboard): Phase 1 leftovers (P7 Task 11)`.

### Task 12: Security nits and the agent-config gate

**Files:** `src/switchboard/core/agent_setup.py`, `workflow/repo_instructions.py`, `core/hook_guard.py`, `github_issues/brief.py` `[2b]`, `evals/review_judge.py`, `doctor.py`, `tests/e2e/test_m4_agent_config.py`, `tests/e2e/test_m4s_*.py`.

**Items:**
- **002c agent-config gate gaps (M4 final security review M8):** the gate also covers files that `CLAUDE.md` / `AGENTS.md` import with `@path` (resolved relative to the importing file, followed up to the depth the CLI follows, each target checked against the same rules as a direct instruction file), and edits made through a symlink that already existed at the base commit (the gate resolves each changed path's real target and refuses a target outside the worktree or a change to a link's destination). A refusal is an event and a plain-words blocker on the task, never silent.
- **Review replay's reviewer grant role (026)** is derived from the repo's config instead of set by hand.
- **Helper file-change approval (027):** covered in Task 10; here only the test matrix is shared.
- **Hostile-input table** for the gate: `@../outside`, `@/etc/passwd`, `@~/.ssh/config`, a link to `/proc/self/environ`, a link that changed target between base and head, `@` inside code fences and URLs (not imports), an import cycle, a 1 MB file, a case-different path on macOS.
- **Dropped:** the `strip_hidden` and `parse_issue_ref` hardening is in Task 9; the allowlist negative-entry reasons are in Task 9.

- [ ] **Step 1: Write the failing scenarios** in the M4 world (agent-config scenarios exist; extend them with the table above), RED output in the report. **Step 2: Implement. Step 3: Run** `tests/e2e/test_m4_agent_config.py`, `test_m4s_config_gate.py`, `test_m4s_*`, doctor, ruff.
- [ ] **Step 4: Commit** `fix(switchboard): agent-config gate follows imports and links (P7 Task 12)`.

### Task 13: 002c: `step_id`, tracker reconciliation, config reload, park on input

**Files:** `src/switchboard/workflow/validation.py`, `web/models.py` (`ValidationOut.step_id`), `web-ui` timeline, `linear/intake.py` (reconcile), `config.py` / `cli.py` (reload), `core/runs.py` (park), tests in the M4, M4L and M4R worlds.

**Items:**
- **`step_id` in `ValidationOut`:** add the field from the validation row; the timeline uses it instead of inferring (`web-ui/src/components/WorkflowTimeline.tsx`). Test: a task with two steps, each with a validation, shows each under the right step; the OpenAPI types are regenerated.
- **Tracker reconciliation (Symphony gap 1):** Step 1 is a check: does `linear/intake.py` already re-fetch running tasks' Linear state every tick and before a restart, and stop a run whose issue was cancelled or left the active states? Write the answer in the report with the file and line. If yes, add the missing E2E only (the M4L world: an issue cancelled in Linear stops the run on the next tick). If no, implement it behind the existing poll (batch the ids, one request per tick), with a scenario for cancelled, done-elsewhere and moved-out-of-active states, and the same for `[2b]` GitHub issues (a closed issue).
- **Config reload with last known good (gap 2):** `switchboard config reload` (and a "Reload" button in Settings, Advanced) re-reads `config.yaml`, validates it; on success swaps the hot-reloadable parts (hooks, validation, delivery, jobs cadences; not accounts, repos' paths, sandbox, egress or bind addresses) and keeps the previous good config on any error, showing the error; an agent can never trigger it (Core-only route, operator-authenticated); an open task keeps its repo's hooks (the snapshot taken at admission). The list of hot-reloadable fields is a constant with a test that every `Settings` field is in exactly one of two lists.
- **Park on an input request (gap 3):** Step 1 is a check: can any Switchboard runtime raise an input or approval request that Core does not auto-deny, such that M4R would restart the run instead of waiting? Answer with the code reference. If no such request exists, close the item with the reference as the reason (no code). If one exists, park the run as `waiting_input` instead of a stall restart, with a scenario.

- [ ] **Step 1: Write the failing scenarios for the parts that apply** (above); RED output in the report. **Step 2: Implement. Step 3: Run** the M4, M4L and M4R suites touched, `pnpm test`, `pnpm gen:api`, ruff.
- [ ] **Step 4: Commit** `feat(switchboard): validation step id, reconciliation check, config reload (P7 Task 13)`.

### Task 14: Comments, docstrings and docs

**Files:** the files named in each item; `HOW-IT-WORKS.md`; no tests (no behaviour changes).

**Items:** the 022 comment hygiene (a stale "read once" comment above `commit_count`; `publication.py` fence comment restored to `# P2b Task <n>`; fences in one style; config `Any` typing replaced by real types where a type exists); the `agent_title` docstring gets the GitHub branch; the validator message wording; 024 Scout-on-servers doc line (Scout's route out is the operator's; the doctor line comes in Task 19); the helper depth-1 rule in HOW-IT-WORKS; the 020 stale sudoers comment (done in Task 11, check only). Also: a short "Running the tests" section in HOW-IT-WORKS pointing at `scripts/test-fast`.

- [ ] **Step 1: Make the edits. Step 2: run** `tests/test_docs_*` (docs pinned by tests) and ruff. **Step 3: Commit** `docs(switchboard): leftover comments and docs (P7 Task 14)`.

### Task 15: A shared `tracker/` base for Linear and GitHub issues `[2b]` (023)

**Files:** Create `src/switchboard/tracker/` (outbox state machine, notice dedupe, fenced brief and provenance checks, cursor and backoff rules). Modify `linear/*`, `github_issues/*`.

**Interfaces:** Each shared part is a module with the same function signatures both trackers already use (`Outbox`, `dedupe_notice`, `fence_brief`, `Cursor`/`Backoff`), parameterised by a small `TrackerSpec` (API names, field names, wording). Behaviour does not change.

- [ ] **Step 1: Measure first.** Diff `linear/outbox.py` against `github_issues/outbox.py` (and the other three pairs) and write in the report how many lines truly match. Under 40% for a pair: leave that pair separate (D8) and say why.
- [ ] **Step 2: Move one part at a time** (outbox, then dedupe, brief, cursor), running the Linear and GitHub issues scenario suites after each; the artifacts must be byte identical, which is the test. There is no new test: the existing scenarios are the proof.
- [ ] **Step 3: Run** `tests/e2e/test_m4l_*`, `test_p2b_*`, `test_m4s_published_text`, ruff; `git diff --stat` shows net lines removed.
- [ ] **Step 4: Commit** `refactor(switchboard): shared tracker base (P7 Task 15)`.

### Task 16: 016 test techniques and generated reference docs

**Files:** Create `tests/test_http_client_timeouts.py`, `tests/test_upgrade_from_release.py`, `tests/fixtures/db/` (one SQLite file per shipped release, built by a script from each release tag's migrations), `scripts/make-release-db`, `src/switchboard/reference_docs.py`, `docs/superpowers/reference/{cli,config,events}.md` (generated), `tests/test_reference_docs.py`. Modify `tests/e2e/test_m4r_recovery.py` and `test_m5_*` restart scenarios (resume parity).

**Interfaces:**
- `reference_docs.render_cli() -> str` (from the real argparse tree), `render_config() -> str` (from the `Settings` models: key, type, default), `render_events() -> str` (event kinds found by scanning `record_event("...")` literals); `switchboard docs generate [--check]` writes the three files or, with `--check`, exits non-zero and prints a diff when they differ (`tests/test_reference_docs.py` runs `--check`).
- `tests/test_http_client_timeouts.py`: builds each transport's client (Telegram, GitHub `gh` wrapper, Linear, the model client, the egress proxy upstream) and asserts an explicit, non-default timeout; a new client without one fails.
- `tests/test_upgrade_from_release.py`: for each fixture database (v1.0.0 and each later released schema), open with `store.connect` (which migrates) and assert the version, the row counts and a read through the dashboard API; also a bare `ADD COLUMN` probe and a locked-database case (second connection holding a write lock: migration times out with the documented error, no half state).
- Resume parity: in the M4R and M5 restart scenarios, a run resumed after a daemon restart reaches the same verdict and the same artifact as the uninterrupted run (one added assertion comparing both worlds' result rows).

- [ ] **Step 1: Write the failing tests** (they fail by import or by missing fixtures). **Step 2: Implement the generators and fixture builder; generate the files.** **Step 3: Run** the new tests, `tests/test_migrations.py`, the restart scenarios, ruff.
- [ ] **Step 4: Commit** `test(switchboard): upgrade fixtures, timeout test, generated reference docs (P7 Task 16)`.

### Task 17: `explain`, `stuck` and question dedupe (016 top item 10)

**Files:** Create `src/switchboard/explain.py`, `src/switchboard/stuck.py`. Modify `cli.py`, `core/questions.py` (dedupe), `web/api.py` (read routes), doctor (the `fix:` rule reused), tests `tests/e2e/test_p7_explain.py`.

**Interfaces:**
- `switchboard explain TASK`: read-only (database opened `mode=ro` in the CLI path; the API route uses the read connection), prints the task's state, why it is where it is, and the next action that unblocks it, each from existing facts (pending question, capacity wait, failing check, PR watch, helper). A test proves it writes nothing (a trace callback sees no non-SELECT).
- `refusals.REGISTRY`: one place mapping each refusal/blocker code to `(meaning, clear_command | None, pending_reason)`; `switchboard stuck` lists every blocked item with its clearing command or the reason it is pending; the doctor `fix:` lines read from the same registry.
- Question dedupe: one open question per condition (a key of condition kind + subject), auto-resolved with a receipt when the condition clears; a second raise of an open condition updates the existing question's time, not a new row.

- [ ] **Step 1: Write the failing scenarios**: a task blocked on capacity, on a question, on a failing check, on a PR comment each explains with the right next action; `stuck` lists them with commands that actually clear them (run each clearing command in the scenario and show the item gone); the same condition raised 50 times keeps one question and resolves with a receipt when cleared; `explain` and `stuck` perform no writes.
- [ ] **Step 2: Run**; FAIL. **Step 3: Implement. Step 4: Run** the touched worlds, ruff. Artifacts: `p7_explain.e2e.json`.
- [ ] **Step 5: Commit** `feat(switchboard): explain, stuck and question dedupe (P7 Task 17)`.

### Task 18: Dead-man's switch, notice limits and startup integrity check (016 top item 3 and the startup rows)

**Files:** Create `src/switchboard/jobs/deadman.py`, `deploy/switchboard-deadman.{service,timer}` and a `switchboard deadman check` command; modify `channels/telegram.py` (per-kind minimum gap), `app.py` (startup `PRAGMA quick_check`, periodic `integrity_check` job on a read-only connection with per-stage timing events), `doctor.py`, `deploy/README.md`.

**Interfaces:**
- The daemon writes a heartbeat file (`<state_dir>/heartbeat`, a timestamp, every minute; it already has `core/heartbeat.py`: reuse it). `switchboard deadman check` (run by an external systemd timer every 5 minutes as its own small process) reads the file and, when it is older than `deadman.stale_after_s` (default 600), sends one Telegram message "Switchboard is not running" using the bot token from a root-readable file, at most once per `deadman.min_gap_s` (default 3600), and "Switchboard is back" once when it recovers. It uses no daemon code path except the config file reader.
- `notice_limits`: each notice kind has a minimum gap in settings (`notices.min_gap_s: {kind: seconds}`, defaults for the kinds that can repeat); a suppressed notice is counted in kv and appended as "(+3 similar)" to the next one that goes out; the first notice of a kind is never delayed.
- Startup: `quick_check` at start (a failure refuses to serve with a plain message and a doctor `fix:` line), full `integrity_check` weekly in the JobRunner on a read-only connection, and `startup.stage` events with durations.

- [ ] **Step 1: Write the failing scenarios**: heartbeat stale gives one message, a second check inside the gap sends none, recovery sends one; a repeating notice kind is limited and the next one carries the count; a corrupted database (a page overwritten in the fixture) refuses to serve and says why; the integrity job reports "ok" in an event and a failure as a notice. Telegram is the existing `FakeApi`.
- [ ] **Step 2: Run**; FAIL. **Step 3: Implement. Step 4: Run** `tests/test_deploy.py` (unit files), `tests/e2e/test_m4_*` startup scenarios, doctor, ruff. Artifacts: `p7_deadman.e2e.json`.
- [ ] **Step 5: Commit** `feat(switchboard): dead-man's switch, notice limits, startup integrity check (P7 Task 18)`.

### Task 19: Phase 5a leftovers `[5a]` (024)

**Files:** `src/switchboard/core/model_call.py` (image input), `improve/ux.py`, `improve/schedule.py` (`UnwiredUxJudge`), `web/improve_api.py`, `web-ui/src/pages/Improve.tsx`, `doctor.py`, 5a's tests.

**Interfaces:**
- `ModelClient.ask(prompt, *, system, model, max_tokens=None, images: Sequence[Path] = ())` passes images to the SDK as image content blocks (size-capped at 5 MB each, at most 12); a real `ClaudeUxJudge` replaces `UnwiredUxJudge` (`ux.UxJudge` protocol unchanged); the UX job's model step then runs in the spare window and `UX_PENDING` is cleared; the Improve page's "model step off" note comes from a server flag (`ux_model_active`).
- Improve page: **Restart** and **Dismiss** buttons on an idea whose delivery failed or was cancelled (API routes exist; 5a's `FindingOut` gets `delivery_dead: bool`), and the dismiss invalidates `improveKeys.page`; the 409 `needs_confirmation` body opens the confirm dialog; the paste route checks the byte cap before parsing; `detail_md` is capped at 8,000 in `finding_out`; "this week" spend includes pending Scout usage.
- Doctor: a `scout route` line that says whether Scout has a configured route out on a server (R7 in the 5a ledger).

- [ ] **Step 1: Write the failing scenarios** in `ImproveWorld`: a UX run with a scripted image-capable judge files model findings and clears `UX_PENDING`; a spare window closed leaves it pending; restart and dismiss of a dead-delivery idea through the API; a 5 MB+1 image is refused; the doctor line on a server-mode world with and without a route. Vitest and a Playwright step for the buttons and the confirm dialog (phone and desktop widths, axe).
- [ ] **Step 2: Run**; FAIL. **Step 3: Implement** (a `-m live` test exercises the real image call). **Step 4: Run** `pnpm e2e:p5a`, `pnpm test`, p5a pytest files, `pnpm gen:api`, ruff.
- [ ] **Step 5: Commit** `feat(switchboard): UX reviewer model step, restart and dismiss, Scout doctor line (P7 Task 19)`.

---

## Self-review

- **Spec coverage:** 016 (Tasks 7 scale fixture, 16, 17, 18; the rest are decisions, each named); 002c (Task 13 `step_id`, reconciliation, reload, park; Task 12 agent-config gate; macOS sandbox and cgroup are decisions; suite speed is Tasks 1 to 3); 019 (Task 1); 020 (Tasks 7, 11 and 4); 021 (Tasks 4, 7, 8, 12 via hook_guard docstring in 8); 022 and 023 (Tasks 4, 7, 9, 14, 15); 024 (Task 19); 025 (Tasks 4, 5, 6, 7); 026 (decisions plus Task 12 and the cap in the decision table); 027 (Tasks 5, 6, 7, 10). Every item that is not planned is in **Operator decisions** or marked dropped with a reason in its task.
- **Parallel-test plan:** the guard (Task 2) comes first; the switch (Task 3) is only done once the parity E2E passes serial vs parallel with identical outcomes and byte-identical artifacts; the speed-up is measured and written down.
- **Type consistency:** interface names appear once where defined: `scripts/repeat-test` (T1, used T2/T3), `serial_only` and `fixed_port` markers (T2, used T3), `stages_for` (T7), `refusals.REGISTRY` (T17, also read by doctor), `ModelClient.ask(images=...)` (T19, matches 5a's `core/model_call.py`).
- **Proportion:** nineteen tasks over about 120 leftover bullets; no task adds a surface beyond a command, a doctor line or a section.
