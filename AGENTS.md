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
While developing, run `uv run python -m switchboard.devtools.testsel touched` from
`switchboard/` (the touched tests plus ruff, plus the web checks when `web-ui/` changed;
`--dry-run` shows the selection and why). Never run the full suite locally; the full
suite is `.github/workflows/ci.yml`, which runs only by hand (`gh workflow run ci`), not
on PRs or main. Exit 3 means the change is escalated (conftest, `m4_harness`, project
config): report it so the operator can start the full run by hand. E2E
artifacts are still committed; regenerate the ones your change touches with
`SWITCHBOARD_UPDATE_ARTIFACTS=1`.
<!-- end CI touched tier -->

## Parallel execution (milestone builds)

- **Run unblocked tasks in parallel:** run every task whose own dependencies have merged at once, each in its own worktree. Overlap milestones when the earlier one's remaining work doesn't touch the same files.
<!-- CI touched tier -->
- **Per-agent checks:** the touched tier (includes ruff).
- **Controller gate:** CI is manual-only (`gh workflow run ci`); the controller does not run the full suite locally and asks the operator to start `ci` when a change escalates.
<!-- end CI touched tier -->
- **Fence shared-file edits** (`# <milestone> Task <n>`) so merges stay mechanical.
- **Product version:** follow-up 013 builds the same rule into Switchboard itself.

## Review checklist

- A PR that touches the eval set's `gate_paths` (listed in `switchboard/evals/set.yaml`) carries an **Eval delta** block in its description. Make it with `switchboard eval cite RUN` from `switchboard/`. See [HOW-IT-WORKS, Evals](HOW-IT-WORKS.md#4c-evals).
