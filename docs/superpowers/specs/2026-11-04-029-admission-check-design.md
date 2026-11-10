# 029 A pass that admits a failure is not a pass

**Date:** 2026-11-04. **Roadmap:** 029. **Operator:** asked 2026-11-04, "don't wait on me". **Base:** `cc8/s1` (CC8, PR #177, stacked on #176 → #175). **Migration:** none.

## Problem

A review agent may call `verdict(approve)` while its own text says it "could not verify the migration" or that a test "fails on CI". A builder may end a turn with "all tests pass" next to "fails on CI". Today Core records the approval as clean: the notebook says `review: approve`, 055 posts `verdict: approve at <sha>` and crew's captain check may merge.

## Decisions

**D1. Patterns.** `core/admissions.py`, pure and deterministic, no model call, no I/O. `scan(text, inherited=...) -> list[Admission]` with `Admission(family, phrase, line)`. It drops fenced code, inline code and quoted lines (`>`), splits into sentences and matches each:
- **unverified:** "could not / couldn't / was unable to / unable to verify|confirm|test|run|check", "cannot / can't / could not be verified|tested", "not verified", "unverified", "not tested", "untested", "did not / didn't test|run|verify".
- **failure:** "fails on", "failing on", "still fails", "pre-existing / preexisting bug|failure|error|issue|test failure", "test(s)|check(s)|build|CI fail(s|ed|ing)", "is broken", "breaks on".
- **caveat:** "caveat".
- **skipped:** "skipped", "skipping" (a test count such as "2 skipped" in a test summary is not one).
Not an admission: a negated phrase ("no caveats", "nothing was skipped", "none fail on", "without caveat"), a failure in a sentence about the bug being fixed ("fixes", "fixed", "used to", "previously", "before this change"), and **a failure-family sentence when 028 recorded an inherited failure for this task** and the sentence says it is inherited ("pre-existing", "inherited", "on main", "on the base", "already fail…", "also fails") or names the inherited check or one of its failing ids. "could not verify" is never excused by 028. The table of real phrasings is the test (`tests/test_029_admissions.py`). `VERSION` names the list (`029.1`); it is Core text, versioned like the prompts.

**D2. Pass claims (builders).** `claims_pass(text)`: "all (the) tests pass(ed)", "tests (all) pass", "all green", "CI is green", "all checks pass", "everything passes", not after "not". A builder summary is checked only when it claims a pass **and** admits a failure.

**D3. Inherited, from 028.** `compose/admission_check.inherited(core, task_id)`: the names and shared failing ids of every `check_classes` row with class `inherited` whose `test` request's parent is the composed task or one of its agents.

**D4. A reviewer's approval (composed `review` agents, so 038's same-vendor fallback reviews too).** In `ComposeAgentHandler.handle_tool`, before the notebook line and before 055 posts, when `review.admission_check` is on and the call is `verdict(kind=approve)` with no findings:
- no admission → as today;
- an admission, no bounce pending for this agent, fewer than **2 bounces on the task** → **bounce**: nothing is recorded as the verdict (no notebook verdict line, no 055 post, no `verdict: approve` line). The tool's answer to the **same live session** (this is the bounce: a Core message in the reviewer's own turn, never an orchestrator wake, 057) is:
  > Core did not accept this approval: your verdict admits a possible failure: "<line>". Call verdict again, once: either list it as a finding (kind changes, with findings) or approve with text that explains why it is not a failure. Core accepts the next verdict as it is; an approval that still admits a failure is shown to the operator flagged "admits".
  An `admission.bounced` event is written on the agent, and one Core notebook line `<id> review: approve held: it admits "<line>"` (a notebook line wakes nothing).
- a bounce is pending (the agent's newest bounce has no outcome yet): this verdict is **the answer** and is never bounced again (one bounce per verdict). Outcome `finding` (changes, escalate, or findings given), `explained` (approve, no admission left) or `flagged` (approve, still admitting).
- an admission past the task cap → `flagged` with `bounced: false`.

**D5. Flagged.** A flagged approval is never a clean approve:
- notebook line `<id> review: approve, admits: "<line>"`;
- situation card: a `done_so_far` line `Agent <id> (review) approved, but admits: "<line>"` (newest outcome per agent is `flagged`);
- 055 (when on): the review body gets one `admits: <line>` line per admission and **no `verdict:` line**; its last line is `not a clean approve: the reviewer admits the line(s) above` before the marker. The round row is `verdict approve`, state `done`: no captain enqueue, no builder wake, no question; crew sees no approve at that SHA, so `crew merge` waits for the operator.
- the tool's answer says it was recorded flagged.

**D6. Unanswered bounce.** A reviewer whose turn ends with its bounce pending (it did not call `verdict` again): on its idle Core records outcome `unanswered` and the held approval as flagged (notebook, situation, 055 with the held text). So nothing loops and nothing is lost.

**D7. A builder's summary.** In `RunManager.turn_finished`, after CC8's nudge: a composed `build` agent's current run whose turn summary claims a pass (D2) and admits a failure (D1, with D3) gets one Core message in the same live session, CC8's way (queued, the run stays `running`, no idle, no wake, no turn source):
  > Your summary says the tests pass but also admits a failure: "<line>". Fix it, or say plainly which failure remains and why.
- once per summary chain: a turn started by a bounce is never bounced (a bounce newer than the run's newest idle); its end records outcome `fixed` (no contradiction left) or `flagged` (a Core notebook line `Agent <id> (build) says the tests pass but admits: "<line>"`, and the situation card line);
- at most 2 builder bounces per task; past it, flagged at once;
- never under crew's stop-all, while moving accounts, or with a pending question.

**D8. Events (the measure).** `admission.bounced {role, task_id, run_id, family, phrase, line, version}` and `admission.outcome {role, task_id, outcome, bounced, family, phrase, line}` on the agent's task (`subject_type task`, `subject_id` the agent). Counts per task come from `json_extract(data_json, '$.task_id')`. The later review-outcome learning item reads them.

**D9. Setting.** `review.admission_check: true|false`, default `true`, beside 055/038's `review.*` (already SENSITIVE in `change_config`). Off: nothing is scanned and nothing changes.

## Not changed

The verdict tool's schema and descriptions, the review and build prompts (no pin update), migrations, Pair (retired), stack reviews (`StackVerdictOut`: a separate path, not composed reviews), the 028 classifier.

## Limits

The phrase list is from typical phrasings, not mined from the operator's database; the false-positive rate on real verdicts is not measured (the roadmap's open question; the switch is the escape hatch).
