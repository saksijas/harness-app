# Review checklist (harness-app)

Read by Switchboard's reviewer at the base commit (`repos.yaml` `review.checklist`).

## Receipts: what Core runs, and what it doesn't

Core's validation for harness-app produces these receipts, and only these:
- `lint`: `ruff check .` in `switchboard/`
- `docs-tests`: the docs and config tests
- `web-typecheck`: `tsc --noEmit` in `switchboard/web-ui`
- `web-unit`: `vitest run` in `switchboard/web-ui`

**Don't require a Core receipt for:**
- **The full `pytest` suite.** It takes about 2 h, and some tests can't run inside the validation sandbox. A per-task "touched" tier replaces it once roadmap item 035 lands.
- **Playwright E2E** (`pnpm run e2e:*`). It isn't required during development (operator, 2026-10-19).

For those two, judge the builder's own reported run instead: the command, the counts and the failures. Ask for a change only if that report shows a real failure caused by the candidate.

## Code

- E2E tests come first (`AGENTS.md`). A new behaviour comes with a test that fails without it.
- Shared-file edits are fenced (`# <phase> Task <n>`), so merges stay mechanical.
- No raw error text or secrets reach the operator. Agent text shown to the operator is escaped.
