# INFRA-412 — a settlement fenced by a seat rotation must not consume its candidate

Branch `prep/stale-settlement-outcome`, based on INFRA-397's submitted
head `b3e1ea18` (which contains `main` plus the two production-path
seams in `tests/test_reviewer_seat_flip.py`) and since merged with
`origin/main` at `b65c5b0e` (INFRA-411, manifest identity digest-only).
This closes the FIRST of the two "Known limits" INFRA-397's notes hand
to the Coordinator, and — after the two correction rounds recorded below —
the residue the first close itself left in the `merging` window.

## The claims, verified on this base

**(i) held, exactly as stated.** `MergerTurnService._settle_wake` reads
the reviewer-channel binding once (`merger_turns.py:3356-3357`,
`_submission_binding_is_live`, `:709`) and never again. A rotation landing after
that read leaves the settling process running on to
`ReviewService.complete_review` (`reviews.py:5339`), where
`record_verdict` (`:5385`) writes the `reviews` row and its settlement
FIRST, and `merge_approved`'s settlement-claim fence (base `:5462-5482`) then
answers `STALE_SETTLEMENT`. Back in `_settle_wake`,
`complete_admitted_wake` ran unconditionally (base
`merger_turns.py:3611`) and `_is_settling_outcome` (base `:5410`, now
`:5520`) did not list `stale_settlement`, so `_record_settled` (base
`:5465`, now `:5590`), called from `_settle_and_release` (`:3242`,
the `_record_settled` line at base `:3273`), settled the row too.

Measured end state on the base, through production entry points
(`candidate-ready` → `reviewer-seat register|rotate` → tick →
`packet-fetch` → `review-context` → `submit-review`, with the settlement
suspended inside the merge step): wake `completed`, `submitted_verdicts`
`settled`, a `reviews` row present, `merge_calls == []`. The supported
escape — the new seat's `submit-review` superseding the stale row
(`_supersede_submission`, `merger_turns.py:5463`) — is then
unreachable, because `submit_review`'s outstanding-wake gate
(`merger_turns.py:4491-4495`) rejects with "no outstanding admitted or
delivered wake for the project".

**(ii) held as written, but its consequence is NOT what the critique
predicted.** `reviews.py` (base `:5462`, now `:5491`) gates the fence on
`settlement.state == "recorded"`, so a settlement already `merging` is
exempt — deliberately, because its previous owner may have crossed the
GitHub boundary before crashing. See the decision section below for what
actually happens.

## Contract after this change

A settlement that is fenced as stale consumes nothing:

* it writes nothing at all (whole-database before/after equality),
* the `submitted_verdicts` row stays `submitted`,
* the wake stays `admitted`,
* no merge happens,
* and the replacement seat's `submit-review` — approve or reject —
  supersedes and settles.

No fence is relaxed. A RETIRED reviewer's approval still never merges;
that is what
`test_fresh_generation_submission_supersedes_the_stale_settlement`
(`tests/test_merger_turns.py:2768`) pins, and it stays green.

## What changed

