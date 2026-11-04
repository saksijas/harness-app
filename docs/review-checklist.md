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

## Recurring defects (ported from Harness, roadmap 015)

Check the changed surface for each class that applies; a finding names the class.
- A rename is applied everywhere: grep the old spelling, in code, tests and docs.
- New durable state only when nothing existing derives the signal; reuse the existing typed helper, not a second copy of it.
- One shared check, not two (launch and retry call the same function); a gate on one path is on every equivalent path.
- Sibling writes happen in one transaction; the authorizing row is checked inside the same compare-and-set as the write.
- A refusal names the command that really clears it, and writes nothing.
- A rollback reuses the forward path; a cache is invalidated on every mutation that changes what it holds.
- Tests change in the same candidate; the lifecycle doc changes when a state, refusal or command changes.
- An accepted gap gets a named follow-up, not a silent skip.

Worked examples (real defects that passed their own tests first):
- **Identity by timestamp.** Settling a merged candidate retired a row published after the merge. Ask which rows belong to this candidate, by durable linkage, never "every live row for the issue".
- **Delete keyed on the pair only.** Removing one edge deleted another kind of edge between the same two ends. The kind belongs in the key, the delete and the readers.
- **Authorizing row checked outside the compare-and-set.** A check ran before its transaction and committed a binding that a release had already invalidated.
- **Insert-or-ignore reporting success.** A backfill reported success while a conflicting row stayed. Every write path tells exact-existing, missing and conflicting apart, and reports the true count.
