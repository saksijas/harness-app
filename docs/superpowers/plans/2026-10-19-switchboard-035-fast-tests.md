# Switchboard 035: a fast test suite (parallel runs, two tiers, no known flakes) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every task runs a **touched** tier in 5 minutes or less, and every gate runs the **full** suite (pytest, ruff, vitest, tsc, the Playwright suites) in 20 minutes or less, on the local machine, with no known flakes. Today the serial pytest suite takes 55 min idle and up to 1 h 50 min under load. The budgets are asserted by the runner (`--strict-budget`), not hoped for.

**Architecture:**
- **One command, `uv run sb-test`** (`switchboard.devtools.sbtest`). It uses only the standard library and calls pytest, ruff and pnpm as subprocesses. The daemon never imports it.
- **Parallel pytest:** `pytest-xdist` with `--dist worksteal`, one worker per performance core (10 here), longest files first from a committed `tests/durations.json`, and `pytest-timeout` as a hang net.
- **An isolation guard** (`tests/isolation.py`, loaded by `tests/conftest.py`):
  - a per-worker `HOME`, `TMPDIR` and `XDG_*`;
  - env and cwd leak checks per test;
  - a checkout-write check per session;
  - a static check that each artifact name has one writer.
- **The touched tier:** a static import map from the AST of `tests/`, plus four rules (changed tests, importers of changed helpers, direct importers of changed source modules, the world smoke set) and an escalation list. It is deterministic for a given tree and base.
- **Web:** one dashboard build, then the 13 Playwright configs run at most 4 at a time; vitest and `tsc` run when `web-ui` changed.
- **Flakes:** each is fixed at its cause and proven 50 of 50 alone and 50 of 50 with 10 CPU burners (`sb-test repeat`), or quarantined in `tests/quarantine.json` with an owner, a reason and an expiry. The target is an empty file.

**Tech Stack:** Python 3.13 and uv, pytest 9.1.1 with `pytest-xdist` and `pytest-timeout` (exact pins at build time; xdist 3.8.0 was measured), pytest-asyncio, ruff; React with Vite, Vitest 5 and Playwright 1.63 (pnpm); git.

**Spec:** [`docs/superpowers/specs/2026-10-19-035-fast-tests-design.md`](../specs/2026-10-19-035-fast-tests-design.md) (binding). Its §4 holds the measured baseline, which every timed check below compares with.

## Global Constraints

- **Targets, exact:**
  - touched tier ≤ **300 s** wall (`--strict-budget` exits 3 above it);
  - full tier ≤ **1,200 s** wall, of which pytest ≤ 900 s and web ≤ 420 s;
  - an escalated touched run is held to the full budget.
- **Local only.** No CI files and no hosted runners.
- **Machine:** the operator's Mac (14 cores, 10 performance cores). Workers = performance cores, capped at 10. `SB_TEST_WORKERS` overrides; `-n 0` is serial.
- **No retries, ever:** no `pytest-rerunfailures`, Playwright `retries: 0` stays, no vitest `retry`, no longer sleeps and no larger timeouts to make a test pass.
- **Flake proof:**
  - `sb-test repeat NODE --times 50` gives 50/50;
  - `sb-test repeat NODE --times 50 --load 10` gives 50/50;
  - the output is pasted in the task report.
- **The serial control keeps working:** `uv run pytest -q` (no `-n`) behaves as today, apart from the guard.
- **Artifacts stay byte-identical:** `git diff --exit-code switchboard/tests/e2e/artifacts` after every task. No task changes a scenario's artifact.
- **Testing (AGENTS.md):** E2E first. `sb-test` is checked by running it for real against a frozen fixture tree and against the checkout, with a committed `tests/e2e/artifacts/sbtest_*.e2e.json`. No unit tests are written after the code. Each task quotes its RED run.
- **Fences:** `# 035 Task <n>` … `# end 035 Task <n>` around edits to shared files: `pyproject.toml`, `tests/conftest.py`, `tests/e2e/conftest.py`, `AGENTS.md`, `web-ui/package.json`.
- **Commits:** one per task, `test(switchboard): … (035 Task n)` or `fix(switchboard): …`. The controller commits and merges.
- **Do not run the full suite per task.** Each task runs its own checks; the controller runs the full tier once per wave (AGENTS.md).

## Review Focus

These five failure modes would leave the operator with a fast suite that lies. Each has a test in the task that owns it.

1. **Parallel goes green by hiding a collision:** two workers write one artifact, share a real `HOME`, leak an env var or a cwd, or write into the checkout, and the run passes by order luck.
   - *Test:* Task 1 `tests/test_isolation_rules.py` (every guard fires on a planted leak); Task 4 `tests/e2e/test_035_parity.py::test_parallel_matches_serial` (same outcomes per node id, artifacts unchanged).
2. **The touched tier silently skips what the change affects:** a helper change that does not reach its importers, a package `__init__`, a prompt `.md`, a dynamic import, or a missed escalation.
   - *Test:* Task 9 `tests/e2e/test_035_select.py::test_selection_on_the_frozen_tree` (12 named change sets, committed artifact `sbtest_select.e2e.json`).
3. **A flake "fixed" by weakening it:** a sleep, a retry, a looser assertion or a larger timeout.
   - *Test:* Task 2 `tests/test_035_policy.py::test_no_retry_anywhere` (pyproject, every Playwright config, the vite config); each flake task's `repeat --load 10` 50/50; the reviewer diffs every timeout constant.
4. **Quarantine becomes a dumping ground:** an entry without an owner, reason or expiry, or an expired entry, still passes the tier.
   - *Test:* Task 2 `tests/test_035_policy.py::test_quarantine_entries_are_complete_and_unexpired`; Task 10 asserts the file is `[]`.
5. **The budgets are claimed, not checked:** an over-budget run exits 0, or the reported wall time leaves out a stage.
   - *Test:* Task 2 `tests/e2e/test_035_runner.py::test_budget_overrun_exits_3` (an injected clock); Task 10's two timed full runs.

## File Structure

