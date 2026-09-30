# INFRA-293: fail closed on partial Candidate provenance

## The defect

`candidate_provenance` is the write-once, prospective record of what
produced a Candidate. INFRA-276's Candidate `42f74f19…` landed with
`capture_state = partial` and NULL `implementer_seat_id`,
`implementer_generation`, and `implementer_package_hash`, yet it was
admitted, woken, reviewed, approved, and merged (PR 213): provenance was
metadata everywhere and a gate nowhere.

## The gate

`role_packages.implementer_provenance_blocker_in` reads the exact
`(project_key, issue_id, candidate_sha)` row on the caller's own
connection and returns a typed `ProvenanceBlocker` when the immutable
implementer identity is incomplete:

| reason_code          | when                                                                 |
|----------------------|----------------------------------------------------------------------|
| `provenance_partial` | a row exists but any of the three implementer fields is NULL (or the generation is not a positive integer) |
| `provenance_missing` | no row at all                                                        |

The blocker names the `missing_fields`, the row's `capture_state`, and
the one supported `recovery`. Merger and cohort fields may legitimately
lag (a reviewer binding that does not exist yet) and never block on
their own. Absence of a row is **never** evidence of a safe legacy
exception (Sol correction fdcbbeb4 C01): a candidate with no captured
producing authority cannot be admitted, woken, reviewed, approved, or
merged at any boundary. Complete immutable provenance must exist before
review, publication, or merge authority is granted.

## Where it is enforced

1. **Admission** (`emission.CandidateEmitter.emit`): provenance is
   captured before the worktree lease is handed to Sol and before the
   wake. A blocked candidate is returned as
   `intake = "blocked_provenance"` with the typed `blocker`; the lease
   stays with Fable, nothing is delivered, and the partial row is
   preserved as evidence.
2. **Wake delivery** (`codex_queue.CodexQueueDelivery.deliver`): every
   delivery -- fresh or any later redelivery/recovery -- refuses with
   `reason = provenance_partial` before anything is sent.
3. **Turn-time admission** (`review_intake.CandidateAdmission.admit`,
   gate wired in `merge_flow`): a delivered wake is admitted to review
   only with complete provenance, refused with `ProvenanceRejected`
   before the durable admission compare-and-swap.
4. **Review creation, publication, approval, duplicate and rework
   routing, and reviewer-fix successors**
   (`merger_turns.MergerTurnService.submit_review` raises
   `ProvenanceSubmissionRejected` for the submitted candidate before
   duplicate/rework resolution, before successor advancement, before
   pull-request discovery, and before any write; the successor
   advancement re-proves the successor's provenance inside the
   transaction that advances the wake and its coupled lease, so a
   refused successor rolls both back; `reviews.ReviewService.
   record_verdict_in` and `rework_approved_unmerged_in` re-prove the
   gate inside their own transactions).
5. **PR publication / approval eligibility**: the approval path above
   runs before the GitHub discovery gate, so no pull request is ever
   proven eligible for a partial candidate.
6. **Merge settlement and the GitHub mutation boundary**
   (`settlement.MergeSettlements.record_in` refuses inside the review's
   transaction; `claim` re-proves inside the claiming transaction,
   returns no token, and journals `settlement.provenance_blocked`; the
   merge driver re-proves complete provenance under the claim
   immediately before the merge call, so a row first captured or found
   partial after the claim never crosses the boundary -- the review is
   blocked with the typed reason and the settlement fails without
   mutation).

Because every boundary re-reads the row inside the transaction it
settles in, a concurrent supersession or settlement cannot slip a
partial candidate through.

## Recovery

Historical rows are never mutated or backfilled. The supported recovery
is an append-only successor: submit a new Candidate from the bound
implementer seat through the ordinary `candidate submit` path, which
captures complete provenance, transfers the same worktree lease under
its existing CAS (`expected_writer_role = fable`), and lets the newer
wake supersede the partial one's obsolete unreviewed wake. No new
ownership is created and no historical Candidate changes.

## Operator read-back

- `candidate submit --json` carries `blocker` (`reason_code`,
  `missing_fields`, `capture_state`, `recovery`) and
  `intake = blocked_provenance`.
- `submit-review` prints `{"refused": "provenance_partial", "detail": …}`.
- `merge-settle` yields no claim; the `settlement.provenance_blocked`
  event carries the same typed payload.

## Capture across producing lanes

`attribution_source.LiveAttributionSource.implementer_seat` derives the
implementer identity from the one authentic producing claim for the
exact issue in the project -- a development-lane or harness-lane work
claim (`PRODUCER_CLAIM_ROLES`), never a review claim -- and its active
worker binding (Sol correction fdcbbeb4 C04). Zero, multiple, or
mismatched producing claims leave the identity unproven and admission
fails closed; no claim is ever invented and no historical row is
backfilled.

