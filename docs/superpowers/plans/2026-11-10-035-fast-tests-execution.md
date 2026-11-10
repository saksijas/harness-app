# 035 Fast tests: execution record (2026-11-10)

Branch `fasttests/s1`, rebased onto `origin/main` at `d545d8bf` (#199).
Plans: the binding 10-task plan
[2026-10-19-switchboard-035-fast-tests.md](2026-10-19-switchboard-035-fast-tests.md),
and the re-scoped 8-task plan the first builder wrote on 2026-11-04
([2026-11-04-035-plan.md](2026-11-04-035-plan.md), committed with this record). The
six earlier commits follow the 11-04 numbering.

## What was built

- **One world per worker** (`tests/conftest.py`): `HOME`, `TMPDIR`, `XDG_*` under
  `/tmp/sbt-<worker>-*`, CI's git identity as the global config, the real uv cache,
  removed at the end. Worker-stable test ids (`test_compose_agents`).
  `tests/test_035_parallel.py` proves both.
- **`uv run sb-test`** (`switchboard.devtools.testsel`):
  - `sb-test full [--workers N] [--record-durations] [-- pytest args]`: pytest-xdist
    `-n auto --dist load --maxschedchunk 2`, longest files first
    (`switchboard.devtools.testorder` + `tests/durations.json`), `pytest-timeout`
    900 s per test as a hang net, junit in `.sb-test/`, then ruff;
  - `sb-test touched [--dry-run] [--changed F...] [--base REF] [--no-web]`: parallel
    from 8 files; the fan-out cap (`KEY_SUITES`, `FANOUT_CAP` 60, `capped:` line).
    A `core/runs.py` change now selects 27 files (306 before the cap);
  - pins: `pytest-xdist==3.8.0`, `pytest-timeout==2.4.0`.
- **Flakes fixed at the cause** (no retries, skips or larger timeouts):
  - F1 `test_stack_kind` findings-write crash: the `run_idle` kick is held for the
    crash window (`world.hold_kicks()`);
  - F2 `test_account_health` timeouts: counted from the fake CLI's pidfile, relay in
    place before the child, the concurrent test asserts order;
  - F4 `test_heartbeat` planted repo: the control's edit keeps the size and moves the
    mtime;
  - F5 `test_routine[on]`: waits on the daemon's `escalate_overdue` passes;
  - F9 to F11 (new, seen once each in the loaded parallel run):
    `test_heartbeat::test_a_blocking_probe_never_holds_the_tick`,
    `test_codex_runtime::test_interrupt_before_the_turn_id_is_known_is_sent_once_it_arrives`,
    `test_langgraph_contract::test_concurrent_invocations_of_one_thread_are_not_serialised_by_langgraph`:
    fixed sleeps replaced by waits on the event. Not reproduced alone (15/15 under 14
    CPU burners on `origin/main`), so the dependency was removed because it is
    visible in the code (the 10-19 plan's "not reproduced" rule).
  - F7 (ChatUi time of day) and F8 (NewTaskSheet route) were already fixed on main
    (#93 pins the clock at midday; the NewTaskSheet test waits on the location).
    Checked: full vitest passes at local 00:43 (`TZ=Etc/GMT+9`) and 23:44
    (`TZ=Etc/GMT+10`), 1458/1458 each.
- **Docs:** AGENTS.md (touched per task, `sb-test full` is the controller's gate) and
  `switchboard/README.md` (Tests: the tier commands, the world, the order, the cap).
  HOW-IT-WORKS.md does not describe the test suite, so it is unchanged.
- `tests/durations.json` refreshed (529 files) from the first full run.

## Commits

| Commit | Task (10-19 plan) | What |
|---|---|---|
| 02bab4b9 | 1 (part), 4 (part) | one world per xdist worker; stable ids |
| 771950d0 | 4, 9 (cap) | `sb-test full` and `touched` in parallel, fan-out cap, testorder |
| 8b7a1a82 | 5 (F1) | hold the run_idle kick |
| 4587d0c7 | 5 (F4) | planted-filter control |
| 3d5d5dba | 6 (F2) | account-health timeouts |
| 7f7fdf6b | 6 (F5) | routine test waits on escalation passes |
| 0376c861 | 10 | docs |
| f45afbb2 | 8 of 11-04 plan | F9 to F11 |
| 4181234d | 10 | durations refresh |

## Task map (10-19 plan)

| Task | Status | Note |
|---|---|---|
| 1 isolation guard | partial | Per-worker world done. The git-env scrub was already on main (`scrub_git_env`, t_20436f1534d6). Env/cwd leak guards, checkout-write check and the artifact one-writer check: skipped (11-04 re-scope: two parallel runs showed no leak, and the parallel run is the check). |
| 2 `sb-test` skeleton: repeat, bisect, quarantine, budget | skipped | 11-04 re-scope. No quarantine is needed (no flake is parked); `repeat` was done by hand with CPU burners. Open: `--strict-budget`. |
| 3 vitest F7, F8 | done on main | #93 and the NewTaskSheet route wait; verified across midnight. |
| 4 full tier for pytest | done | xdist, order, timeout net. `parity` subcommand skipped (re-scope); the per-id comparison was done by rerunning every failure on `origin/main`. |
| 5 F1, F4 | done | |
| 6 F2, F3, F5 | done (F3 n/a) | `test_m4r_long_command` was deleted with Deliver (#120). |
| 7 F6 | n/a | `test_m4l_auth_key` was deleted with Deliver (#120). |
| 8 web in the tiers | skipped | The touched tier already makes the web plan (tsc, vitest, one build, the matching Playwright config). A full web stage in `sb-test full` is open. |
| 9 touched tier | done before 035 + cap | Shipped 2026-10-23 in `testsel`; 035 added parallel runs and the fan-out cap. |
| 10 durations, docs, gate | done, gate red on main | See below. The followups README is not edited (other agents are editing it; the operator updates 035's status). |

## Deviations

- The 11-04 re-scope (above) is kept: code already had the touched tier, the git scrub
  and the F7/F8 fixes, and the deleted Deliver tests removed F3 and F6.
- Command shape: `sb-test full` / `sb-test touched` subcommands, not `--tier`.
- The "before" number is the spec's measured serial baseline (55 min idle, 1 h 50 min
  under load). A serial control run was not repeated (token and machine budget).
- Gate run 2 lowered the hang net to 120 s (`-- --timeout 120`) so the known
  main-red eval hangs would not set the wall time.

## Final timings (operator's Mac, 14 cores, `-n auto` = 14 workers)

| Run | Load average | pytest wall | Result |
|---|---|---|---|
| Before: serial (spec §4) | idle / 3 suites | 55 min / 1 h 50 min | |
| Gate 1: `sb-test full --record-durations` | about 25 (other agents) | 66 min 57 s | 65 failed, 9,173 passed, 24 skipped; ruff 2 errors |
| Gate 2 (retry): `sb-test full -- --timeout 120`, after the flake commit and a rebase onto #199 | 27 to 48 | 21 min 51 s active (the Mac slept about 33 min mid-run on battery; `pmset` log 13:10 to 13:14; wall clock 55 min) | 80 failed, 9,172 passed, 24 skipped; ruff 2 errors |

Gate 1's wall time is set by ten eval tests that hang until the 900 s net on main.
Peak RSS (one process) 1.5 GB (gate 1), 1.0 GB (gate 2). An idle-machine run was
not possible today; expect it well under gate 2's 22 min.

### Failures: none caused by this branch

- **Red on `origin/main` (64 tests, same failure there):** 51 rerun on a clean
  `origin/main` worktree with the same result; the eval hang reproduced on main for
  `test_compose_eval::test_an_eval_run_without_workflow_runs_b` (the orchestrator
  wake for `task_event` fails, the poll never ends), and the other nine eval tests
  share that signature; `test_compose_questions` (2) red since #199. By file:
  `test_057_wake_cost` 11, `test_p3_score` 10, `test_p3_eval_run` 6,
  `test_compose_eval` 5, `test_compose_invariants` 5, `test_compose_doctor` 2,
  `test_compose_questions` 2, `test_anyrepo` 2, `test_skip_permissions` 2, and one
  each in `test_013_parallel_plan`, `test_config_changes`, `test_config_error_once`,
  `test_m3b_flow`, `test_m3c_flow`, `test_m4s_rule_of_two`, `test_p1_report_model`,
  `test_p1_report_surfaces`, `test_p2e_home`, `test_p3_eval_instance`,
  `test_review_learning_world`, `test_doctor`, `test_graph_saves`, `test_m4r_config`,
  `test_migration_9`, `test_orchestrator_crew_tools`, `test_orchestrator_gate_tool`,
  `test_serve`, `test_validation`. `compose_eval::test_set_yaml_is_frozen...` needs
  `switchboard/evals/set.yaml`, which no checkout has.
- **ruff on main:** E501 in `src/switchboard/compose/finish.py:180` and
  `src/switchboard/runtimes/policy.py:1193` (not touched here: other agents own them).
- **Load only, passed on rerun:** gate 1: the three F9 to F11 tests (fixed);
  gate 2: 16 tests that hit the lowered 120 s net at load average 48 (all 16 passed
  on rerun with `-n 4`).

## Open items

1. Main is red (64 tests, ruff 2): needs owners; the eval hang alone costs 10 x 900 s
   of worker time per full run.
2. An idle-machine `sb-test full` timing (two runs, same pass set) once main is green.
3. Skipped plan parts: env/cwd leak guards, `repeat`/`bisect`, `--strict-budget`, a
   web stage in `sb-test full`, `parity`.
4. Under heavy load (load average 40+) some long E2E tests exceed 120 s; the default
   900 s net is right, do not lower it.
5. Roadmap: mark 035 shipped in `docs/superpowers/followups/README.md` after merge.