| File | Responsibility | Task |
|---|---|---|
| `switchboard/tests/isolation.py` | pytest plugin: per-worker `HOME`/`TMPDIR`/`XDG_*`, env and cwd guards, the checkout-write check | 1 |
| `switchboard/tests/test_isolation_rules.py` | pytester scenarios: each guard fires on a planted leak | 1 |
| `switchboard/tests/test_artifact_names.py` | static check: one writer per artifact name | 1 |
| `switchboard/tests/conftest.py` | `pytest_plugins = ["tests.isolation", "switchboard.devtools.sbtest.plugin"]` (fenced) | 1, 2 |
| `switchboard/tests/test_account_health.py` | `os.environ[...] =` becomes `monkeypatch.setenv` (guard finding) | 1 |
| `switchboard/src/switchboard/devtools/__init__.py` | empty package | 2 |
| `switchboard/src/switchboard/devtools/sbtest/__init__.py` | `main(argv) -> int` | 2 |
| `.../sbtest/cli.py` | argument parsing: `--tier`, `--base`, `--changed`, `--dry-run`, `--strict-budget`, `--record-durations`, `--python-only`, `--web-only`, subcommands `repeat`, `bisect`, `parity` | 2 |
| `.../sbtest/clock.py` | `Clock` protocol, `monotonic` default (injectable for tests) | 2 |
| `.../sbtest/quarantine.py` | load and validate `tests/quarantine.json` | 2 |
| `.../sbtest/plugin.py` | pytest plugin: deselects quarantined ids, fails the session on an invalid or expired entry | 2 |
| `.../sbtest/flaky.py` | `repeat` (with CPU burners) and `bisect` | 2 |
| `.../sbtest/report.py` | the summary line, `.sb-test/last-full.json`, budget verdict | 2 |
| `switchboard/tests/quarantine.json` | `[]` | 2 |
| `switchboard/tests/test_035_policy.py` | no retries anywhere; quarantine entries complete and unexpired | 2 |
| `switchboard/tests/e2e/test_035_runner.py` | runner E2E: summary line, budget exit 3, `repeat` reaps burners | 2 |
| `switchboard/web-ui/src/test/quarantine.ts` | `quarantined(id)` reading `../../tests/quarantine.json` | 2 |
| `switchboard/web-ui/src/pages/ChatUi.test.tsx`, `src/components/NewTaskSheet.test.tsx` | F7 and F8 | 3 |
| `.../sbtest/pytest_run.py` | build the pytest argv: workers, `worksteal`, order, timeout | 4 |
| `.../sbtest/order.py` | longest-first from `tests/durations.json` (`pytest_collection_modifyitems` in `plugin.py`) | 4 |
| `.../sbtest/parity.py` | serial against parallel junit comparison plus the artifact diff | 4 |
| `switchboard/pyproject.toml` | dev deps `pytest-xdist`, `pytest-timeout`; `timeout = 300`; markers `parity`; script `sb-test` (fenced) | 4 |
| `switchboard/tests/durations.json` | per-file seconds | 4 (seed), 10 (refresh) |
| `switchboard/tests/e2e/test_035_parity.py` | `test_parallel_matches_serial` (marker `parity`, excluded from tiers) | 4 |
| `switchboard/tests/test_stack_kind.py`, `tests/workflow_fixtures.py` (hold-kicks switch), maybe `src/switchboard/workflow/stack/steps.py` | F1 | 5 |
| `switchboard/tests/test_heartbeat.py` and the caller found | F4 | 5 |
| `switchboard/tests/test_account_health.py`, `tests/e2e/test_m4r_long_command.py`, `tests/e2e/m4r_harness.py`, `tests/test_routine.py` | F2, F3, F5 | 6 |
| the leaking test or fixture found by the bisect, `tests/e2e/test_m4l_auth.py` | F6 | 7 |
| `.../sbtest/web.py` | one build, parallel Playwright configs (max 4), vitest, `tsc` | 8 |
| `switchboard/web-ui/playwright.config.ts` | `outputDir: "test-results/m2b"` | 8 |
| `.../sbtest/select.py` | changed set, import map, the four rules, escalation, dynamic-import edges | 9 |
| `switchboard/tests/fixtures/sbtest_tree/` | a frozen mini tree (`src/switchboard/…`, `tests/…`, `web-ui/…`) | 9 |
| `switchboard/tests/e2e/test_035_select.py`, `tests/e2e/artifacts/sbtest_select.e2e.json` | selection E2E | 9 |
| `AGENTS.md`, `switchboard/README.md` (testing section), `docs/superpowers/followups/README.md` (035 removed at the end), `docs/superpowers/research/reports/2026-10-xx-035-suite-timings.md` | docs and the final numbers | 10 |

## Waves

| Wave | Tasks | Needs |
|---|---|---|
| A | 1 (guard), 2 (`sb-test` skeleton, `repeat`, `bisect`, quarantine), 3 (vitest flakes) | none. 1 and 2 both edit `tests/conftest.py`, in fenced lines |
| B | 4 (full tier, pytest), 5 (F1, F4), 6 (F2, F3, F5), 7 (F6) | 4 needs 1 and 2; 5 to 7 need 2 (`repeat`); 7 needs 1 (the guard often names the leak) |
| C | 8 (web in tiers), 9 (touched tier) | 4 (`pytest_run`, `report`). 8 and 9 touch different `sbtest` modules and fence `cli.py` |
| D | 10 (durations, docs, the final timed gate) | everything |

Sizes: T1 M, T2 M, T3 S, T4 M, T5 M, T6 M, T7 S–M, T8 M, T9 M, T10 S. The controller runs the full tier (or, before Task 4 lands, `uv run --with pytest-xdist==<pin> pytest -n 10`) once at the end of each wave.

---

### Task 1: The isolation guard, then fix what it finds

**Files:** Create `tests/isolation.py`, `tests/test_isolation_rules.py`, `tests/test_artifact_names.py`. Modify `tests/conftest.py` (fenced `pytest_plugins`), `tests/test_account_health.py` (lines 135 and 216), and whatever the guard reports.

