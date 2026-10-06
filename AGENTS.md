# Agent instructions

## Testing

- Never write unit tests after you write code.
- Highly prefer E2E tests as the sole testing mechanism. Use them to verify complex features work. At the end of E2E tests, produce a verifiable and repeatable artifact.
- If you must test a system in isolation, first write down all the ways it could fail, then write the code.

The CLI end-to-end harness lives in `tests/e2e/`: `run_cli(...)` drives
`hermes-orchestrator` in-process against a throwaway state dir and config
root, with fakes only at external boundaries, and each scenario writes a
deterministic `*.e2e.json` artifact.

## Parallel execution (milestone builds)

- **Run unblocked tasks in parallel:** run every task whose own dependencies have merged at once, each in its own worktree. Overlap milestones when the earlier one's remaining work doesn't touch the same files.
- **Per-agent checks:** your own tests, the suites you touched, E2E and ruff.
- **Controller gate:** the controller runs the full suite once per wave.
- **Fence shared-file edits** (`# <milestone> Task <n>`) so merges stay mechanical.
- **Product version:** follow-up 013 builds the same rule into Switchboard itself.
