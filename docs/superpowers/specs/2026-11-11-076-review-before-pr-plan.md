# 076 Review before PR Implementation Plan

**Goal:** with `repos.yaml` `review.required_before_pr` on, `open_pr` is refused unless a composed review agent's latest verdict at the PR head's SHA passed (approve, or changes-resolved). Each PR of a stack needs its own.

**Spec:** `docs/superpowers/specs/2026-11-11-076-review-before-pr-design.md`

## Global constraints

- Default off: open_pr unchanged. The verdict event is recorded either way (spec D2).
- A refusal writes nothing. One shared check (`review_gate.refusal`) on every open_pr path (live and captured).
- No migration, no model call. Fence shared-file edits with `# 076 Task <n>`.
- `uv run sb-test touched` before each commit; never push.

## Tasks (one PR; Tasks 2-3 share `agents.py`/`publish.py`, so one builder in order)

### Task 1: E2E first (`switchboard/tests/e2e/test_076_review_before_pr.py`)

Ways it can fail, written before the code:
1. a PR opens with no review, a stale review (older SHA), or a `changes` at the head;
2. an approve at the head is refused, or a changes-resolved (process demands only) is;
3. a flagged approve (029) or an `escalate` counts;
4. a refusal writes a PR row, an event or a Core line;
5. a stack's upper PR opens on the lower PR's review;
6. with the setting off anything changes;
7. a CC4 held verdict on idle, or 029's held approve, records no head.

Scenarios (ComposeWorld, like 069's; artifact `076_review_before_pr`): refuse with no review → review an older head → refused stale → review the head, `changes` → refused → builder pushes, review approves the new head → PR opens; a two-PR stack (lower reviewed, upper not → upper refused, then reviewed → opens); setting off = today.

### Task 2: setting and record (`config.py`, `compose/review_gate.py`, the three record points)

- `ReviewConfig.required_before_pr: bool = False`; `config.example/repos.yaml` commented line.
- `review_gate.py`: `EVENT`, `passes(core, agent, body, flagged)` (D3, reusing `review_gh.flow.process_pass`), `record_tx(core, agent, kind, head, passes)`, `refusal(core, task_id, branch, sha)`.
- Call `record_tx` inside the existing transactions of `agents.handle_tool`, `review_pipeline._accept(unanswered)`, `admission_check.on_review_idle`; the head from `review_gh.flow.reviewed_head`.
- Unit tests `switchboard/tests/test_076_review_gate.py`: allow; refuse with none; stale head; changes then a later approve at a new head; changes at the head refuses; two reviewers one changes; a stack (lower reviewed, upper not); flagged approve and escalate never pass; changes-resolved passes; running agent's verdict ignored; config default false and a typo rejected.

### Task 3: the gate in `publish.open_pr`

After `checked_tip`, when `repo.review.required_before_pr` (and not `tree`, pending open question 1): `refusal(...)` → `Refused`. Covers the eval-capture path (the check is before it).

### Task 4: docs

`switchboard/README.md` (repos.yaml settings) and HOW-IT-WORKS **5u. A PR opens only on a reviewed head**; the roadmap entry 076 in `docs/superpowers/followups/README.md`; follow-ups 076b/076c as decided.

## Risks

- A verdict event missed on one record path would refuse a reviewed head (fails closed); test 7 covers the three paths.
- `reviewed_head` reads the PR's 055 round; before the first PR there is none, so it is the checkout (the case this gate meets).
- 013 plan tasks break with the gate on unless exempted (open question 1).