**Interfaces:**
- `tests/isolation.py`, a pytest plugin:
  - `pytest_sessionstart`: `HOME`, `TMPDIR`, `XDG_CONFIG_HOME`, `XDG_CACHE_HOME` and `XDG_DATA_HOME` point at `<basetemp>/home-<worker_id>/…` for the session, created empty. `worker_id` is `"master"` when serial. The originals are restored at `pytest_sessionfinish`;
  - autouse `_isolation_guard` (function scope): snapshots `dict(os.environ)` and `os.getcwd()` before the test and compares after. A difference raises `IsolationError("env leak: KEY")` or `IsolationError("cwd leak: …")` **in that test's teardown**. Changes made through `monkeypatch` are undone before the check, because the guard runs after `monkeypatch` finalizes (it requests `monkeypatch` first);
  - `pytest_sessionfinish` (on the controller only, `not hasattr(config, "workerinput")`): `git status --porcelain -- switchboard` lists nothing new, except `tests/e2e/artifacts/**` when `SWITCHBOARD_UPDATE_ARTIFACTS=1`. Otherwise the exit status becomes 1 and it prints `checkout write: <paths>`.
- `tests/test_artifact_names.py::test_one_writer_per_artifact_name`: AST-scans `tests/**/*.py` for string literals passed to `write_artifact(…)`, `write_world_artifact(…, name, …)` and the module constants `ARTIFACT = "…"` / `ARTIFACT_NAME = "…"`, maps each name to its defining test functions or modules, and fails on a name with two different writers. Parametrized names (f-strings) are listed in an explicit allowlist with the reason.

**Ways it can fail (write before code):**
1. A leak through `monkeypatch` is reported (false positive): the guard runs before monkeypatch's undo.
2. A leak in a fixture's teardown is blamed on the next test.
3. A per-worker `HOME` breaks a test that relies on the real home being readable (`Path.home()` in `validation.py`, `home_confine.py`, `doctor.py`): it must create what it needs under its own `tmp_path`.
4. Under xdist, the checkout-write check runs once per worker and races. It must run on the controller only.
5. `uv run` and `git` need `HOME` for their caches. Point `UV_CACHE_DIR` at the real cache explicitly so tests that spawn `uv` do not re-download everything.
6. **Inherited git env (operator report, 2026-10-19).** A builder session runs with Core's git pin exported: `GIT_DIR`, `GIT_COMMON_DIR`, `GIT_WORK_TREE` and `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_*`/`GIT_CONFIG_VALUE_*`. The pin is a security control (Pair Task 7). Under it, about 36 tests that run their own `git init` act on the agent's worktree instead of their `tmp_path` repo and fail. Core's validation receipts set none of these, so those tests pass there. The guard's session start must unset every `GIT_*` variable except `GIT_TERMINAL_PROMPT=0` for the test processes, restore them at session end, and add them to the env-leak check.

- [ ] **Step 1: Failing check.** Write `tests/test_isolation_rules.py` with `pytester`:
  - a test doing `os.environ["X"] = "1"` fails with `env leak: X`;
  - the same through `monkeypatch.setenv` passes;
  - `os.chdir(tmp)` without restore fails with `cwd leak`;
  - `Path.home()` inside a test is under basetemp;
  - writing `switchboard/x.tmp` fails the session with `checkout write`.
  - with `GIT_DIR`/`GIT_WORK_TREE`/`GIT_CONFIG_COUNT` set in the outer env, a test that runs `git init` in its `tmp_path` and `git rev-parse --show-toplevel` gets its own `tmp_path` (not the outer repo), and the variables are back after the session.
  Write `test_artifact_names.py`.
- [ ] **Step 2: RED.** `uv run pytest -q tests/test_isolation_rules.py tests/test_artifact_names.py`. Expected: the pytester cases fail (no plugin); the name check passes or names real duplicates (keep its output).
- [ ] **Step 3: Implement** the plugin and the fenced `pytest_plugins` line. Change `test_account_health.py:135,216` to `monkeypatch.setenv`.
- [ ] **Step 4: GREEN** on the two files, then run the whole suite **once, in parallel, under the guard**, in the background:
  `uv run --with pytest-xdist==<pin> pytest -q -n 10 --dist worksteal -p no:cacheprovider 2>&1 | tee /tmp/035-guard.txt`.
  - Sort every `IsolationError` and `checkout write` into: env leak, cwd leak, real-`HOME` use, checkout write, artifact collision.
  - Fix each at its cause: `monkeypatch`, the test's `tmp_path`, or the world's directory.
  - Re-run only the failing files.
- [ ] **Step 5: Measurable check.**
  - The parallel run under the guard shows **0** `IsolationError` and **0** `checkout write` lines (`grep -c IsolationError /tmp/035-guard.txt` = 0, pasted).
  - Wall time recorded (expected about 13 min; it is not yet budgeted).
  - `git diff --exit-code tests/e2e/artifacts` passes.
- [ ] **Step 6: Commit** `test(switchboard): isolation guard for parallel runs, and the leaks it found (035 Task 1)`.

### Task 2: `sb-test` skeleton: `repeat`, `bisect`, the quarantine and the budget

**Files:** Create `src/switchboard/devtools/__init__.py`, `src/switchboard/devtools/sbtest/{__init__,cli,clock,quarantine,plugin,flaky,report}.py`, `tests/quarantine.json` (`[]`), `tests/test_035_policy.py`, `tests/e2e/test_035_runner.py`, `web-ui/src/test/quarantine.ts`. Modify `pyproject.toml` (fenced: `[project.scripts] sb-test = "switchboard.devtools.sbtest:main"`), `tests/conftest.py` (fenced: the plugin in `pytest_plugins`).

**Interfaces:**
- `main(argv: list[str] | None = None, *, clock: Clock = MONOTONIC, run: Runner = subprocess_run) -> int`.
- `sb-test repeat NODE [--times N=50] [--load K=0]`:
  - runs `uv run pytest -q -p no:cacheprovider NODE` N times in fresh processes, with K burner processes (`python -c "while True: pass"`, process group `sbtest-burn`) for the whole loop;
  - prints `repeat NODE: P/N passed (load K)` and the first failure's tail;
  - exit 1 on any failure;
  - burners are killed in `finally`, including on Ctrl-C.
- `sb-test repeat --vitest FILE -t NAME [--times N] [--load K]`: the same through `pnpm exec vitest run FILE -t NAME`.
- `sb-test bisect NODE [--order FILE]`:
  - takes the serial collection order of test **files** before NODE's file (from `--collect-only -q`, or FILE);
  - binary-searches the smallest prefix that makes `pytest -p no:cacheprovider <prefix…> NODE` fail;
  - prints `leak source: <file>`, and narrows to a test id inside the file with `-k` halves;
  - deterministic (no random order).
