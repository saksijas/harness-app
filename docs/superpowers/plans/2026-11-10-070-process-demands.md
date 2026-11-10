# 070 Process demands never block: Implementation Plan

**Goal:** A reviewer finding that only asks to split the PR, or to add spec or documentation gating, counts as passed in the review gate; the builder declines it with one short reason.

**Spec:** docs/superpowers/specs/2026-11-10-070-process-demands-design.md

**Tech stack:** Python 3.12, SQLite (Core), pytest, ruff. No migration.

## Global constraints

- One classifier (`core/process_demands.py`), called on both gate paths (flow off: `ComposeAgentHandler.handle_tool`; flow on: `review_gh/flow._post`).
- Only reviewer findings are classified, never the operator's (`source: operator`).
- A declined finding is `accepted` with `answer_kind = 'process'`; it never gets a `finding #n` line.
- `compose/agents.py` is a protocol rule file: bump `docs/protocol/protocol.yaml` to version 4 in the same change.
- Shared-file edits fenced `# 070`.

## Review focus

1. A real defect phrased with "split" or "docs" is not declined (classifier table).
2. A process demand next to a real finding: the real one still blocks (E2E world 2).
3. Earlier open findings not in `accept` keep a `changes` verdict a `changes` (flow code path).
4. crew sees no `finding #n` for a declined demand and no orphan delta (E2E world 1).

---

### Task 1: the classifier and both gate paths (one task: the shared files are coupled)

**Files:**
- Create `switchboard/src/switchboard/core/process_demands.py`: `VERSION`, `Demand(kind, reason)`, `of(text)`, `split(findings)`, `passes(body)`, `notebook_line(agent_id, kinds)`.
- Modify `switchboard/src/switchboard/compose/agents.py`: `handle_tool` uses `passes` for the notebook line and the tool answer; `BUILD_RULES` and `REVIEW_RULES` gain the 070 lines.
- Modify `switchboard/src/switchboard/review_gh/flow.py` (`_post`) and `review_gh/text.py` (`review_body` takes `declined`).
- Modify `docs/protocol/protocol.yaml` (version 4), `HOW-IT-WORKS.md` §5j (one paragraph), `docs/superpowers/followups/README.md` (070 status).

**Tests, end-to-end first:**
- `switchboard/tests/e2e/test_070_process_demands.py` (+ artifact `process_demands.e2e.json`): flow on only demands → approve; flow on mixed → real one blocks; flow off → notebook approve line.
- `switchboard/tests/test_070_process_demands.py`: classifier table, failure modes first.
- `switchboard/tests/test_015_agent_rules.py`: the 070 rule keys.

**Run:** the new tests, then `uv run python -m switchboard.devtools.testsel touched` from `switchboard/`.

## Risks

- A false hit hides a real finding: the phrase rules are narrow, defect words veto, 600-character cap.
- A miss blocks as today (the prompt line is the backup: the builder answers `disagree #n: process demand, never blocks`).
