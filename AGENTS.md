# Agent instructions

## Testing

- Never write unit tests after you write code.
- Highly prefer E2E tests as the sole testing mechanism. Use them to verify complex features work. At the end of E2E tests, produce a verifiable and repeatable artifact.
- If you must test a system in isolation, first write down all the ways it could fail, then write the code.

The Switchboard end-to-end harness lives in `switchboard/tests/e2e/`. Each
milestone has a world (`World` in `m4_harness.py`, `m4b_harness.py`,
`m4r_harness.py`, `m5_harness.py`, `ComposeWorld` in `compose_harness.py` and so
on) that runs the real daemon in-process against a throwaway state dir and
config, with fakes only at external boundaries (agent runtimes, GitHub,
Telegram, Linear).
<!-- 031 Task 14 -->
Deliver is gone: new work is a composed task (`ComposeWorld`, its
`ComposeIssuesWorld`, `ComposeLinearWorld` and `ComposeImproveWorld`), or a
manual run. A scenario that needs a delivery's rows writes them as history
(`m4_harness.history_delivered`), and one that needs a workflow step run uses
the test kind (`m4_harness.kind_step`).
<!-- end 031 Task 14 --> `run_cli(...)` drives the
`switchboard` CLI in-process. Each scenario writes a deterministic
`tests/e2e/artifacts/*.e2e.json` artifact and compares it with the committed
file; `SWITCHBOARD_UPDATE_ARTIFACTS=1` rewrites the artifacts after an intended
change.

<!-- CI touched tier -->
While developing, run `uv run sb-test touched` from `switchboard/` (the touched tests
plus ruff, plus the web checks when `web-ui/` changed; `--dry-run` shows the selection
and why). It runs in parallel from 8 files. A shared module (`core/runs.py`,
`core/service.py`, `config.py`, ...) is capped to its key suites and the smoke set (the
run prints `capped:`). The full suite is `uv run sb-test full`: the whole pytest suite in
parallel (pytest-xdist, one isolated HOME/TMPDIR per worker, longest files first), then
ruff, in about 20 minutes on a busy machine (035). It is the controller's gate, not a per-task check.
Exit 3 means the change is escalated (conftest, `m4_harness`, project config): report
it; the controller runs `sb-test full`. CI (`.github/workflows/ci.yml`) is manual-only
(`gh workflow run ci`). Flakes are fixed at their cause, never retried, skipped or given
a larger timeout. E2E artifacts are still committed; regenerate the ones your change
touches with `SWITCHBOARD_UPDATE_ARTIFACTS=1`.
<!-- end CI touched tier -->

<!-- builder decisions -->
## Decisions you make yourself

Default rule: when a choice can be undone, sits inside the brief and has a
repo convention or an obvious safest option, make it, record it under
**Decisions** in your report (and in your notes), and carry on. Do not ask.

- **A suite you do not run per task** (the Playwright suites, the full suite,
  `tests/live/`): run the touched tier and list in your report the suites you
  did not run and why. The controller runs `uv run sb-test full` at the gate;
  touched-tier exit 3 (escalated) is a line in your report, not a question.
- **Test fallout from a removal the brief asks for:** delete the removed
  feature's own tests and artifacts; port the tests of surviving features to
  the replacement world (`ComposeWorld`, `m4_harness.history_delivered`,
  `m4_harness.kind_step`); regenerate the artifacts you touch with
  `SWITCHBOARD_UPDATE_ARTIFACTS=1`. If the fallout is far larger than the
  brief expects, send the orchestrator a proposed split (what lands now,
  what follows) and keep going on the first part.
- **A review finding outside the brief:** fix it if your change caused it,
  or if the fix is small and in files you already touch. Otherwise record it
  as a follow-up in your report (file, risk, suggested fix). Raise it as a
  question only when shipping without the fix is a real risk.
- **Compat and shape choices** (a shim or a clean removal, migrating
  history rows or keeping them, fences): follow the nearest existing
  convention and name the precedent you followed.

Ask only to change what the brief asks for, for security or data-loss risk,
an irreversible step, money, or UI and wording taste. Every question carries
your recommended option and what you will do if nobody answers.
<!-- end builder decisions -->

## Parallel execution (milestone builds)

- **Run unblocked tasks in parallel:** run every task whose own dependencies have merged at once, each in its own worktree. Overlap milestones when the earlier one's remaining work doesn't touch the same files.
<!-- CI touched tier -->
- **Per-agent checks:** the touched tier (includes ruff).
- **Controller gate:** `uv run sb-test full` from `switchboard/`, locally, once per wave and when a change escalates (035). CI stays manual-only (`gh workflow run ci`).
<!-- end CI touched tier -->
- **Fence shared-file edits** (`# <milestone> Task <n>`) so merges stay mechanical.
- **Product version:** follow-up 013 builds the same rule into Switchboard itself.

## Review checklist

- A PR that touches the eval set's `gate_paths` (listed in `switchboard/evals/set.yaml`) carries an **Eval delta** block in its description. Make it with `switchboard eval cite RUN` from `switchboard/`. See [HOW-IT-WORKS, Evals](HOW-IT-WORKS.md#4c-evals).

<!-- 083 S3 -->
## Reads are fast

- A read never waits on git, gh or the network. Slow facts come from a snapshot kept by a background refresher; the response carries `as_of` and `refreshing`.
- Build cards only for the rows shown. Per-repo external calls run concurrently, each with a timeout.
- Budget: a warm read answers in under 500 ms. `uv run python scripts/speed_check.py` (from `switchboard/`) times every parameterless GET and exits 1 when any warm read is 500 ms or more.
- The rule binds a future Rust port as well.
<!-- end 083 S3 -->

<!-- 083 T2 -->
## Web UI

- Work under `switchboard/web-ui/` follows `switchboard/web-ui/DESIGN.md` (rules), `switchboard/web-ui/docs/components.md` (which component) and `switchboard/web-ui/AGENTS.md` (the short version). Wording is in `switchboard/web-ui/src/COPY.md`.
- The skill with the workflow, golden files and banned list is `.agents/skills/switchboard-ui/SKILL.md`.
<!-- end 083 T2 -->