- `quarantine.load(path) -> list[Entry(id, owner, reason, added: date, expires: date)]`. `validate(entries, today) -> list[str]` returns the problems:
  - a missing or empty field;
  - `expires > added + 14 days`;
  - `today > expires`;
  - a duplicate id.
- `plugin.py`: `pytest_configure` loads the file. Any problem calls `pytest.exit("quarantine: …", returncode=4)`. `pytest_collection_modifyitems` deselects the ids (reported as `quarantined: N`). `SB_TEST_QUARANTINED=only` selects only them instead.
- `report.Summary(tier, passed, failed, skipped, quarantined, seconds, budget, escalated: str | None)`. `line()` gives `touched: 812 passed, 0 failed, 0 quarantined, 3m41s / 5m00s budget`, plus ` OVER BUDGET` when over. `--strict-budget` makes `main` return 3 when over budget and the tests passed (a test failure keeps its own code).
- `web-ui/src/test/quarantine.ts`: `export function quarantined(id: string): boolean`, reading `../../../tests/quarantine.json` through Vite's JSON import. Ids look like `web-ui/<file>::<test name>`.

**Ways it can fail:**
1. Burners outlive a crash and slow every later test.
2. `repeat` reuses one process, so a module-level cache hides the flake.
3. A quarantined id that matches nothing is silently fine. It must be a problem: `unknown id`.
4. The budget is measured from pytest's own number, so collection and web are left out. It must use the wall clock around all stages.
5. The `bisect` prefix includes NODE's own file and blames it.

- [ ] **Step 1: Failing check.**
  - `tests/e2e/test_035_runner.py`:
    - `test_budget_overrun_exits_3`: a fake clock advancing 301 s around a trivial passing tier (`--changed` with nothing, through `--tier touched --strict-budget`) gives 3, and the line ends `OVER BUDGET`;
    - `test_repeat_reaps_burners`: `repeat` of a 0.1 s test `--times 3 --load 2`; afterwards `pgrep -f sbtest-burn` is empty;
    - `test_bisect_names_the_leaker`: a pytester tree where `test_a.py` leaks a module global that `test_c.py` reads gives `leak source: tests/test_a.py`.
  - `tests/test_035_policy.py`:
    - `test_no_retry_anywhere`: no `rerunfailures` in `pyproject.toml` or `uv.lock`; every `playwright*.config.ts` has `retries: 0`; `vite.config.ts` has no `retry`;
    - `test_quarantine_entries_are_complete_and_unexpired`: `validate(load(...), date.today()) == []`, plus the five bad-entry cases.
  - The runner writes `tests/e2e/artifacts/sbtest_runner.e2e.json` with the summary lines (durations normalised to `<s>`).
- [ ] **Step 2: RED.** `uv run pytest -q tests/e2e/test_035_runner.py tests/test_035_policy.py`. Expected: import errors (no `switchboard.devtools`).
- [ ] **Step 3: Implement.** For now `--tier` only runs the explicit files given after `--`, serially; Tasks 4, 8 and 9 fill it in.
- [ ] **Step 4: GREEN.**
- [ ] **Step 5: Measurable check.**
  - `uv run sb-test repeat tests/test_035_policy.py::test_no_retry_anywhere --times 20 --load 10` prints `20/20` in ≤ 90 s (pasted with `time`);
  - `pgrep -f sbtest-burn` prints nothing afterwards;
  - `uv run sb-test --help` exits 0.
- [ ] **Step 6: Commit** `test(switchboard): sb-test skeleton, repeat, bisect, quarantine and budget (035 Task 2)`.

### Task 3: The vitest flakes F7 and F8

**Files:** Modify `web-ui/src/pages/ChatUi.test.tsx`, `web-ui/src/components/NewTaskSheet.test.tsx`.

**Interfaces:** none new. In `ChatUi.test.tsx` a `beforeEach` pins `Date`: `vi.useFakeTimers({ toFake: ["Date"] }); vi.setSystemTime(new Date(2026, 9, 19, 12, 0))`. The global `afterEach` already calls `vi.useRealTimers()`. `ago(n)` is unchanged and now relative to the pinned time.

**Ways it can fail:**
1. Faking every timer breaks `findBy*` polling. Fake only `Date`.
2. The fix passes at 12:00 but the bug is in the component's day split. Prove it with the two tests at 00:05 and 23:58 too.
3. NewTaskSheet's fix waits on a timer instead of the route.

- [ ] **Step 1: Failing check.** Add `test.each([[0, 5], [12, 0], [23, 58]])` variants of the two ChatUi tests that set the system time to that local hour and minute. Reproduce F8 with `sb-test repeat --vitest src/components/NewTaskSheet.test.tsx -t "stays open when the request fails" --times 50 --load 10`.
- [ ] **Step 2: RED.** The `00:05` variants fail (a day divider splits the group). F8 fails at least once in 50; record the count.
- [ ] **Step 3: Implement.**
  - ChatUi: pin the clock in the file's `beforeEach`.
  - NewTaskSheet: assert after `await waitFor(() => expect(location.pathname).toBe("/tasks/t1"))`, or after `findByRole` of the task page's heading. Find which one the test's router exposes; a sleep is not acceptable.
  - If the component itself navigates before the request resolves, that is a product bug: fix the component and say so in the commit.
- [ ] **Step 4: GREEN.** `pnpm exec vitest run src/pages/ChatUi.test.tsx src/components/NewTaskSheet.test.tsx`.
- [ ] **Step 5: Measurable check.**
  - `sb-test repeat --vitest` gives 50/50 for each of the three tests, alone and with `--load 10`;
  - the full `pnpm test` stays ≤ 40 s (baseline 30.1 s) with 0 failed;
  - `TZ=Pacific/Kiritimati pnpm test` (a zone where 12:00 UTC is just after midnight) also gives 0 failed.
- [ ] **Step 6: Commit** `fix(web-ui): pin the clock in ChatUi tests and wait on the route in NewTaskSheet (035 Task 3)`.

### Task 4: The full tier for pytest: xdist, worker count, order, timeout, parity

