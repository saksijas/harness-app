# INFRA-249 (Part B): reopening an approved-but-unmerged candidate for rework

## The live recurrence (2026-09-09, PR2)

Candidate `7206c66d` was durably approved and its PR opened; GitHub
Checks then failed before any merge attempt. The Reviewer produced a
strict correction packet, but `submit-review` refused it as
"a conflicting verdict submission already exists for this wake event":
the wake's `submitted_verdicts` row was already `settled` approved, the
review `approved` with no `merge_sha`, and the settlement `recorded`.
`candidate-withdraw` refuses reviewed candidates, `verdict-skew-recover`
does not apply, and `merge-settle` would have resumed the known-red
approval without consulting CI.

## The transition

`submit-review` is the one entry point. When the prior submission for
the exact wake event is durably `settled` with the approved outcome and
the candidate never merged, a `corrections_required` document for the
same project, issue, and candidate sha routes into the approved-unmerged
rework transition instead of the conflict refusal
(`MergerTurnService._maybe_rework_approved_unmerged`).

Every refusal is proven before the first write and leaves every table
byte-identical:

- the review must still be `approved` with a NULL `merge_sha`;
- no merge effect may exist: the settlement must be the unclaimed,
  unmerged `recorded` row, no `merge:<review_id>` effect may be journaled
  in any state (a `pending` row can carry a live claim that crosses the
  boundary a moment later), and the pull request must not be merged;
- when a pull request was bound, its live head must still be the exact
  candidate sha (Fable pushing a new head first is drift, refused);
- a merely `submitted` prior row, a different candidate, or a different
  issue stays on the ordinary conflict path.

One transaction (`ReviewService.rework_approved_unmerged_in` plus the
turn service's own writes on the same connection) then: re-proves the
merge-effect journal is absent, CASes the review to
`corrections_required` with `review.rework_reopened` (naming the failed
check) and `review.corrections`, delivers the correction once, revokes
the settlement to `failed` with a `revoked_for_rework:` reason that
`claim` and `reopen_failed` refuse forever, returns the exact Sol-owned
lease to Fable at that sha, journals the return-pending intent, settles
the `submitted_verdicts` row in place with the corrections outcome, and
completes the old wake. Notification, the durable return to the lead,
and the next-candidate release run only after commit. An identical
resubmission replays the recorded outcome with no writes; a crash inside
the transaction leaves nothing behind and the retry succeeds once.

## Regressions

`tests/test_merger_turns.py` covers the rework after approval, the old
approval never resuming, idempotent replay, the PR-head/failed-check/
retry race with a distinct successor that gets a fresh review and merges
green, the crash-and-retry path, every merge-effect refusal (claimed
settlement, merged review, pending effect claimed and unclaimed, and an
effect journaled between the precheck and the transaction), identity
drift, and the merely-submitted prior row. `tests/test_settlement.py`
covers `revoke_unmerged_in` and the permanent refusal in `reopen_failed`;
`tests/test_cli.py` covers `--failed-check`.
