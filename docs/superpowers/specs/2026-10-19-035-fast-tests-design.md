# 035 — A fast test suite: parallel runs, two tiers, no known flakes (design)

**Date:** 2026-10-19. **Roadmap item:** [035](../followups/README.md#035--a-fast-test-suite-parallel-runs-tiers-no-known-flakes). **Plan:** [2026-10-19-switchboard-035-fast-tests.md](../plans/2026-10-19-switchboard-035-fast-tests.md).

**Supersedes:** Tasks 1 to 3 of the unbuilt [Phase 7 plan](../plans/2026-10-15-switchboard-p7-leftovers.md) (flaky tests, the isolation guard, the xdist runner). The rest of Phase 7 is unchanged. This design keeps P7's good rules (fix at the cause, no retries, a guard before the switch) and adds the tiers, the budgets and the flake policy.

## 1. Why

The full suite takes about 2 hours when it runs next to other work, and about 55 minutes on an idle machine. It runs serially: about 7,500 tests.

Every build wave pays that time, and so does every gate:
- The P5a gate run took 1 h 50 min (7,454 passed) with three suites on the machine at once.
- Per-task agents run "the suites they touched". Nobody has defined that set, so agents either guess or run too much.
- Known flakes make a red gate ambiguous. Each one costs a rerun and a judgement call ("passed 3 of 3 alone, accepted").

Design B (031) is next, and it is built in waves. The suite has to be fast and trustworthy before then.

## 2. Decisions (operator, 2026-10-19)

| # | Decision |
|---|---|
| O1 | **Two tiers.** The **touched** tier takes 5 minutes or less and runs for every task. The **full** tier takes 20 minutes or less and runs at gates. |
| O2 | **Local only.** No CI. Both tiers run on the operator's machine, or wherever the controller runs. |
| O3 | **No known flakes.** Every known flake is either fixed at its cause or quarantined with an owner and a reason. The known list is in §5.4. |

## 3. Rulings (this spec settles what the decisions leave open)

Each ruling has its cost if wrong.

| # | Question | Ruling | Cost if wrong |
|---|---|---|---|
| R1 | Parallel runner | `pytest-xdist` (exact pin at build time; 3.8.0 was used for the measurements), with `--dist worksteal`. On the sample it beat `loadfile` by 22% (80.6 s against 103.3 s), because a long file no longer pins one worker. Nothing in `tests/` uses a module-, package- or session-scoped fixture (0 found), so per-test distribution keeps every fixture's meaning. | If a module-scoped fixture is added later, it runs once per worker. That is only slower, and the guard (R5) names it. |
| R2 | Workers | The number of **performance cores**: `sysctl hw.perflevel0.physicalcpu` on macOS (10 on this machine, out of 14), otherwise `os.cpu_count()`, capped at 10. `SB_TEST_WORKERS` overrides it, and `-n 0` gives the serial run. Not `auto`: the efficiency cores slowed git-heavy tests in the sample (high `sys` time). | A few minutes either way. One env var changes it. |
| R3 | The command | `uv run sb-test --tier touched` and `uv run sb-test --tier full`. A console script, `switchboard.devtools.sbtest:main`. It uses only the standard library plus pytest's entry point, and the daemon never imports it. `uv run pytest -q` keeps working unchanged as the serial control. | It ships in the wheel as a dev tool, a few hundred lines. |
| R4 | The tiering mechanism | A **static import map plus fixed rules** (§5.3), computed from the AST of `tests/` and the git diff on every run. There is no recorded state, no coverage and no testmon database. The same tree and the same base give the same selection. Markers were rejected: they are written by hand and drift. A hand-kept path map was rejected: 250 source files against 349 test files, and it drifts too. `--testmon` was rejected: it is stateful, it breaks with subprocesses and xdist, and two runs on one commit can select differently. | The import map misses tests that reach a module only through a world (an E2E artifact that changes because `channels/render.py` changed). The gate catches those, and the world smoke set (§5.3, rule 4) narrows the gap. That trade is O1's. |
| R5 | Isolation | A pytest plugin, `tests/isolation.py`, loaded by `tests/conftest.py`. It gives each worker its own `HOME`, `TMPDIR` and `XDG_*`. After each test it checks that `os.environ` and the cwd are unchanged, and it fails the test that changed them. At session end it checks that nobody wrote into the checkout. A static test refuses an artifact name that two tests write. | A strict guard turns up old leaks. Fixing them is the point. |
| R6 | Order | Longest first, using a committed per-file durations file, `tests/durations.json`. `sb-test --tier full --record-durations` refreshes it. The file only sets the order and the time estimate. It never changes which tests run, so a stale file costs speed, not correctness. | A stale file gives a longer tail. Any full run can refresh it. |
| R7 | A hang | `pytest-timeout`, 300 s per test (the slowest test measured 74 s under load). This is a net for a deadlock, which would otherwise hold a worker until the tier's budget runs out. It does not fix flakes. | A legitimately slow test must say so with `@pytest.mark.timeout(n)` and a reason. |
| R8 | Retries | **None, ever.** No `pytest-rerunfailures`, no Playwright `retries`, no vitest `retry`, and no longer sleeps. | None. |
| R9 | The budget check | `sb-test` prints the wall time against the tier's budget (touched 300 s, full 1,200 s). `--strict-budget` exits 3 when the time is over the budget. Plan checks use it, so "5 minutes" is something the build asserts, not a hope. | None. |
| R10 | Escalation | A change to a file that every test depends on runs the **full** tier, and says why: `pyproject.toml`, `uv.lock`, `tests/conftest.py`, `tests/e2e/conftest.py`, `tests/isolation.py`, `tests/e2e/m4_harness.py`, or `src/switchboard/devtools/sbtest/`. These are rare, and the 20-minute budget applies. | A task that touches the base harness waits 20 minutes. That is correct: every world derives from it. |
| R11 | Playwright in tiers | Build the dashboard **once**, then run the 13 Playwright configs in parallel (at most 4 at a time, each with its own server and free port) through `pnpm exec playwright test -c …`. The `e2e:*` scripts rebuild every time, so they are bypassed. The touched tier runs a config when its spec, its server or its config file changed. When `web-ui/src/**` changed it runs all 13, if Task 8's measurement fits in 240 s. If not, it runs `p2e` and `rp` plus any config named by the change, and Task 8 records which rule shipped. | One extra build of about a minute, if a script is ever used directly. |
| R12 | A newly found flake | `NewTaskSheet.test.tsx` "stays open when the request fails…" failed in the baseline (§4). It was not on the operator's list, but it is the 025 `waitFor` flake that P7 Task 1 already named, so it joins the list. | None. |
| R13 | `test_m4l_auth_key` "fails on main" | It **passed alone** in the baseline (1.7 s). It is therefore order-dependent: an earlier test leaks state that it reads. It is treated as an isolation bug and bisected (§5.4). | If it is really a main-only change, the bisect shows that within one run. |

## 4. Measured baseline (2026-10-19, this worktree at `16f36f09`, macOS, 14 cores of which 10 are performance cores)

I collected the tests with `--collect-only` and timed a sample of files. I did not run the full suite.

| What | Number |
|---|---|
| Collected | **7,549 tests**; 7,510 selected, 39 deselected (`live`). 349 test files: 213 in `tests/`, 136 in `tests/e2e/` (469 E2E tests) |
| Collection time | 15.0 s (20 s wall, including `uv run`) |
| `pytest-xdist` present? | **No.** The dev group is `pytest==9.1.1`, `pytest-asyncio==1.3.0`, `ruff==0.15.10` |
| Module-, package- or session-scoped fixtures in `tests/` | **0** |
| Full serial, historical | 55 min idle (P7 plan, 2026-10-15). 1 h 50 min with three suites at once (P5a gate run, 7,454 passed). 6.6 min at M4 (3,020 tests) |
| Slowest unit files (serial, alone) | `test_doctor.py` 412 tests in 51.3 s; `test_deploy_egress.py` 24.6 s; `test_heartbeat.py` 17.7 s; `test_hook_guard.py` 17.6 s; `test_m4s_fix_d.py` 8.4 s; `test_worktrees.py` 6.7 s; `test_deploy.py` 6.7 s. In contrast, `test_policy_capability.py` runs 168 tests in 0.3 s |
| Slowest E2E files (serial, alone) | `test_p3_eval_run.py` 10 tests in 69.6 s; `test_m5_harness_smoke.py` 16 tests in 52.0 s; `test_m5_restart_points.py` 36.5 s; `test_p2b_intake.py` 26.1 s; `test_m4r_usage_caps.py` 15.8 s; `test_m4_routine.py` 11.7 s; `test_m3c_flow.py` 11.2 s; `test_m4_delivery.py` 9.1 s; `test_m4s_egress.py` 7.0 s. A typical E2E test takes 3 to 7 s |
| Slowest single tests (under `-n 10`) | `test_p3_eval_run.py::test_caps_and_resume` 73.9 s; `test_m4_routine` 24.8 s; `test_p3_eval_run.py::test_max_usd_bounds_spend` 18.1 s; `test_m4_delivery` 14.8 s; `test_m3c_flow` 14.5 s; `test_doctor.py::test_no_m4s_line_holds_a_secret` 14.1 s |
| The world smoke set (m4, m4b, m4l, m4r, m4s) | 10.8 s wall, serial |
| The 13-file sample: serial, sum of per-file runs | **350.2 s** |
| The same 13 files with `-n 10 --dist loadfile` (xdist through `uv run --with`, so no file changed) | 103.3 s, 655 passed, 5 skipped |
| The same with `-n 10 --dist worksteal` | **80.6 s** (82.4 s wall): a **4.3x** speed-up, and the tail is the 74 s test |
| Full tier projection | 55 min / 4.3 is about **13 min** for pytest. Add about 5 min for web (below), about 18 min in total, under the 20 min budget |
| `ruff check .` | 0.4 s |
| vitest (`web-ui`, run in the main checkout, which has `node_modules`) | **1,073 tests, 96 files, 30.1 s** (`jsdom` was created 96 times, 112 s of worker time). 1 test failed in each of 2 runs; the named failure is `NewTaskSheet.test.tsx` "stays open when the request fails and closes only after it resolves" (`expected '/' to be '/tasks/t1'`) |
| Playwright | 13 configs, about 53 tests. Each `e2e:*` script rebuilds (`tsc` and `vite build`), and each config runs `workers: 1` with its own daemon on a free port. Not timed: this worktree has no `node_modules`, and building in the main checkout would write its `dist/`. Task 8 measures it first |
| Known flakes, run once alone | `test_stack_kind…findings_write_leaves_nothing` **failed**: the captured log shows the engine's own background `ReadOutput` reaching the patched `boom`. The other Python flakes passed once alone, which is what they always do (they fail under load or in suite order) |

## 5. Design

### 5.1 Parallelism

- `pytest-xdist` and `pytest-timeout` join the `dev` group (R1, R7).
- `sb-test` runs `pytest -n <workers> --dist worksteal -p tests.isolation …`, ordering longest first (R6).
- `addopts` stays serial (`-m 'not live'`), so a bare `uv run pytest` is the unchanged serial control and the parity check's reference.
- **Parity:** `sb-test parity --files …` runs the given files serially and in parallel with `--junitxml`. It compares the outcome of each node id and runs `git diff --exit-code tests/e2e/artifacts`. A difference means a shared-state bug, which is fixed at its cause. A file is never excluded to make parity pass.

### 5.2 Isolation: what shares state today, and what each piece does under `-n`

xdist runs each worker in its **own process**, so process-global state can no longer cross between workers. It can still leak between tests **within** a worker, as it does serially today. Only the filesystem, ports and the real home are shared **across** workers.

| Shared thing | Where | Under `-n 10` | Action |
|---|---|---|---|
| `Core.__init__.__defaults__` (the clock), `app.TICK_SECONDS`, `validation.sandbox_problem` | `World.__init__` through `monkeypatch` | per process; undone after each test | none |
| `intake.SOURCES`, `m5_harness.WORLDS` | the autouse fixtures in the two conftests | per process; reset after each test | none; the guard watches for new registries |
| `TZ` plus `time.tzset()` | the E2E conftest `_utc_zone` | per process; restored | none |
| `HOME`, `PATH`, `GIT_CONFIG_*` | each world's own `tmp_path/home`, through `monkeypatch` | per test | none |
| `HOME` in **unit** tests (no world) | `Path.home()` in `validation.py`, `home_confine.py`, `mcp_pins.py`, `backup_cli.py`, `doctor.py`, `improve/miner.py` | reads the operator's real home, and all workers share it | **R5:** per-worker `HOME`, `TMPDIR` and `XDG_*` for the whole session |
| Direct `os.environ[...] =` | `test_account_health.py:135,216` (inside try/finally) | safe today, but fragile | change to `monkeypatch.setenv`; the env guard enforces it |
| cwd | three `monkeypatch.chdir` calls | restored | the guard checks it |
| SQLite | always `tmp_path / …` | per test | none |
| Ports | every test binds `127.0.0.1:0`; 8700 appears only in assertions; `port_lease` is rows in the world's own database and never binds | safe | none |
| `tests/e2e/artifacts/*.e2e.json` | compared everywhere; written only with `SWITCHBOARD_UPDATE_ARTIFACTS=1` (72 uses), plus `UPDATE_GRAPH` companions | reads are safe. A **write** race happens if two tests write one name | a static test: one artifact name, one writer |
| The checkout | `dashboard_dir` already points away from `web-ui/dist` | safe | the guard checks `git status --porcelain` at session end |
| Wall-clock timeouts | `test_account_health` (`timeout=0.7`-style), `test_m4r_long_command`, `test_routine[on]` (real `TestClient` ticks) | **worse under load**: 10 workers is the load that broke them | fixed in Task 6 (§5.4) |
| Playwright `outputDir` | `playwright.config.ts` uses `test-results/`, the parent of every other config's `test-results/<name>/` | Playwright empties its `outputDir` at start, so a parallel m2b run deletes the others' traces | move it to `test-results/m2b` |
| Playwright servers | 13 use `tempfile.mkdtemp`; `p5a_demo_server.py` is a demo, not a config's server | safe | none |

### 5.3 The two tiers

`sb-test --tier touched [--base REF] [--dry-run]`:

The **changed set** is `git diff --name-only $(git merge-base HEAD <base>)` plus staged, unstaged and untracked files. `<base>` is `main` by default.

A test file is selected if:
1. **it changed** (`tests/**/test_*.py`);
2. **it imports a changed test helper**, transitively through helpers. The helpers are any non-`test_` module under `tests/`: worlds, fakes, `*_server.py`, `stack_fixtures.py`. A change to `m4_harness.py` itself escalates (R10);
3. **it directly imports a changed source module.** Both `import switchboard.a.b` and `from switchboard.a import b` count, through the test file's own imports only. A changed package `__init__.py` counts for every importer of the package. A changed non-Python file under `src/switchboard/<pkg>/` (prompts, schemas, templates, JSON) counts for the importers of any module of `<pkg>`;
4. **it is in the world smoke set**, always: `test_m4_harness_smoke`, `test_m4b_…`, `test_m4l_…`, `test_m4r_…`, `test_m4s_…`. That is 10.8 s serial. M5's smoke takes 52 s, so it runs only through rules 1 to 3.

On top of the test files:
- `ruff check .` always runs;
- `vitest run` and `tsc --noEmit` run when `web-ui/**` changed;
- Playwright runs by R11.

**Escalation (R10):** the tier prints `escalated: <file>` and runs full.

`--dry-run` prints the selection, the reason for each file (which rule and which changed file), and the time estimate from `durations.json`, then exits.

`sb-test --tier full`: all of pytest (`-m 'not live'`), quarantined tests excluded (§5.4); then ruff; then vitest and `tsc`; then one build and every Playwright config (R11).
- It writes `.sb-test/last-full.json`: the pass set, the wall times per stage and the worker count.
- `--record-durations` rewrites `tests/durations.json`.

Both tiers end with one summary line, for example `touched: 812 passed, 0 failed, 0 quarantined, 3m41s / 5m00s budget`. The exit code is pytest's, or 3 with `--strict-budget` when the time is over the budget.

### 5.4 Flake policy and the known list

**Policy:**
- A **flake** is a test that both passes and fails on one commit.
- The rule is **fix at the cause**, the 019 rule:
  - find the race and name it in the commit;
  - fix the code if the code races, or the test if the test lets a background actor run;
  - show **50 of 50 passes alone, and 50 of 50 with 10 CPU burners** (`sb-test repeat NODE --times 50 --load 10`).
- **Quarantine** is a last resort for a flake that cannot be fixed within its task:
  - an entry in `tests/quarantine.json`: `{id, owner, reason, added, expires}`, where `expires` is at most 14 days after `added`;
  - pytest deselects the id in both tiers; vitest uses `test.skipIf(quarantined(id))`;
  - `sb-test --quarantined` runs the quarantined tests and reports them without failing;
  - an entry without an owner or a reason, or one past `expires`, **fails** every tier;
  - the target at the end of 035 is **an empty file**.
- A new flake found later is fixed in a follow-up PR off main within its 14 days, or it fails the tiers.

| # | Flake | What the evidence says | Fix direction |
|---|---|---|---|
| F1 | `tests/test_stack_kind.py::test_a_crash_inside_the_findings_write_leaves_nothing` | Failed in this baseline. The traceback runs through `engine._advance → _perform_kind → kind.steps.read → boom`. `manager.turn_finished` ("idle, without the kick") still notifies `run_idle`, and the engine's listener (`workflow_fixtures`: "the engine listener kicks `advance`") queues an advance that reads the output while `record_findings_tx` is patched. Whichever reader comes first takes the crash | Give the workflow world a switch that holds the engine listener's kicks, set it before `turn_finished`, release it after the assertions, then `settle()`. If the trace shows two readers can both accept one output, the code needs single-flight in `steps.read`, under its own test |
| F2 | `tests/test_account_health.py` timeout tests (`test_run_cmd_timeout_stops_a_child_behind_a_sudo_like_relay`, `test_server_mode_probe_timeout_stops_the_worker_side_cli`, and the probe timeout family) | Pass alone. Failed with three suites on the machine. Wall-clock `timeout=` against a real child | The fake CLI signals "started" through a file or pipe the test waits on; the timeout is measured from that event, with a margin that does not depend on CPU. The code under test is unchanged |
| F3 | `tests/e2e/test_m4r_long_command.py` (both tests) | A load flake; once an artifact mismatch (repolish P01). The CPU probe is scripted, but the app-server is a real process | Find which artifact field depends on wall time or ordering. Make the readings come only from the scripted probe on the world clock, and wait on the app-server's own event, not on time |
| F4 | `tests/test_heartbeat.py::test_a_planted_nested_repo_filter_never_runs` | Fails in suites, passes alone (0.55 s). The test's own `git` already runs with `GIT_CONFIG_GLOBAL=/dev/null` (`test_worktrees._ENV`), so the real home is not the cause. The open question is who runs the planted `filter.pwn.clean` before `assert not marker.exists()`: a git call without `--ignore-submodules=all` in the worktree from another actor (worktree setup, the sweep, a background probe), or a leaked `h.hb.git` from an earlier test | Reproduce under load with the marker writing the caller's pid and argv (`ps -o args= -p $PPID`). Fix the caller found: the flag in that code path, or the leak. A test-only fix is not enough if a production path runs filters |
| F5 | `tests/test_routine.py::test_the_daemon_escalates_routine_questions[on]` | A real `TestClient` daemon and a real tick (`import time`) | Drive the tick by hand, or wait on the escalation event with a bounded poll on state, not on time |
| F6 | `tests/e2e/test_m4l_auth.py::test_m4l_auth_key` | Passes alone (1.7 s); "fails on main" means it fails in suite order (R13) | Bisect the files that run before it in the serial order with `sb-test bisect NODE`, then fix the leak at its writer |
| F7 | `web-ui/src/pages/ChatUi.test.tsx` "a group shows its sender and time once…" and "older long replies fold…" | `ago(n)` is `Date.now() - n min`, so just after midnight a day divider splits the group | Pin the clock for the file: `vi.useFakeTimers({ toFake: ["Date"] })` and `vi.setSystemTime(<12:00 local>)`. Add a check at 00:05 local |
| F8 | `web-ui/src/components/NewTaskSheet.test.tsx` "stays open when the request fails…" (R12) | Failed in the baseline (`'/'` against `'/tasks/t1'`) | Wait on the route the assertion is about (`findBy…` or `waitFor` on `location`), not on a timer |

### 5.5 How AGENTS.md and the SDD gates change

- **AGENTS.md, Testing:**
  - "Run the tests from `switchboard/`: `uv run sb-test --tier touched` for every task, and `uv run sb-test --tier full` at gates. `uv run pytest -q` is the serial control."
  - Add a flake rule: "No retries. A flake is fixed at its cause with 50 + 50 passes, or quarantined in `tests/quarantine.json` with an owner, a reason and an expiry."
- **AGENTS.md, Parallel execution:**
  - "Per-agent checks" becomes `sb-test --tier touched` (it includes ruff, and web when `web-ui` changed);
  - "Controller gate" becomes `sb-test --tier full`, once per wave and at the final gate, `--strict-budget`;
  - the report quotes the summary line.
- **SDD (subagent-driven development) reviews:**
  - a task's report must paste its touched-tier summary line;
  - a reviewer rejects a task whose touched tier escalated without saying so, or whose line shows a quarantine entry the task added without the four fields.
- **The plan template:** later plans write "run the touched tier" instead of listing files. A task may still name extra files: `sb-test --tier touched -- tests/x.py` adds them.
- **013 (parallel plan execution):** its "light checks" are the touched tier. 013 wires it into Switchboard itself; 035 does not.

## 6. Risks

| Risk | Mitigation |
|---|---|
| The touched tier misses a test that reaches the change only through a world (render text in an E2E artifact) | The smoke set, the full gate per wave, and `--dry-run` shows what was skipped. A miss is a red gate, never a silent pass |
| Load flakes: 10 workers are the load that broke the timing tests | The flake tasks run first, and each proves 50 of 50 with 10 burners. The full tier runs twice with identical pass sets before 035 closes |
| A collision that passes by luck | The guard (R5), the artifact-name check, and parity on one module per world family |
| Memory and process limits with 10 in-process daemons and many `git` children | Task 10 records the peak RSS (`/usr/bin/time -l`) and `ulimit -u`. If needed, `SB_TEST_WORKERS` is lowered, which the budget check shows |
| The 74 s test sets the floor of every tier that selects it | Longest-first ordering starts it at once. Splitting it is out of scope unless the measured full tier is over budget |
| The import map is wrong for dynamic imports (`importlib`, string plugin paths) | Rule 3 is conservative only for static imports. Dynamic sites are listed in `sbtest/select.py` as explicit edges, with a test |
| `sb-test` itself is wrong | Its selection is an E2E with a committed artifact (fixed change sets give fixed selections), and a change to it escalates (R10) |

## 7. Out of scope

- CI of any kind (O2).
- Wiring the tiers into Switchboard's own runs (013 does that).
- Faster worlds (031 mentions "a faster in-process world"; 035 does not change the worlds).
- Splitting slow tests, unless the measured full tier is over 20 min.
- `vitest` pool tuning (`vmThreads`). It is 30 s today.
- Playwright sharding below one config.
- Coverage, `--testmon`, and change-impact analysis beyond static imports.
- The rest of Phase 7 (Tasks 4 to 19).