**Files:** Create `.../sbtest/pytest_run.py`, `.../sbtest/order.py`, `.../sbtest/parity.py`, `tests/durations.json` (seed), `tests/e2e/test_035_parity.py`. Modify `pyproject.toml` (fenced: dev deps `pytest-xdist==<pin>`, `pytest-timeout==<pin>`; `[tool.pytest.ini_options] timeout = 300`; marker `parity: runs pytest twice (excluded from tiers)`), `.../sbtest/plugin.py` (ordering hook), `.../sbtest/cli.py`.

**Interfaces:**
- `workers() -> int`:
  - `SB_TEST_WORKERS` if set;
  - on macOS, `sysctl -n hw.perflevel0.physicalcpu`;
  - else `os.cpu_count()`;
  - the result is `min(10, max(1, n))`.
- `pytest_argv(tier, files, workers) -> list[str]`: `["pytest", "-q", "-p", "no:cacheprovider", "-n", str(w), "--dist", "worksteal", "-m", "not live and not parity", "--junitxml", ".sb-test/junit.xml", *files]`. With `w == 0`, `-n`/`--dist` are dropped.
- `order.sort_items(items, durations: dict[str, float])`: files by descending seconds (an unknown file counts as the median); tests keep their file order. Installed by `plugin.py`'s `pytest_collection_modifyitems` (trylast) when `SB_TEST_ORDER=durations`, which `sb-test` sets.
- `parity.run(files) -> ParityResult(serial: dict[nodeid, outcome], parallel: dict[...], artifacts_clean: bool, serial_s, parallel_s)`. `sb-test parity --files …` exits 1 on any difference.
- `sb-test --tier full --python-only`: pytest (all), then `ruff check .`. It writes `.sb-test/last-full.json` (`{passed_ids_sha256, counts, stages: {pytest_s, ruff_s}, workers}`).
- `--record-durations`: per-file sums from the junit `time` attributes are written to `tests/durations.json` (sorted keys, 1 decimal).

**Ways it can fail:**
1. `worksteal` with the E2E conftest's `rep_call` hook: the report attributes must still be set per item on the worker (they are; check).
2. `pytest-timeout`'s signal method kills a `TestClient` portal thread wrongly. Use `timeout_method = "thread"` only if `signal` fails, and record which.
3. The `parity` test itself runs inside a tier and recurses.
4. The ordering hook runs on workers and on the controller with different results. xdist schedules from the controller's collection; check the order is identical on all.
5. 10 workers spawning `git` hit `ulimit -n` or `-u`. Record the values; lower the workers if they are hit.

- [ ] **Step 1: Failing check.** `tests/e2e/test_035_parity.py::test_parallel_matches_serial` (marker `parity`) calls `sb-test parity --files` with one module per world family: `tests/e2e/test_m4_delivery.py tests/e2e/test_m4r_recovery.py tests/e2e/test_m4l_intake.py tests/e2e/test_m4b_rerun.py tests/e2e/test_m5_harness_smoke.py tests/e2e/test_p2_judge.py tests/e2e/test_p1_port_lease.py tests/e2e/test_p5a_store.py tests/test_heartbeat.py tests/test_doctor.py`, and asserts exit 0. It writes `sbtest_parity.e2e.json`: the outcome counts per file, with no times.
- [ ] **Step 2: RED.** `uv run pytest -q -m parity tests/e2e/test_035_parity.py` fails: `-n` is an unknown option (no xdist yet).
- [ ] **Step 3: Implement.** Add the deps (`uv lock`), the modules, and the seed `durations.json` from Task 1's guard run (junit) or §4's numbers.
- [ ] **Step 4: GREEN:** the parity test passes, and `git diff --exit-code tests/e2e/artifacts` passes.
- [ ] **Step 5: Measurable check.**
  - `/usr/bin/time -l uv run sb-test --tier full --python-only --strict-budget 900` exits **0**: pytest plus ruff in ≤ 900 s, 0 failed outside the flakes still open in Wave B (any of those is listed by id in the report, not ignored);
  - the summary line, the peak RSS, `ulimit -n -u` and the worker count are pasted;
  - the sample from spec §4 (`test_p3_eval_run.py … test_hook_guard.py`, 13 files) runs in ≤ 90 s with `sb-test -- <files>` (baseline 80.6 s).
- [ ] **Step 6: Commit** `test(switchboard): parallel full tier with xdist, ordering, timeout and parity (035 Task 4)`.

### Task 5: Flakes from background actors: F1 (`test_stack_kind` crash) and F4 (`test_heartbeat` planted repo)

**Files:** Modify `tests/workflow_fixtures.py` (fenced: a hold-kicks switch on the world), `tests/test_stack_kind.py`, `tests/test_heartbeat.py`; possibly `src/switchboard/workflow/stack/steps.py` and whichever production path runs git without `--ignore-submodules=all` (F4).

**Interfaces:**
- `world.hold_kicks()`, a context manager: while it is held, the engine listener's `run_idle` → `advance` kicks are recorded, not scheduled. On exit they are scheduled and the caller `await world.settle()`s.
- No production interface changes unless the trace shows a production race. In that case: single-flight in `steps.read` for one `(step_id, output digest)`, under its own E2E.

**Ways it can fail:**
1. Holding kicks also holds the kick the test needs at the end, so the test hangs. Exit must replay them.
2. The hold hides a real production race. Step 2's trace decides which one it is, and the commit names it.
3. F4: the marker is touched by the **test's own** control `git status`, which runs after the assertion, so the flake is elsewhere. Log the caller.

- [ ] **Step 1: Failing check.**
  - `uv run sb-test repeat tests/test_stack_kind.py::test_a_crash_inside_the_findings_write_leaves_nothing --times 50 --load 10`;
  - the same for `tests/test_heartbeat.py::test_a_planted_nested_repo_filter_never_runs`, with the planted filter changed **temporarily** to `sh -c 'ps -o args= -p $PPID >> {marker}.who; touch {marker}; cat'`, so a failure names its caller.
- [ ] **Step 2: RED.**
  - F1 fails at least once (it failed 1 of 1 in the baseline); keep the rate and the traceback (`engine._advance → … → boom`);
  - F4 fails at least once under load; keep `.who`;
  - name both races in the report.
