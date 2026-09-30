# Verdict skew recovery (INFRA-267)

Canonical terms: "Merger" below is the current-code name for the canonical
Reviewer Role (Merger; Sol; Codex Merger); `sol`/`fable` name the Reviewer's
and Builder's respective worktree-lease writer roles. A settled review
verdict is the canonical Verdict; `lead_corrections` is its
`corrections_required` projection. Every CLI command, table name, and
event type below keeps its current name verbatim. See
`docs/superpowers/specs/2026-09-08-harness-canonical-contract.md` Section 3
(Roles) and Section 5 (lifecycle: Verdict).

## When to use it

A generation-2 Merger runtime that is still running the **pre-INFRA-217**
reviewer-verdict schema (the document still carries `pr_number`, envelope
and per packet) can settle a `REWORK_REQUIRED`/`corrections_required`
document while its worktree has not yet picked up the INFRA-217 schema
change. That settlement is genuine: it records `reviews.state =
'corrections_required'` and publishes a real `lead_corrections` row.

If the ACTIVE runtime (current schema) later reconciles the *same*
`submitted_verdicts` row -- e.g. on restart, or a retried
`handle_turn`/`submit_review` resume -- it re-parses the immutable stored
document through `verdicts.parse_verdict`, which now rejects the retired
`pr_number` field. That reconciliation terminally overwrites
`submitted_verdicts.result_json` with:

```json
{"kind": "verdict_invalid", "reason": "verdict document field pr_number is invalid", ...}
```

with `state = 'settled'`. Because the stored result is not
`corrections_required`, `ReviewService.reconcile_rework_lease` correctly
refuses to hand the stranded Sol-owned worktree lease back to Fable --
that method's whole authority comes from proving a settled
`corrections_required` outcome, and this one is not. The Merger's next
queued candidates also stay blocked: the ordinary atomic rework
settlement (`MergerTurnService._settle_rework_in_one_transaction`) would
have completed that same event's `wake_deliveries` row in the same
transaction as the lead_corrections insert and the lease CAS; because
that settlement never ran under the legacy runtime, the wake can be left
stranded `admitted`/`delivered`, and every later candidate queued behind
it in the same project never gets delivered.

`ReviewService.recover_skewed_correction_verdict` (CLI:
`verdict-skew-recover`) is the ONE supported, idempotent recovery for
exactly this schema-version interleaving. It performs no raw database
edits and invents no second review -- it proves the stored legacy
document differs from the current schema by nothing but the retired
`pr_number` fields, rewrites the immutable settlement record to the
shape it always should have settled as, converges the stranded wake
delivery, and then hands the lease back through the exact same CAS
`reconcile-rework-lease` already uses.

```
hermes-orchestrator verdict-skew-recover --project <project> --issue <issue> [--json]
```

## The exact proof it performs

Everything below is checked, in order, BEFORE any write. Any failure
raises with the exact single-line reason shown and leaves the database
completely untouched:

1. **A `corrections_required` review exists.** The project/issue's
   newest `reviews` row must be in state `corrections_required` (the
   same lookup `reconcile_rework_lease` uses).
   * *"issue ... has no corrections_required review to recover"*
2. **A matching `submitted_verdicts` row exists**, joined by project,
   issue, event, and `candidate_sha == reviewed_sha`.
   * *"issue ... has no submitted verdict for the corrections_required
     review at ...; refusing to recover"*
3. **The row is settled**, not still outstanding.
   * *"issue ... has a submitted verdict at ... that is not settled;
     refusing to recover"*
