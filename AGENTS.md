# Agent instructions

## Testing

- Never write unit tests after you write code.
- Highly prefer E2E tests as the sole testing mechanism. Use them to verify complex features work. At the end of E2E tests, produce a verifiable and repeatable artifact.
- If you must test a system in isolation, first write down all the ways it could fail, then write the code.

The Switchboard end-to-end harness lives in `switchboard/tests/e2e/`. Each
milestone has a world (`World` in `m4_harness.py`, `m4b_harness.py`,
`m4r_harness.py`, `m5_harness.py` and so on) that runs the real daemon in-process
against a throwaway state dir and config, with fakes only at external
boundaries (agent runtimes, GitHub, Telegram, Linear). `run_cli(...)` drives the
`switchboard` CLI in-process. Each scenario writes a deterministic
`tests/e2e/artifacts/*.e2e.json` artifact and compares it with the committed
file; `SWITCHBOARD_UPDATE_ARTIFACTS=1` rewrites the artifacts after an intended
change.

Run the tests from `switchboard/`: `uv run pytest -q`, and `uv run ruff check .`.

## Parallel execution (milestone builds)

- **Run unblocked tasks in parallel:** run every task whose own dependencies have merged at once, each in its own worktree. Overlap milestones when the earlier one's remaining work doesn't touch the same files.
- **Per-agent checks:** your own tests, the suites you touched, E2E and ruff.
- **Controller gate:** the controller runs the full suite once per wave.
- **Fence shared-file edits** (`# <milestone> Task <n>`) so merges stay mechanical.
- **Product version:** follow-up 013 builds the same rule into Switchboard itself.

## Review checklist

- A PR that touches the eval set's `gate_paths` (listed in `switchboard/evals/set.yaml`) carries an **Eval delta** block in its description. Make it with `switchboard eval cite RUN` from `switchboard/`. See [HOW-IT-WORKS, Evals](HOW-IT-WORKS.md#4c-evals).