- [ ] **Step 3: Implement.**
  - F1: `hold_kicks()` around `turn_finished … steps.read`, or single-flight if the trace shows two accepting readers.
  - F4: fix the caller found (the flag in that production path, plus a test that a planted filter never runs through it), or the leaked `h.hb.git`.
  - Remove the `.who` instrumentation.
- [ ] **Step 4: GREEN:** both files pass.
- [ ] **Step 5: Measurable check.**
  - `repeat --times 50` gives 50/50 and `repeat --times 50 --load 10` gives 50/50 for both ids (pasted);
  - each test's `--durations` time is ≤ its §4 baseline + 20% (F1 1.9 s with setup, F4 0.55 s), so no sleeps were added.
- [ ] **Step 6: Commit** `fix(switchboard): <named race> in test_stack_kind and <named caller> in heartbeat (035 Task 5)`.

### Task 6: Wall-clock flakes: F2 (`test_account_health` timeouts), F3 (`test_m4r_long_command`), F5 (`test_routine[on]`)

**Files:** Modify `tests/test_account_health.py`, `tests/e2e/test_m4r_long_command.py`, `tests/e2e/m4r_harness.py` (fenced, if a wait helper is needed), `tests/test_routine.py`. No production code, unless Step 2 shows production code depends on wall time where the spec says it should not.

**Interfaces:**
- F2: the fake CLI scripts write `started` to a fifo or file under `tmp_path`. The test awaits it, then asserts the bounded stop **relative to that event**, with a margin of at least 5x the configured timeout. The `timeout=` values under test are unchanged.
- F3: the artifact's facts come only from the world's `Clock`/`Tick` and the scripted probe. The test waits on the app-server's `command_started` log line (`codex_received`), never on elapsed seconds.
- F5: the test drives the daemon's tick by hand (`app_module.TICK_SECONDS` is large, and the test calls the tick), or polls the escalation row with a bounded `wait(lambda: …)`.

**Ways it can fail:**
1. A larger timeout makes the test pass. That is forbidden: the diff must not raise any timeout or sleep constant.
2. F3's artifact changes. It must stay byte-identical (`m4r_long_command`).
3. F2's event file is read before it is flushed.

- [ ] **Step 1: Failing check:** `sb-test repeat … --times 50 --load 10` for each of:
  - `tests/test_account_health.py::test_run_cmd_timeout_stops_a_child_behind_a_sudo_like_relay`;
  - `tests/test_account_health.py::test_server_mode_probe_timeout_stops_the_worker_side_cli`;
  - `tests/test_account_health.py::test_codex_hang_is_bounded`;
  - `tests/test_account_health.py::test_concurrent_probes_one_hanging_does_not_delay_the_other`;
  - `tests/e2e/test_m4r_long_command.py` (both tests);
  - `"tests/test_routine.py::test_the_daemon_escalates_routine_questions[on]"`.
- [ ] **Step 2: RED:** record each failure rate and its first failure output. A test that does not fail in 50 under load 10 is run once more with `--load 14`. If it still passes, it is listed as "not reproduced", and the wall-clock dependency is removed anyway: the dependency is visible in the code.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: GREEN.**
- [ ] **Step 5: Measurable check.**
  - 50/50 alone and 50/50 `--load 10` for every id (pasted);
  - `git diff --exit-code tests/e2e/artifacts`;
  - the `--durations` time of each test is ≤ its §4 baseline (for example `test_concurrent_probes…` 3.04 s, the long-command pair 9.2 s and 6.4 s) + 20%;
  - `git diff -U0 | grep -E '^\+.*(timeout|sleep)'` shows no larger value (pasted).
- [ ] **Step 6: Commit** `fix(switchboard): event-driven waits for the account-health, long-command and routine tests (035 Task 6)`.

### Task 7: The order-dependent flake F6 (`test_m4l_auth_key`)

**Files:** Modify the leaking test or fixture the bisect names; `tests/e2e/test_m4l_auth.py` only if the test itself reads ambient state it should not.

**Interfaces:** none new.