1. **`merger_turns._is_settling_outcome`** — `stale_settlement` joins
   the non-settling tuple, beside `stale_submission` (its twin, found by
   `_settle_wake`'s own binding read instead of one layer down),
   `admission_race` and `coordinator_action_pending`.

2. **`merger_turns._settle_wake`** — the terminal
   `complete_admitted_wake` after `complete_review` is now conditional on
   `_is_settling_outcome`, the same judgement `_record_settled` applies
   to the verdict row one frame up. Both terminal writes now agree.

3. **`reviews.complete_review`** — the settlement-claim fence is hoisted
   ahead of `record_verdict`, for a FIRST recording only (no `reviews`
   row for this review id yet). This is the reorder the zero-write claim
   needs, and it is load-bearing, not cosmetic: without it the
   pre-fence `reviews` row is bound to the approval's pull request
   number, and a superseding `corrections_required` from the replacement
   seat binds pr_number 0 (the corrections path performs no GitHub
   discovery — `needs_external` is the approval flag,
   `merger_turns.py:3401`, `:3543`), so `record_verdict_in`
   (`reviews.py:3796-3798`) raises
   `ValueError: review id is already bound to a different candidate`.
   A replay — including an already-`merged` review being reconciled —
   still falls through to `merge_approved`, whose own fence keeps its
   exact existing scope.

4. **`reviews._stale_settlement_reason`** — the `reviewer_channels` read
   is factored out as `_stale_reviewer_binding_reason(project_key,
   thread_id, generation)` (`reviews.py:11637`, delegated to from
   `_stale_settlement_reason` `:11615`) so both the hoisted fence and the
   original one apply the identical predicate. The `EXTERNALLY_MERGED`
   exemption stays on the settlement-shaped caller. No behaviour change.

Correction rounds (INFRA-412), closing the open limit item 3 above
identifies rather than removes:

5. **`merger_turns._settle_wake`** (`:3596-3611`) — the corrections
   verdict's `pr_number` is composed from the review's OWN recorded
   number whenever discovery produced the 0 sentinel AND a `reviews` row
   already exists for this review id
   (`_recorded_review_pr_number`, `:3651`). 0 is the "no discovery
   happened" marker, never a claim about identity, so reading it as a
   different candidate was the defect. This is exactly what the shipped
   `_rework_approved_unmerged` already does (`:5146`, applied at `:5196`),
   and the identity comparison in `record_verdict_in`
   (`reviews.py:3790-3798`) is
   deliberately NOT loosened: a genuinely different issue, reviewed sha
   or branch still refuses.

6. **`merger_turns._settle_rework_in_one_transaction`** (`:3666-3793`) —
   when a surviving `reviews` row for this review id is an UNMERGED
   APPROVAL, the corrections settlement routes through
   `reviews.rework_approved_unmerged_in` (`reviews.py:3449`) instead of
   `record_verdict_in`. This is load-bearing, and was the real reason
   item 5 alone is not enough: `record_verdict_in`'s existing-row arm is
   the REPLAY arm — it assumes the recorded state is the state being
   recorded, so once the pr_number matched it returned the approval
   untouched, with `correction=None`, and the rejection settled as
   `approved` with no correction anywhere. Measured, not reasoned: the
   probe returned `('approved', 'correction packets returned to lead')`.
   The shipped transition CASes the row to `corrections_required`,
   journals `review.rework_reopened` + `review.corrections`, delivers the
   canonical correction, revokes the unmerged settlement
   (`REVOKED_FOR_REWORK`, so the fenced approval can never resume), and
   returns the writer — all on the caller's one transaction.

7. **Typed refusals on both arms** (`merger_turns.py`,
   `_settle_rework_in_one_transaction`) — ONE conversion covers both
   arms: `ValueError`/`SettlementConflict` become
   `SubmissionRejected(f"rework refused: {error}")`, the verbatim shape
   `_rework_approved_unmerged`'s own wrapper uses. No new exception
   hierarchy: `SubmissionRejected` is the family `cli.py`'s
   `submit-review` already catches (`cli.py:22813`), so the state that used to
   escape as a Python traceback in a stable retry loop now exits 1 with
   a reason. (The candidate also carried a separate rebound-review-id
   branch naming `verdict-recover` as its clearing command. The
   follow-up cleanup deleted it: production cannot reach it, no test
   covered it, and the hint was false -- `verdict-recover`'s same-scope
   arm calls the same `record_verdict_in` and refuses identically. See
   "The INFRA-423 cleanup lands in this sha" below.)

8. **`reviews.merge_approved`** (`reviews.py:5512-5542`) — the
   claim-held-elsewhere arm answers the non-settling `STALE_SETTLEMENT`,
   not a settling `deferred`, whenever the settlement's stored reviewer
   thread/generation is no longer the live ready channel. See
   "The `merging`-window limit" below for why.

No new state, no new refusal kind, no new clearing command: the escape
that already exists (the live seat submits) is simply no longer
destroyed, and it now works for a REJECTION as well as an approval.

## The (ii) decision: characterized, code unchanged

Evidence:
`tests/test_reviewer_seat_flip.py::test_a_merging_settlement_lands_while_the_new_seat_rejects`.
The seam suspends the settlement one layer deeper, inside
`ReviewService._drive_merge` (`reviews.py:6621`), so the settlement is
genuinely `merging` and genuinely exempt from the fence; the seat is
rotated there and the replacement seat submits `corrections_required`.

What actually happens, measured:

* the retired seat's merge **does not land**. `_drive_merge`'s own final
  pre-mutation revalidation sees the replaced binding and refuses, and
  `merge_approved` releases the settlement back to `recorded`
  (`reviews.py:5591-5595`). `merge_calls == []`.
* so the critique's predicted end state — merged pull request plus a
  changes-requested correction — **does not occur**, and the "re-approve
  converges through the already-merged adoption" question
  (`merger_turns.py:3571-3574`) does not arise on this path either.
* the candidate is left correctly retryable and bound to the LIVE seat:
  `submitted_verdicts` `submitted` at the new generation, wake
  `admitted`, settlement `recorded`.

Decision: **change nothing.** The exemption is load-bearing (a crashed
owner that already crossed the GitHub boundary must be able to finish
and reconcile), and the drive's own revalidation already provides the
protection the fence would have.

### The `merging`-window limit: both arms, and what each one does

The residue this slice's first pass left open, reachable only in the
`merging` window: the approval's `reviews` row was legitimately written
before any rotation, bound to the pull request. Both arms were broken by
it, in different ways, and the first correction round fixed only the
reject arm while the notes wrongly asserted the approve arm "supersedes
and settles cleanly". It did not. See "The approve arm" below.

**The reject arm.** The replacement seat could never record a
**`corrections_required`** — every attempt raised `ValueError: review id
is already bound to a different candidate` (`reviews.py:3790-3798`),
because the corrections settlement binds pr_number 0. Retrying was
stable and looped; nothing was consumed, so the candidate was never
stranded, but there was no clearing command that let that seat reject,
and the loop escaped the CLI as a traceback.

**What closed the reject arm** (items 5–7 of "What changed" above):

* the corrections verdict now binds the review's OWN `pr_number` when
  discovery produced the 0 sentinel, so the identity comparison stops
  reading "no discovery" as "different candidate";
* the settlement then routes a surviving unmerged approval through the
  shipped `rework_approved_unmerged_in` transition, which is what
  actually records the correction, revokes the approval's settlement and
  releases the wake. Without this second half the first half alone
  SILENTLY mis-settles: `record_verdict_in`'s existing-row arm is a
  replay arm and returns the untouched approval;
* and every refusal this slice converts -- the `SettlementConflict`
  and `ValueError` families raised by the settlement transition itself
  -- is now a typed `SubmissionRejected` rather than a traceback out of
  a stable retry loop. (NOT every exception the path can raise: see the
  `ProvenanceIncomplete` item in "Still open" below.) They do not each
  carry a clearing COMMAND: the claimed-window refusal needs none -- its
  text says the submission stays recorded, settles automatically once
  the in-flight claim is released (lease <= 300 s), and that re-running
  the identical `submit-review` is safe; the generic arm states its own
  disposition (`merger_turns.py:3764-3767`): nothing was written and the
  submission stays outstanding, so the seat's own next submission is the
  retry. The other refusals name the precondition that failed.

Inside the claimed window the rejection still refuses — the approval's
settlement is `merging`, so the revoke CAS correctly declines — but it
refuses TYPED, with zero settlement writes, and the driver's own next
tick releases the settlement (`_drive_merge`'s revalidation) so the very
next `submit-review` settles. That is the clearing path, and it is
automatic.

**The approve arm** (correction 6eed9164 packet 1). The Reviewer
reproduced the opposite of what this section used to claim, on the
candidate AND on the recorded base `b65c5b0e`, so the defect is
PRE-EXISTING, not a regression by this slice. A replacement seat that
**approves** the same candidate inside the window got
`('deferred', 'the exclusive merge claim is held elsewhere')`, and
`deferred` is a settling outcome: end state wake `completed`, verdict
`(settled, 7)`, `reviews` `(approved, 15, None)` — **unmerged** —
settlement `(recorded, 6)`, `merge_calls == 0`. Nothing could move it
afterwards: an identical resubmit replayed the stored `deferred`, and
`merge-settle --project` and `merge-settle --review` both answered
`stale_settlement`, and three daemon ticks changed nothing. That is the
issue Outcome inverted.

Mechanism: `complete_review`'s re-bind compare-and-set
(`reviews.py:4270-4287`) declines a settlement under a LIVE claim on
purpose, so the settlement stays bound to the retired generation; then
`merge_approved` fails to take the claim and returned a settling
`deferred`; then the claim holder's own pre-mutation revalidation
refuses and releases the settlement back to `recorded`, still stale —
with the submission already consumed.

**What closed the approve arm** (item 8 of "What changed"): the
claim-held-elsewhere arm now returns the SAME non-settling
`STALE_SETTLEMENT` the pre-mutation fence already returns
(`reviews.py:5512-5542`). Nothing is claimed, merged or rebound in that
arm either way — only the CLASSIFICATION of a refusal changes — so
neither settlement fence moves, and `_is_settling_outcome`
(`merger_turns.py:5520-5557`) already listed `stale_settlement`, so no
new kind and no new clearing command were needed. Both rows stay as
`_settle_wake` found them (verdict `submitted`, wake `admitted`), and
ONE ordinary maintenance tick — **no resubmit** — finds the settlement
now released to `recorded`, re-binds it to the live generation, and
merges exactly once. Pinned by
`tests/test_reviewer_seat_flip.py::test_an_approval_inside_the_merging_window_is_not_consumed_and_merges_once`
(`:3069`), which fails on this branch's own parent `d8fa8b81` with
`assert 'deferred' == 'stale_settlement'`.

One consequence worth stating, because the Reviewer's probe
`test_probe_412d.py` measures it: while that approval is outstanding,
the same seat submitting a REJECTION of the same candidate at the same
generation now gets the pre-existing conflicting-duplicate refusal
(`merger_turns.py:4912-4915`, covered by `tests/test_merger_turns.py`)
instead of settling. That is the right answer and not a strand: the
seat's own approval is still pending and the next tick merges it. It is
the ordinary "one outstanding submission per wake event" rule, unchanged
by this slice; before this correction the probe reached a different
answer only because the approval had already been wrongly consumed.

`MergerTurnService._maybe_rework_approved_unmerged`
(`merger_turns.py:4942-5067`) is still reachable only from
`_resolve_duplicate` — i.e. when the existing `submitted_verdicts` row
is NOT stale — and is deliberately left alone. The rotated-seat path
reuses its `reviews`-layer primitive, not its own gate.

### Still open, pre-existing and out of scope

* **(d) merged by a retired reviewer by milliseconds.** The final
  revalidation (`reviews.py:6917-6926`) re-reads the settlement from the
  store and compares its STORED thread/generation against the LIVE
  `reviewer_channels` ready row; there is no `await` between it and the
  synchronous merge mutation, so no scheduling point. A rotation that
  commits between that comparison and the GitHub call is irreducible
  without a distributed transaction across GitHub. Identical to `main`,
  unchanged by this slice.
* **The other `deferred` outcomes still settle terminally with nothing
  merged.** The window-full and aggregate/stack-member `deferred`
  outcomes remain settling, so they complete the wake with no merge.
  Pre-existing, handled downstream by
  `_maybe_rework_approved_unmerged`'s `'deferred'` arm, and NOT touched
  here — recorded only because this slice edits exactly this judgement.
  The claim-held-elsewhere `deferred` (`reviews.py:5540-5544`) is
  narrowed by item 8 above: it stays settling only while the
  settlement's stored binding IS the live ready channel, i.e. when the
  claim holder is settling this same submitter's approval.
* **A transiently not-`ready` reviewer channel is treated as stale at
  this boundary too, by design.** With no generation change (a
  reconnect, or an uncertain-channel reconciliation), item 8's arm
  classifies an ordinary in-flight merge as `stale_settlement` rather
  than `deferred`, because `_stale_reviewer_binding_reason` fails closed
  on a missing or not-ready row. Nothing is refused to an agent and
  nothing external happens: the submission is simply not consumed, and
  it self-heals on the next tick once the claim holder settles and the
  channel reads `ready` again. The identical fail-closed policy already
  governs the pre-mutation fence (`reviews.py:5491-5511`), so this makes
  the two boundaries agree rather than inventing a policy.
* **`ProvenanceIncomplete` still escapes this path as a traceback.**
  `rework_approved_unmerged_in` calls `require_implementer_provenance_in`
  (`reviews.py:3529-3534`) before the review CAS, and
  `ProvenanceIncomplete` (`role_packages.py:541`) is a `RuntimeError`, so
  it passes both `except` arms at `merger_turns.py:3741-3767` and is not
  among the types `cli.py`'s `submit-review` catches (`:22792-22815`).
  Pre-existing and identical on the shipped `_rework_approved_unmerged`
  path -- neither `merger_turns.py` nor `cli.py` mentions the type at
  all -- so converting it is deliberately left out of this slice's diff.
  It needs a partial provenance row for an already-approved candidate
  (`require_row=False` exempts a wholly absent one).
* **`reconcile_external_merge`'s own claim-held-elsewhere arm**
  (`reviews.py:9322-9328`) is deliberately left alone. That path is
  reached only once the mutation ALREADY exists on GitHub and it
  performs no merge, ever (`reviews.py:9061-9063`), so it cannot strand
  an unmerged approval the way the submit path's arm did. Copying item
  8's check there would add a second classification site for a failure
  mode that path does not have.

## Tests

* `tests/test_reviewer_seat_flip.py::test_a_fenced_settlement_leaves_the_candidate_supersedable`
  — (i). Reproduces through production entry points, asserts whole-
  database zero-write across the fenced settlement, then drives the
  escape: the replacement seat's `submit-review` supersedes and merges.
  Fails on the base with `wake == 'completed'`.
* `tests/test_reviewer_seat_flip.py::test_a_merging_settlement_lands_while_the_new_seat_rejects`
  — (ii), now a full proof rather than a characterization. In order: the
  typed, zero-settlement-write refusal inside the claimed `merging`
  window; the stale approval never merging (`merge_calls == []`) and its
  settlement released to `recorded`; then the replacement seat's very
  next ordinary `submit-review` SETTLING — `reviews` row
  `corrections_required` at pull request **15** (never the sentinel 0),
  one correction in the lead outbox, the settlement `failed` with a
  `REVOKED_FOR_REWORK` reason, wake `completed`, verdict `settled` at
  generation 7, and still `merge_calls == []`.
* `tests/test_reviewer_seat_flip.py::test_a_rejection_after_the_fence_refuses_a_genuinely_different_candidate`
  — the other half: the identity comparison is NOT relaxed. The
  surviving review row is given a genuinely different `reviewed_sha`
  (the one fabricated fact in the file, and the only way to produce that
  divergence now that the sentinel no longer does), and the same
  `submit-review` refuses typed with the settlement transaction writing
  nothing — the single changed table is `submitted_verdicts`, which is
  `submit-review`'s own pre-settlement supersession, and the row stays
  `submitted`.
* `tests/test_reviewer_seat_flip.py::test_an_approval_inside_the_merging_window_is_not_consumed_and_merges_once`
  — correction round 2, the approve arm. Inside the claimed window: the
  refusal is `stale_settlement`, `merge_calls == 0`, and the only
  changed table is `submitted_verdicts` (`submit-review`'s own
  pre-settlement supersession). After the window closes: wake still
  `admitted`, verdict still `(submitted, 7)`, settlement released to
  `(recorded, 6)`. Then ONE `cli._run_daemon` tick, with no resubmit:
  `merge_calls == 1`, wake `completed`, verdict `settled`, settlement
  `(settled, 7)`, review `merged`, zero corrections — and two further
  ticks leave `merge_calls == 1`, so it is exactly once.
* `tests/test_reviewer_seat_flip.py::test_a_rejection_of_an_already_merged_review_reports_the_truth`
  — from the INFRA-423 cleanup (`4a74a1d1`): in the merged-but-not-yet-
  settled window a rejection reaches `record_verdict_in`'s replay arm,
  and the outcome now names the recorded state instead of claiming
  "correction packets returned to lead" with zero corrections and a
  `review.returned` marker for a return that never happened.
* `_settle_blocked_inside_the_merge` gains `continue_after` (the
  settlement RESUMES instead of raising — the live-old-process shape the
  original seam could not produce) and `suspend_in="merge_drive"` (the
  suspension point moves below the claim, so the settlement is
  `merging`).
* The contradictory dead comment the critique flagged (M-1, the "the
  retired seat's merge still lands … ends merged and settled" block
  immediately contradicted by the assertions under it) is gone.

Verification (`PYTHONPATH=src … -m pytest … -q -p no:cacheprovider`),
after merging `origin/main` at `b65c5b0e` and the INFRA-423 cleanup:

```
tests/test_reviewer_seat_flip.py                  1 failed, 39 passed
tests/test_merger_turns.py                        1 failed, 217 passed
tests/test_reviews.py                             113 passed
tests/test_settlement.py                          84 passed
tests/test_merge.py                               173 passed
tests/test_included_settlement.py                 22 passed
tests/test_same_sha_retry.py                      7 passed
tests/test_stacked_candidates.py                  91 passed
tests/test_merger_session.py                      115 passed
tests/test_merger_coordinator_dependency.py       3 passed
tests/test_terminal_ownership_flow.py             12 passed
tests/test_verdicts.py                            35 passed
tests/test_review_contract.py                     16 passed
```

Both failures are pre-existing on this base, unrelated, and NOT fixed
here: `test_candidate_ready_exits_one_for_a_real_seat_handoff_failure`
and `test_issue_scoped_retry_loads_a_not_loaded_thread_before_proving_idle`
(a third known one,
`test_candidate_ready_still_refuses_a_genuine_mismatch_after_partial_settlement`,
lives outside these suites). `cli.py` is unchanged by this branch, so
`tests/test_cli.py` was not re-run in full for the correction round.
`ruff check` clean on every touched file.

## Corrections after review (6eed9164)

Reviewed sha `056b69ec`, verdict `corrections_required`, two Important
packets. Packet → change → test:

| Packet | Change | Test |
| --- | --- | --- |
| **1** — the issue Outcome is still violated when the replacement seat APPROVES inside the old settlement's `merging` window, and these notes claimed the opposite | `reviews.merge_approved`'s claim-held-elsewhere arm answers the non-settling `STALE_SETTLEMENT` when the settlement's stored binding is not the live ready channel (`src/hermes_orchestrator/reviews.py:5512-5542`); the false claims in this file are rewritten (see "The `merging`-window limit") | `tests/test_reviewer_seat_flip.py:3069` `test_an_approval_inside_the_merging_window_is_not_consumed_and_merges_once` — fails on `d8fa8b81` with `assert 'deferred' == 'stale_settlement'` |
| **2** — a refusal arm no test reaches, with a clearing hint not proven to work | the INFRA-423 cleanup is folded in (`1dbb385f`, `4a74a1d1`, `d8fa8b81`): the rebound-review-id branch and its `verdict-recover` hint are deleted, both `ValueError` arms collapse into the shipped wrapper's single `SubmissionRejected('rework refused: …')` (`merger_turns.py:3755-3767`), and the constant and its import are gone from the source | every refusal that survives on the rework path is reached: the `SettlementConflict` arm (`merger_turns.py:3743-3754`) by `tests/test_reviewer_seat_flip.py:2749` `test_a_merging_settlement_lands_while_the_new_seat_rejects`, which also proves the named automatic retry clears it; the `ValueError` arm (`:3755-3767`) by `tests/test_reviewer_seat_flip.py:2987` `test_a_rejection_after_the_fence_refuses_a_genuinely_different_candidate` |

### Packet 1: option (a), and why

The Reviewer offered (a) fix the deferral's classification, or (b) move
it to the still-open list with the reproduction. **(a) was chosen.**

* It is genuinely the same shape as the reject arm, which is the proven
  pattern: the reject arm's fix was also "this refusal must not consume
  the candidate", and `stale_settlement` was already in
  `_is_settling_outcome`'s non-settling tuple with a docstring that
  describes exactly this judgement. No new kind, no new state, no new
  clearing command, no new test seam.
* It relaxes neither settlement fence. The edited arm runs only after
  `self._settlements.claim` returned `None`, so it never claims, never
  merges and never re-binds; the pre-mutation fence above it and
  `_drive_merge`'s final revalidation are untouched, and
  `test_fresh_generation_submission_supersedes_the_stale_settlement`
  (`tests/test_merger_turns.py:2768`) still pins that a retired
  reviewer's approval never merges.
* It is bounded: one `if`, no new helper, and it is smaller than the
  reject arm's fix. Measured evidence, not reasoning — the Reviewer's
  probe `test_probe_412c.py` printed
  `('deferred', …)` / wake `completed` / verdict `(settled, 7)` /
  `merge_calls 0` before, and
  `('stale_settlement', …)` / wake `admitted` / verdict `(submitted, 7)`
  after, with ONE maintenance tick then producing `merge_calls 1`,
  settlement `(settled, 7)`, review `merged`.

### The INFRA-423 cleanup lands in this sha

Packet 2 required the stacked follow-up lane's cleanup to ship with this
candidate so one reviewed sha lands both. `origin/prep/infra-412-cleanup`
(head `d8fa8b81`) descended from `056b69ec`, so it fast-forwarded in.
Its three commits are now part of this branch and **INFRA-423 has no
separate content left to land**:

* `1dbb385f` — delete the unreachable rebound-review-id branch and its
  false `verdict-recover` hint;
* `4a74a1d1` — a rejection of an already-merged review reports the truth
  instead of claiming a return that never happened;
* `d8fa8b81` — the claimed-window refusal says the retry is automatic.

### The shipped boundary (the Linear text is now wrong)

The ticket says of the `merging`-window limit: *"Documented open limit,
no code in this issue"*. **That is no longer what this candidate
ships**, and Linear cannot be edited from this seat. The boundary as
actually shipped is:

* INFRA-412 changes code on the settlement path — roughly 120 source
  lines across `merger_turns.py` and `reviews.py` — which revoke an
  unmerged settlement for rework, return the writer lease, compose the
  corrections verdict's recorded `pr_number`, and (this correction
  round) classify the claim-held-elsewhere deferral as non-settling when
  the stored binding is stale.
* It CLOSES the `merging`-window limit on both arms: the replacement
  seat can reject (correction round 1) and can approve (correction round
  2) without the candidate being consumed.
* It also carries what was filed as INFRA-423 (see above), so that
  issue's implementation lands here.
* Still open and untouched: item (d) above (a rotation committing inside
  the irreducible window between the final revalidation and the GitHub
  call) and the window-full/aggregate `deferred` outcomes.

The lead should have the ticket text corrected to match.

## Conflicts to expect

Re-measured on this branch AFTER merging `origin/main` at `b65c5b0e`
(`git merge-tree --write-tree HEAD <branch> | grep CONFLICT`):

* **INFRA-411** — now IN `main` (`b65c5b0e`), merged into this branch.
  Nothing to expect. Its manifest-identity change
  (`expected_identity` → `stored_identity`/`identity_from_row`) touched
  `reviews.py` and `merger_turns.py` and auto-merged cleanly against
  every line this slice edits.
* **INFRA-403** (`origin/feature/infra-403`, head `08b788ba`) — exactly
  **one** conflict, and it is now in the source, not the tests:
  `CONFLICT (content): Merge conflict in
  src/hermes_orchestrator/reviews.py`. The earlier
  `tests/test_reviewer_seat_flip.py` append-versus-append collision is
  GONE: `main` now carries INFRA-397's block, so both sides share it as
  common history.

  The one conflict is a true overlap inside
  `_stale_settlement_reason`, immediately after the
  `settlement.path == EXTERNALLY_MERGED` early return. This branch
  replaced the body with a delegation to the extracted
  `_stale_reviewer_binding_reason`; 403 inserted its merge-effect
  exemption (`effect.state in ("attempted", "completed")` → `return
  None`) at exactly those lines.

  **SEMANTIC hazard for whoever merges second — this is the part that
  matters more than the textual resolution.** 403's exemption belongs on
  the SETTLEMENT-shaped caller `_stale_settlement_reason`, BEFORE it
  delegates, beside the `EXTERNALLY_MERGED` one. It must NEVER be
  resolved into the shared `_stale_reviewer_binding_reason`: that
  predicate is also what `complete_review`'s hoisted first-recording
  fence applies, and a fence for a recording that has not happened yet
  would inherit an exemption about a merge boundary that has already
  been crossed. It is inert today — no `merge:{review_id}` row can exist
  before `record_verdict` — so the mistake would be silent, and it would
  un-fence the hoist the moment 403's `_converge_orphaned_effect` starts
  journaling effects earlier. Correct resolution: keep 403's block
  inside `_stale_settlement_reason`, above the delegation; keep the
  delegation as the tail of that method; leave
  `_stale_reviewer_binding_reason` itself exempt-free.

### Corrections after critique 3 (`6d1f3f24`)

* MINOR-2 (DOC-UNTRUE) -- §7 claimed "every refusal on both arms is now
  a typed `SubmissionRejected`, so no fail-closed state on this path is
  reachable as a traceback". `ProvenanceIncomplete` is a `RuntimeError`
  (`role_packages.py:541`), so it passes both `except` arms
  (`merger_turns.py:3741-3767`) and reaches the CLI as a traceback.
  Chose the NOTES fix, not a code conversion: the shape is pre-existing
  and identical on the shipped `_rework_approved_unmerged` sibling
  (`ProvenanceIncomplete` appears in neither `merger_turns.py` nor
  `cli.py`), so converting it here would grow this lane's diff for a
  condition it did not introduce. The sentence now says "every refusal
  this slice converts", and the escape is recorded in "Still open".
* MINOR-3(a) -- citations inherited from `056b69ec` drifted when
  `1dbb385f` fast-forwarded. Every `file:line` in this file was re-read
  at its target and corrected: `reviews.py` 3805/3798-3805 -> 3790-3798,
  6905 -> 6917-6926, 6566 -> 6621, 5574-5578 -> 5591-5595, 5348 -> 5339,
  5356 -> 5385, 5500 -> 5491, 11618 -> 11637, 11596 -> 11615,
  3458 -> 3449, 4271-4285 -> 4270-4287, 9322-9332 -> 9322-9328;
  `merger_turns.py` 5363 -> 5463, 4381-4384 -> 4491-4495, 3354 -> 3356,
  5420 -> 5520, 5490 -> 5590, 3239 -> 3242, 3603-3618 -> 3596-3611,
  3652 -> 3651, 5090 -> 5146, 3697-3760 -> 3666-3793,
  4911-4915 -> 4912-4915, 5045-5095 -> 4942-5067; `cli.py:22812` ->
  `:22813`; and the test citation `:3063` -> `:3069` after this round's
  own two added assertions. The one stale citation in SOURCE, the `` :5090 `` in the
  comment at `merger_turns.py:3605`, is corrected to `:5146` as well.
* MINOR-3(b) -- the generic arm shipped `rework refused: <error>` with
  no disposition while its `SettlementConflict` sibling had one. Change:
  `; nothing was written and the submission stays outstanding`
  (`merger_turns.py:3764-3767`). No clearing command is named: the retry
  is the seat's own next `submit-review`. Test: the new assertion in
  `tests/test_reviewer_seat_flip.py:3051-3056`
  (`test_a_rejection_after_the_fence_refuses_a_genuinely_different_candidate`),
  seen failing first against the old text.
* MINOR-1 -- a transiently not-`ready` reviewer channel with no
  generation change now reclassifies an ordinary in-flight merge as
  `stale_settlement`. Recorded in "Still open" above; no code change.

## Correction 1f379b1f

Reviewed sha `278591fe`, one Critical packet: at dispatch the head no
longer merged onto `main`. The branch's merge base was `b65c5b0e`, which
predates the merges of INFRA-414 (#335), INFRA-420 (#341) and INFRA-447
(#345) — all three changed `merger_turns.py` at the release/settlement
sites this candidate edits — and `git merge 278591fe` onto `main`
answered `CONFLICT (content)` in
`src/hermes_orchestrator/merger_turns.py`.

Required change, and the only one made: merge `origin/main` into
`prep/stale-settlement-outcome` and resolve. `main` had moved past
`f1ff1875` by dispatch, so the merged commit is against the CURRENT
`origin/main` `90d4f66c` (INFRA-443 #368, INFRA-422 #365, INFRA-425
#364, INFRA-399 #363, INFRA-356 #362 and their predecessors). No source
behaviour was added, removed or retuned in this round.

### Every conflicted hunk, and how it was resolved

`git merge origin/main` produced **exactly one** textual conflict, in
`merger_turns.py`. `reviews.py` — which this candidate also edits, at
`complete_review`'s hoisted fence, `merge_approved`'s claim-held-
elsewhere arm and the extracted `_stale_reviewer_binding_reason` —
auto-merged with no conflict, because INFRA-443's large `reviews.py`
addition and INFRA-422's small one land nowhere near those three sites.
`tests/test_reviewer_seat_flip.py` is untouched by `main` since the
merge base, so it too merged clean.

**Hunk 1 (the only one) —
`MergerTurnService._is_settling_outcome`'s docstring.** An
append-versus-append collision on the same trailing line. `main`
(INFRA-420) extended the `coordinator_action_pending` paragraph's last
sentence with `` ``MERGE_WINDOW_WAITING`` ``: an approved candidate
waiting for the merge window owes a merge, so settling the row would
leave nothing for the periodic re-drive to select. This candidate
appended, at the same point, the `` ``stale_settlement`` `` paragraph
(the twin-of-`stale_submission` judgement this slice adds). Resolved by
hand, **keeping both**: `main`'s sentence stays attached to the
`coordinator_action_pending` paragraph it extends, and this candidate's
`` ``stale_settlement`` `` paragraph follows it as its own paragraph.
Neither text was reworded. The method's returned tuple was NOT part of
the conflict — git merged it automatically and it now carries all five
kinds, `"stale_submission"`, `"stale_settlement"`, `"admission_race"`,
`"coordinator_action_pending"` and `MERGE_WINDOW_WAITING`, which is
exactly both sides' intent: 420's wait and 412's fenced settlement are
both non-settling.

No file was resolved with `--ours` or `--theirs`.

### The auto-merged overlaps, re-read line by line

Three sites merged automatically where both sides had changed
`merger_turns.py` nearby. Each was re-read against `main`'s own version
(`git show origin/main:src/hermes_orchestrator/merger_turns.py`) and
against this candidate's pre-merge delta
(`git diff b65c5b0e..278591fe -- src/hermes_orchestrator/merger_turns.py`)
to confirm the merged text is both, not one:

* **`_settle_wake`'s `MergeWindowExhausted` arm (INFRA-420).** `main`
  replaced the old `release_delivered_wake(outcome="deferred")` +
  `"deferred"` outcome with the zero-write
  `_journal_window_waiting(...)` + `MERGE_WINDOW_WAITING` return.
  Present verbatim in the merged file. It returns before
  `complete_review` is ever called, so this candidate's terminal-write
  change below cannot reach it, and the two changes are independent:
  420 stops the wake from being RELEASED for a full window, 412 stops it
  from being COMPLETED for a stale settlement.
* **`_settle_wake`'s terminal write (this candidate).** `main` still has
  the unconditional `self._merger.complete_admitted_wake(...)` directly
  after `complete_review`. The merged file carries this candidate's
  version: the `TurnOutcome` is built into `settled` first, and
  `complete_admitted_wake` runs only `if self._is_settling_outcome(settled)`.
  Re-applied onto `main`'s surrounding text with no other edit.
* **INFRA-447's owner-first release.** Its `merger_turns.py` changes
  (`_owner_also_waits`, `_owner_of_the_open_pull`, `_owner_next`, and
  the publication-slot release pass around `:2137`–`:2325`) sit well
  above every line this candidate touches; they are present unchanged,
  and INFRA-414's publication walk (`merger_session.py`,
  `codex_queue.py`, `reviewer_delivery_preflight.py`) is untouched by
  this branch at all.

The check that settles it: `git diff origin/main` on the merged tree is
**the same four files, in the same shape, as `git diff b65c5b0e..278591fe`
was before the merge** — `docs/infra-412-candidate-notes.md`,
`merger_turns.py` (+154/-, the `pr_number` sentinel block,
`_recorded_review_pr_number`, the conditional wake completion, the
rework transaction's two arms and typed refusals, and the
`_is_settling_outcome` entry), `reviews.py` (+89/-, the hoisted fence,
the claim-held-elsewhere classification and the extracted binding
predicate) and `tests/test_reviewer_seat_flip.py` (+607/-). Nothing of
`main`'s is subtracted by this branch, so **the merged tree carries
INFRA-414, INFRA-420 and INFRA-447 unchanged**, and the INFRA-423
cleanup already folded into `278591fe` (`1dbb385f`, `4a74a1d1`,
`d8fa8b81`) is carried forward untouched.

### Suites on the merged head

Run one at a time, `PYTHONPATH=src … -m pytest … -q -p no:cacheprovider
--no-header`:

```
tests/test_merger_turns.py
tests/test_merger_session.py
tests/test_candidate_queue_slot.py   24 failed, 340 passed
tests/test_reviewer_seat_flip.py      1 failed,  39 passed
tests/test_cli.py                     2 failed, 763 passed
```

All five of this slice's own tests pass on the new base, unchanged:
`test_a_fenced_settlement_leaves_the_candidate_supersedable`,
`test_a_merging_settlement_lands_while_the_new_seat_rejects`,
`test_a_rejection_after_the_fence_refuses_a_genuinely_different_candidate`,
`test_an_approval_inside_the_merging_window_is_not_consumed_and_merges_once`
and `test_a_rejection_of_an_already_merged_review_reports_the_truth`.

**Every failure is pre-existing on `origin/main` itself, and none is
caused by this candidate.** The first batch was re-run on a detached
worktree at `origin/main` `90d4f66c` with no candidate code at all, and
it produced the IDENTICAL count and the IDENTICAL 24 test names:

* `tests/test_merger_turns.py::test_issue_scoped_retry_loads_a_not_loaded_thread_before_proving_idle`
  — the long-known environment-dependent failure.
* the 23 `tests/test_candidate_queue_slot.py` failures are **new on
  `main`, from INFRA-443 (#368)**, not from this branch. 443 auto-closes
  a `corrections_required` pull request so rework never holds the slot,
  and did not update this suite, whose helper
  `_occupy_with_a_corrected_candidate` asserts `open_numbers() == [501]`
  immediately after a corrections verdict. It now reads `[]`. Worth a
  separate issue against INFRA-443; nothing here can or should fix it.
* `tests/test_reviewer_seat_flip.py::test_candidate_ready_exits_one_for_a_real_seat_handoff_failure`
  and the two `tests/test_cli.py` failures
  (`test_orchestrator_workspace_ensure_reconciles_a_title_only_suffix_change`,
  `test_candidate_ready_still_refuses_a_genuine_mismatch_after_partial_settlement`)
  are the recorded known set. The third known `test_cli.py` one,
  `test_command_permit_run_sigint_reaps_wrapped_child_before_permit_frees`,
  passed this round.

`ruff check` clean on `merger_turns.py`, `reviews.py` and
`tests/test_reviewer_seat_flip.py`. No file was reformatted.