4. **Idempotency check**: if the stored `result_json.kind` is already
   `corrections_required`, every remaining proof is skipped (see
   [Idempotency](#idempotency) below).
5. **The result is exactly the recognized skew outcome**: `kind ==
   "verdict_invalid"` with `reason == "verdict document field pr_number
   is invalid"`. Any other `verdict_invalid` reason, or any other kind,
   refuses -- this recovery authorizes nothing else.
   * *"issue ... has a settled submitted verdict whose result is not a
     verdict_invalid outcome; refusing to recover"*
   * *"issue ... has a settled verdict_invalid outcome for a different
     reason (...); refusing to recover"*
6. **Identity: the ready reviewer channel matches.** The project's
   `reviewer_channels` row in state `ready` must carry the exact
   `thread_id`/`generation` the verdict was submitted against.
   * *"issue ... has a submitted verdict whose reviewed thread/
     generation no longer match the ready reviewer channel; refusing to
     recover"*
7. **The worktree lease is Sol-owned at exactly the reviewed sha** --
   the issue's one live lease must have `writer_role == "sol"` and
   `submitted_candidate_sha == reviewed_sha`. A lease already `fable`
   at a different sha, or `sol` at a different sha, refuses identically
   (an operator-diagnosed mismatch, never waved through).
   * *"worktree lease ... is not sol-owned at the reviewed sha ...
     (...); refusing to recover"*
8. **The document proof.** The stored `submitted_verdicts.verdict_json`
   must be valid JSON, and stripping exactly the `pr_number` key from
   the envelope and from every packet must leave a document that
   `verdicts.parse_verdict` accepts, bound to
   `VerdictBinding(repository=<project github_repo>, branch=<review
   branch>, reviewed_sha=<reviewed sha>)`, parsing as
   `corrections_required`. A document that differs from the current
   schema by anything else at all -- a missing `pr_number` to strip, an
   extra or renamed field, a changed value that breaks the strict
   schema -- refuses.
   * *"issue ... has a submitted verdict document that is not valid
     JSON; refusing to recover"*
   * *"issue ... has a submitted verdict document that does not differ
     from the current schema by the retired pr_number field alone;
     refusing to recover"*
9. **The packets exactly match the published correction.** The
   stripped packets must equal, field-for-field and in order (after
   stripping `pr_number` from both sides), the packets already
   published in the newest `lead_corrections` row for this exact
   issue/reviewed sha. Any mismatch -- an extra packet, a reordered
   one, so much as one changed evidence string -- refuses.
   * *"issue ... has no published lead_corrections packets at ...;
     refusing to recover"*
   * *"issue ... has a submitted verdict whose packets do not match the
     published lead_corrections packets at ...; refusing to recover"*
10. **The wake delivery is in a recoverable state.** The event's
    `wake_deliveries` row must be `admitted`, `delivered`, or already
    `completed`. Anything else (including no row at all) refuses.
    * *"issue ... has a wake delivery for event ... in an unexpected
      state (...); refusing to recover"*

Only once every one of those has passed does the recovery write
anything.

## What it writes

All inside **one** `self._database.transaction()` (`BEGIN IMMEDIATE`):

* `submitted_verdicts.result_json` is rewritten to the ordinary
  corrections_required result shape (the same shape
  `MergerTurnService._outcome_to_json` produces for a fresh rework
  settlement), with the real `review_id`.
* Exactly one `submitted_verdict.skew_repaired` event is appended,
  carrying `project_key`, `issue_id`, `event_id`, `reviewed_sha`,
  `removed_fields: ["pr_number"]` with counts, the previous (invalid)
  result, and the `lead_corrections` `correction_id` it was proven
  against.
* The event's `wake_deliveries` row is converged from
  `admitted`/`delivered` to `completed` (a no-op when already
  `completed`), with exactly one `wake_delivery.reconciled_complete`
  event carrying `reason: "verdict_skew_recovered"`.

Only **after** that transaction commits does the recovery hand the
worktree lease back, by calling the existing
`ReviewService.reconcile_rework_lease` -- so the transfer runs through
the identical compare-and-swap and journals `worktree.writer_transferred`
exactly as an ordinary rework settlement does. `recover_skewed_correction_
verdict` never duplicates that CAS itself.

`parse_verdict`, `reconcile_rework_lease`, and the ordinary settlement
path (`MergerTurnService._settle_rework_in_one_transaction`,
`ReviewService.record_verdict_in`) are all unchanged by this recovery --
it is a one-time repair of an immutable record's stale shape, not a new
review or a new verdict.

## Idempotency

A second invocation, once the result already reads
`corrections_required`, is a pure no-op: `{"status":
"already_recovered"}`, zero additional writes, no new event. (If the
lease handback itself had not completed yet -- for example a crash
between the first call's transaction commit and its own post-commit
`reconcile_rework_lease` call -- a repeat invocation converges that
handback through the same `reconcile_rework_lease` path before
returning, rather than leaving it stuck; this still appends no
`submitted_verdict.skew_repaired` event, since the verdict repair itself
already happened.)

## Related

* `rework-lease-reconcile` (`ReviewService.reconcile_rework_lease`) --
  the narrower, unconditional repair this recovery reuses for the
  actual lease handback. Use it directly whenever the settled result is
  already `corrections_required` and only the lease is stranded; use
  `verdict-skew-recover` only for the specific verdict_invalid
  `pr_number` skew this document describes.
