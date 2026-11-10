# 074 Reviewer quorum Implementation Plan

**Goal:** a composed review that answers "unavailable / overloaded / timed out" is asked again 3 times, 5 min apart; after that, when the other reviewers of the round are clean, the round moves on with `compose.reviewer_skipped`.

**Spec:** `docs/superpowers/specs/2026-11-10-074-reviewer-quorum-design.md`

**Architecture:** one new module `compose/review_quorum.py` (`unavailable`, `on_failed`, `tick`, `skip_line`). Hooks, fenced `# 074`: `RunManager.failed` (before `run_recovery.on_failed`), `RunManager.check_stalls` (next to `run_recovery.tick`), `situation._done_so_far` (the skip line).

## Task 1 (one task: the files are coupled)

1. E2E first: `tests/e2e/test_074_reviewer_quorum.py` on `WakeCostWorld`:
   - an overloaded review waits 5 min, is asked again as a new agent on the same commit, 3 times; the 4th unavailable answer with the other reviewer approved ends it `skipped` (event, notebook line, situation card), no `compose.agent_failed` wake, no `crash.first`;
   - same, other reviewer asked for changes: `compose.agent_failed` wake with the reason;
   - a retry that succeeds: the new agent's verdict is the round's;
   - a quota text (`usage limit`) is not unavailable: the crash path stays;
   - restart while waiting: the retry still comes.
   - Artifact `tests/e2e/artifacts/reviewer_quorum.e2e.json`.
2. `compose/review_quorum.py`, the hooks above.
3. HOW-IT-WORKS: a short 074 paragraph beside 038's; roadmap row 074 → shipped.

Tests: the new E2E, then `uv run python -m switchboard.devtools.testsel touched`.

## Risks

See the spec. `runs.py` is a shared file: the hook is two fenced blocks.

```switchboard-tasks
- id: 074
  title: Reviewer quorum and "unavailable" retry
  files: [switchboard/src/switchboard/compose/review_quorum.py, switchboard/src/switchboard/core/runs.py, switchboard/src/switchboard/core/situation.py, switchboard/tests/e2e/test_074_reviewer_quorum.py, HOW-IT-WORKS.md, docs/superpowers/followups/README.md]
  depends: []
```