**Ways it can fail:**
1. The leak is real process-global state in production code (a module cache of env names, for example `scrubbed_overrides`). Then the fix is in the code, with a test that two configs in one process do not share it.
2. It does not reproduce on this tree (fixed by #73 or Task 1's guard). Then show it: the full serial order passes three times, and record it as "fixed by <commit>".

- [ ] **Step 1: Failing check.** `uv run sb-test bisect tests/e2e/test_m4l_auth.py::test_m4l_auth_key`, using the serial collection order.
- [ ] **Step 2: RED:** the bisect prints `leak source: <file>::<test>`, and `uv run pytest -q -p no:cacheprovider <that test> tests/e2e/test_m4l_auth.py::test_m4l_auth_key` fails. Paste it.
- [ ] **Step 3: Implement** at the writer. Extend Task 1's guard if the leak is a kind it missed (for example a module global): add it to the guard's registry snapshot, with a pytester case.
- [ ] **Step 4: GREEN:** the pair passes.
- [ ] **Step 5: Measurable check.**
  - `sb-test repeat` of the pair, run as one node list (`--times 20`), gives 20/20;
  - `uv run pytest -q -p no:cacheprovider <all files up to and including test_m4l_auth.py in serial order>` passes once;
  - its wall time is recorded.
- [ ] **Step 6: Commit** `fix(switchboard): <leak> no longer reaches test_m4l_auth_key (035 Task 7)`.

### Task 8: Web in the tiers: one build, parallel Playwright, vitest and tsc

**Files:** Create `.../sbtest/web.py`. Modify `.../sbtest/cli.py` (fenced), `web-ui/playwright.config.ts` (`outputDir: "test-results/m2b"`). `web-ui/package.json` is unchanged: the `e2e:*` scripts stay for manual use.

**Interfaces:**
- `web.configs() -> list[Path]`: `web-ui/playwright*.config.ts`, sorted.
- `web.run(stages: set[Literal["vitest","tsc","build","playwright"]], configs: list[Path], parallel=4) -> WebResult(per_stage_s, failures)`:
  - `pnpm exec tsc --noEmit`;
  - `pnpm exec vitest run`;
  - `pnpm exec vite build && node scripts/check-sw.mjs` (once);
  - then `pnpm exec playwright test -c <cfg>` for each config, at most `parallel` at a time, each with its own `SWITCHBOARD_E2E_*_PORT` from the config's own free-port code.
- `web.configs_for(changed: set[str]) -> list[Path]` (used by Task 9):
  - `web-ui/e2e/<n>.spec.ts`, `tests/e2e/<n>_server.py` or `web-ui/playwright.<n>.config.ts` selects that config (`m2b` maps to `playwright.config.ts`);
  - `web-ui/src/**` selects all configs, or `p2e` + `rp` + named ones, by the measured rule below.
- `sb-test --tier full --web-only`.

**Ways it can fail:**
1. Two configs' free-port probes race and pick one port. Each config's port env var is set by `web.py` from its own `bind(0)` before launch, and the configs' `??=` keeps it.
2. A server's `mkdtemp` state survives and fills `/tmp`. Check the servers clean up, or delete `sb-*` dirs older than the run.
3. Parallel daemons write one artifact. Each server has its own `ARTIFACT_NAME`; Task 1's name check covers `*_server.py` too (extend it here if it did not).
4. The m2b `outputDir` change breaks an artifact path in a spec. Grep `test-results` in `web-ui/e2e`.

- [ ] **Step 1: Failing check.** In `tests/e2e/test_035_runner.py`, add `test_web_configs_map` (the `configs_for` table, with a committed artifact `sbtest_web_map.e2e.json`) and `test_playwright_output_dirs_are_disjoint`: no config's `outputDir` is a prefix of another's.
- [ ] **Step 2: RED:** the disjoint test fails on `test-results` against `test-results/m4`, and `configs_for` does not exist.
- [ ] **Step 3: Implement.** First, **measure**:
  - one build;
  - each config serially (`time`);
  - all 13 at `parallel=4`.
  Record all 14 numbers in the task report. Then set the `web-ui/src/**` rule: **all configs** if all 13 at `parallel=4` take ≤ 240 s; otherwise `p2e` + `rp` + named configs. Write the chosen rule and its numbers in `web.py`'s docstring.
- [ ] **Step 4: GREEN.**
- [ ] **Step 5: Measurable check.**
  - `/usr/bin/time uv run sb-test --tier full --web-only --strict-budget 420` exits 0: tsc, vitest, one build and all 13 Playwright configs in ≤ 420 s, 0 failed;
  - the per-stage times are pasted;
  - `git status --porcelain` is clean afterwards, apart from git-ignored output.
- [ ] **Step 6: Commit** `test(web-ui): one build and parallel Playwright configs in sb-test (035 Task 8)`.

### Task 9: The touched tier: changed set, import map, rules, escalation

**Files:** Create `.../sbtest/select.py`, `tests/fixtures/sbtest_tree/` (a frozen mini tree), `tests/e2e/test_035_select.py`, `tests/e2e/artifacts/sbtest_select.e2e.json`. Modify `.../sbtest/cli.py` (fenced).

**Interfaces:**
- `changed_files(repo: Path, base: str = "main") -> set[str]`: the union of `git diff --name-only $(git merge-base HEAD base)…HEAD`, `git diff --name-only` (unstaged), `--cached`, and `git ls-files --others --exclude-standard`. Paths are relative to the repo root. `--changed F…` replaces it, which tests use.
- `ImportMap.build(root: Path) -> ImportMap`: the AST of every `tests/**/*.py`. It holds `own[test_file] -> set[module]` (from `import x.y` and `from x import y`, recording both `x` and `x.y`) and `helper_importers[helper_module] -> set[test_file]` (transitive through non-`test_` modules under `tests/`).
- `DYNAMIC_EDGES: dict[str, set[str]]`: explicit edges for dynamic imports found by grepping `importlib.import_module`, `__import__` and string plugin paths in `src/` (each with a comment naming the site).
- `select(changed, imap, root) -> Selection(files: dict[test_file, list[Reason]], escalated: str | None, web: WebPlan)`. `Reason` is one of:
  - `changed`;
  - `helper:<path>`;
  - `imports:<module>`;
  - `package-data:<pkg>`;
  - `smoke`.
- `ESCALATE = ("switchboard/pyproject.toml", "switchboard/uv.lock", "switchboard/tests/conftest.py", "switchboard/tests/e2e/conftest.py", "switchboard/tests/isolation.py", "switchboard/tests/e2e/m4_harness.py", "switchboard/src/switchboard/devtools/sbtest/")`.
- `SMOKE = tests/e2e/test_m4{,b,l,r,s}_harness_smoke.py`.
- `sb-test --tier touched [--base REF] [--changed F…] [--dry-run] [--strict-budget]`:
  - `--dry-run` prints one line per file with its reasons, the estimate from `durations.json`, and the web plan;
  - a run calls Task 4's `pytest_argv("touched", files, workers())`, then ruff, then Task 8's `web.run` for the web plan.

**Ways it can fail (each is a named change set in the E2E):**
1. A changed helper (`tests/e2e/m4r_harness.py`) does not select the tests importing it **through another helper** (`m4s_harness` imports `m4r_harness`).
2. `from switchboard.core import heartbeat` is not seen as importing `switchboard.core.heartbeat`.
3. A changed `src/switchboard/workflow/prompts/plan-v1.md` selects nothing.
4. A changed `__init__.py` selects only `import pkg` users and misses `from pkg.sub import x` users. Rule: `__init__` selects the importers of anything under the package.
5. A docs-only change selects more than smoke plus ruff.
6. An escalation file runs the touched tier anyway.
7. A deleted source file crashes the map. A deleted test file is ignored.
8. Untracked new test files are missed.
9. A rename shows only the new path. Use `--name-status -M` and take both paths.
10. `--base` is missing on a detached checkout: fall back to `origin/main`, then fail loudly.

- [ ] **Step 1: Failing check.** Build `tests/fixtures/sbtest_tree/`: about 8 source modules in two packages with a prompt `.md`; about 10 test files including two helpers (one importing the other); a `web-ui/` stub with two specs and `playwright.<n>.config.ts`. `test_selection_on_the_frozen_tree` runs `sb-test --tier touched --dry-run --root <tree> --changed …` for **12** change sets: the 10 failure modes, plus "one web component" and "one Playwright spec". It writes `sbtest_select.e2e.json` (the selection with reasons, no times). Also add `test_selection_on_the_checkout_is_sane`: on the real tree, each of the five recent-task change sets below selects its own changed tests, and the smoke set, and never escalates.
- [ ] **Step 2: RED:** `uv run pytest -q tests/e2e/test_035_select.py` fails (no `select`).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: GREEN** (`SWITCHBOARD_UPDATE_ARTIFACTS=1` once, then read the artifact line by line against the 12 expectations written in Step 1's docstring).
- [ ] **Step 5: Measurable check:** five replayed task-sized change sets, each `uv run sb-test --tier touched --changed <files> --strict-budget 300` exits **0**, with the summary line and the wall time pasted:
  1. `switchboard/src/switchboard/core/heartbeat.py switchboard/tests/test_heartbeat.py` (M4R-style);
  2. `switchboard/src/switchboard/core/service.py` (the largest unit fan-in, about 67 files);
  3. `switchboard/src/switchboard/config.py` (about 111 files, 24 E2E: the worst normal case);
  4. `switchboard/src/switchboard/channels/render.py switchboard/web-ui/src/pages/Chat.tsx` (Python plus web);
  5. `switchboard/tests/e2e/m4r_harness.py` (a world helper).

  If case 3 is over 300 s, do not trim the rules. Report the number. The ruling in the report is then either to split `config.py`'s importers by symbol (`from switchboard.config import X` selects by `X`) or to accept 3 as an escalation. The operator decides; record it in the execution record.
- [ ] **Step 6: Commit** `test(switchboard): the touched tier: import-map selection with escalation (035 Task 9)`.

### Task 10: Durations, docs, and the final timed gate

**Files:** Modify `AGENTS.md` (fenced, the Testing and Parallel execution sections, spec §5.5 wording), `switchboard/README.md` (testing section), `tests/durations.json` (refresh), `docs/superpowers/followups/README.md` (remove 035 from the table and its section; add a one-line pointer in Done). Create `docs/superpowers/research/reports/2026-10-xx-035-suite-timings.md` (the numbers only).

- [ ] **Step 1: Failing check.** `tests/test_035_policy.py::test_agents_md_names_the_tiers` asserts that AGENTS.md contains `sb-test --tier touched`, `sb-test --tier full` and `tests/quarantine.json`, and that `quarantine.json` is `[]`.
- [ ] **Step 2: RED:** it fails on AGENTS.md.
- [ ] **Step 3: Implement** the docs. Then run `uv run sb-test --tier full --record-durations` once and commit `durations.json`.
- [ ] **Step 4: GREEN.**
- [ ] **Step 5: Measurable check (the gate).**
  - `/usr/bin/time -l uv run sb-test --tier full --strict-budget 1200` exits **0**, **twice**, on an otherwise idle machine;
  - `.sb-test/last-full.json` `passed_ids_sha256` is identical across the two runs;
  - `git diff --exit-code tests/e2e/artifacts` passes;
  - `uv run sb-test --tier touched --changed switchboard/src/switchboard/core/heartbeat.py --strict-budget 300` exits 0;
  - `uv run pytest -q -m parity` passes;
  - the report file records: the serial control (one `uv run pytest -q -p no:cacheprovider`, in the background), both full runs per stage, the speed-up, the worker count, the peak RSS, the 20 slowest tests, and the quarantine count (0).
- [ ] **Step 6: Commit** `docs(switchboard): sb-test tiers in AGENTS.md and README; suite timings (035 Task 10)`.

---

## Self-review

- **Spec coverage:**
  - O1 (the tiers and budgets): Tasks 4, 8, 9 and 10, asserted by `--strict-budget`;
  - O2 (local only): no CI file in the File Structure;
  - O3 (flakes):
    - F1 and F4: Task 5;
    - F2, F3 and F5: Task 6;
    - F6: Task 7;
    - F7 and F8: Task 3;
    - quarantine: Task 2, ending empty in Task 10;
  - the rulings:
    - R1, R2, R6 and R7: Task 4;
    - R3 and R9: Task 2;
    - R4 and R10: Task 9;
    - R5: Task 1;
    - R8: Task 2's policy test;
    - R11: Task 8;
    - R12: Task 3;
    - R13: Task 7;
  - spec §5.5 (AGENTS.md and SDD): Task 10.
- **Every task has a measurable check:**
  - T1: 0 isolation errors in a timed parallel run;
  - T2: 20/20 `repeat` in ≤ 90 s, no stray burners;
  - T3: 50/50 + 50/50 and `pnpm test` ≤ 40 s;
  - T4: `--python-only --strict-budget 900`;
  - T5 to T7: 50/50 + 50/50 and durations ≤ baseline + 20%;
  - T8: `--web-only --strict-budget 420`;
  - T9: five change sets at `--strict-budget 300`;
  - T10: two full runs at `--strict-budget 1200` with identical pass sets.
- **Placeholders:** the exact pins of `pytest-xdist` and `pytest-timeout` are chosen at build time (the measurements used xdist 3.8.0). So is the timings report's date. The two named rules Task 8 and Task 9 may change (the Playwright rule, and the `config.py` fan-in) carry the numbers that decide them and who decides. Nothing else is left open.
- **Type and name consistency:**
  - `sb-test` subcommands (`repeat`, `bisect`, `parity`) and flags (`--tier`, `--changed`, `--dry-run`, `--strict-budget`, `--record-durations`, `--python-only`, `--web-only`, `--load`, `--times`) are defined once in Task 2's `cli.py`, then extended in Tasks 4, 8 and 9 in fenced blocks;
  - `pytest_argv`, `workers`, `Summary`, `Selection` and `web.configs_for` are named the same where they are used;
  - the exit codes: 0 pass; pytest's code on failure; 3 over budget with `--strict-budget`; 4 an invalid quarantine.
- **Risk check:**
  - The touched tier can miss a world-only effect. That is accepted by O1, and the gate catches it.
  - Load flakes are the main risk of `-n 10`. That is why Wave B fixes them before the Wave D gate is judged.
  - Task 9's case 3 (`config.py`) is the one place the 300 s budget may not hold. The plan says so, and does not hide it by trimming.
- **Scope:** no product behaviour changes. The only production edits are the ones a flake's evidence forces (F1 single-flight, F4's git flag), and each comes with its own test.
