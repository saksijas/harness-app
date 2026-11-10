# 070: Process demands never block

Date: 2026-11-10. Status: built on without an approval round (operator rule
2026-11-07: *"we dont need approvals on specs we can build on top of it"*).
Roadmap: [070](../followups/README.md#070--process-demands-never-block).

## Requirement

A reviewer request to split the PR, or to add spec or documentation gating,
counts as passed in the review gate; the builder declines it with one short
reason. Core classifies it where it can; a prompt line is the backup.

## Today

A composed review agent calls `verdict` (`approve`, `changes`, `escalate`)
with optional `findings` (055). Two paths read it:

- **Flow off** (`review.github_conversation: false`, the default): Core
  writes `<agent> review: <kind>` in the notebook (`ComposeAgentHandler.
  handle_tool`); the orchestrator reads `changes` and sends the builder back.
- **Flow on** (055): `review_gh/flow._post` stores each finding open in
  `gh_review_findings`, posts it as a `finding #n` line, wakes the builder,
  and `finish_block` holds `finish(pr)` while any finding is open. crew's
  merge check wants a `delta #n at <sha>` for every `finding #n` line.

Nothing tells a process demand from a defect: "please split this PR" holds
the task exactly as a missing auth check does.

## The change

### D1. One classifier in Core (`core/process_demands.py`)

`of(text) -> Demand | None`, pure, versioned (`VERSION = 1`), like 029's
`core/admissions.scan`. A text is a process demand only when all hold:

- it asks for one of: **split** (split / break up the PR or change into
  smaller or separate PRs, "too large to review"), **spec** (add or write a
  spec, design doc, RFC, ADR or plan; "no spec", "spec first", spec
  approval), **docs** (documentation as a gate: "document this before
  merging", "needs docs first", docs approval);
- it names no defect: no bug, failure, crash, regression, security, leak,
  race, wrong/incorrect behaviour, missing test, data loss;
- it is short (at most 600 characters): a long finding is rarely *only* a
  process demand.

Conservative on purpose: a miss blocks as today; a false hit would hide a
real finding. A documentation finding about wrong content ("the lifecycle
doc says X, the code does Y") names no gate and is not matched.

`split(findings)` partitions a verdict's findings; `passes(body)` is true
for a `changes` verdict whose findings are all process demands (at least
one), with no `followups`, or with no findings and a `text` that is itself
a process demand. Only reviewer findings are classified: the operator's own
GitHub comments (`source: operator`) are never declined.

### D2. Flow off: the notebook line counts it as passed

`handle_tool` writes `<agent> review: approve (070: N process demand(s)
declined: split, spec)` instead of `review: changes` when `passes(body)`.
The tool answer tells the reviewer Core declined them. The verdict body is
otherwise unchanged; 029's admission check runs on approves only, so it does
not see these (a changes verdict was never scanned).

### D3. Flow on: declined in the 055 conversation

In `_post`, a reviewer's fresh finding that is a process demand is stored
`accepted` with `answer_kind = 'process'` and `answer_text` the short reason
(no migration: `answer_kind` is free text). It is not posted inline and has
no `finding #n` line (crew would wait for its delta); the review body lists
it as `process demand, not blocking: <kind> — <text>`. 042's learning reads
it as `withdrawn` (accepted, not a delta): no defect, the right bucket.

When the verdict is `changes` and, after the split, nothing real remains
(no real fresh finding, no follow-up, every earlier open finding in
`accept`), Core posts it as `approve`: the round is `approved`, the captain
check runs, the builder is not woken, `finish` is not held. The notebook
round line adds `, N process demand(s) declined`.

### D4. The prompt backup (`compose/agents.py`)

- `BUILD_RULES`: "A review finding that only asks to split the PR or to add
  spec or documentation gating is a process demand: it never blocks.
  Decline it with one short reason (on GitHub: `disagree #n: process
  demand, never blocks`) and change nothing for it."
- `REVIEW_RULES`: "A request to split the PR or to add spec or
  documentation gating is never a blocking finding: Core counts it as
  passed."

`compose/agents.py` is a protocol rule file: `docs/protocol/protocol.yaml`
goes to version 4. The repo has no `-v1` template for these rules (they are
constants, 015), so the lines are added there.

## Decisions outside the brief

- Classify in Core by phrase rules, not a model call: deterministic,
  free, testable (as 029 did).
- Severity does not matter: a "Critical" split request is still a process
  demand (the README: counts as passed). The defect words guard real ones.
- No new finding state: `accepted` + `answer_kind = 'process'` keeps every
  reader (`open_only`, `finish_block`, crew lines, learning) correct without
  a migration.
- No UI change: the notebook and the GitHub body carry it.

## Not in scope

069's late-finding guard, CC9 delta rules, Reopen buttons, a decline event
list on the task card.

## Tests

- E2E (`tests/e2e/test_070_process_demands.py`, artifact
  `process_demands.e2e.json`), on ComposeWorld with the fake gh:
  1. flow on: a `changes` verdict with only a split and a spec finding is
     posted as approve, no `finding #` line, two `process demand` lines,
     findings `accepted`/`process`, round `approved`, builder not woken,
     `finish` not held;
  2. flow on: a process demand next to a real finding: the real one blocks
     as before, the demand is declined;
  3. flow off: the notebook line is `review: approve (070: …)`.
- Classifier table (`tests/test_070_process_demands.py`): failure modes
  first — a defect phrased with "split", a docs-content finding, a long
  mixed finding, a spec mention without a demand.
- `tests/test_015_agent_rules.py`: the new rule keys.
