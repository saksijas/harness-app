# INFRA-445 candidate notes

Per-slice implementation notes. The diagnosis
(`docs/infra-445-diagnosis.md`) is the investigation record and stays
untouched; corrections to it are recorded here.

## Slice D (exclude): `aggregate-pr exclude`

### What shipped

The clearing command the aggregate lifecycle was missing (diagnosis §9.1
item 7; acceptance bullets 4 and 5). A member of an integration-authority
aggregate -- one that conflicts, one that turned the combined CI run red,
or the leftover `stack_state='pending'` mirror of an approval that was
already retired -- now has a supported way out that leaves every other
member in place.

| File | Change |
| --- | --- |
| `aggregate_exclusion.py` (new) | `AggregateExcluder.exclude`, the composition; `ExclusionResult` |
| `merge.py` | `AggregateExclusionRefused`; `ExclusionPlan`; new `AggregatePrCoordinator` methods `exclusion_plan`, `_refuse_unexcludable`, `exclude_in`, `rejournal_exclusion_in`, `_is_exclusion_intent`, `_prove_remaining_ledger`, `_reconcile_exclusion_in`; one early-return branch in `reconcile` |
| `merge.py` `redesignate_founder` | one early dispatch: an `'integration'` row goes to the new `_redesignate_integration_in` / `_reopen_integration_in` (`'finalizing' -> 'accepting'`, ledger kept, head unmoved); `_land_effect_refusal` |
| `merger_turns.py` `_rework_approved_unmerged` | a pending stack member is accepted (no aggregate-head compare); a stacked member is refused, naming `exclude` |
| `aggregate_integration.py` | `'excluded'` members are not "already stacked"; `exclusion_unpushed` holds `integrate` |
| `cli.py` | the `aggregate-pr exclude` parser and its own dispatch block; `reconcile` exits 1 on `exclusion_unpushed` |
| `docs/operations/candidate-queue.md` | two clearing-table rows |

Not touched: `finalize`, `land`, `_prove_landing`,
`_settle_aggregate_stack`, `settle_stacked_members`, the CI ledger,
`prepare`, `stack`, `_record_member_in`, `_prove_cumulative`.

### A finalized integration designation (coordinator addition, diagnosis §9.1 item 8)

Slice C added `finalize` and `land` for integration authority, which left
no way back from `'finalizing'` -- so after a `merge_blocked` land or a
red combined run on the finalized head, `exclude` could not run. The
reversal is the EXISTING `redesignate_founder` `'finalizing' ->
'accepting'` recovery, given an integration branch rather than a new
verb:

- `aggregate-pr redesignate --candidate <tracked head>` on an
  `'integration'` row dispatches to `_redesignate_integration_in`: every
  founder-state clause is skipped (there is no founder), the member
  ledger is kept untouched, the head does not move (a `--candidate` other
  than the tracked head refuses `AggregatePrHeadDrift` -- only
  `integrate`/`exclude` move the owned branch), `finalized_head_sha` is
  cleared, `revision` +1, `designation_revision` unchanged, one
  `aggregate_pr.reopened` event. An `'accepting'` row at that head is a
  replay no-op;
- `aggregate-pr exclude` on a `'finalizing'` integration row performs the
  same reversal (`_reopen_integration_in`) INSIDE its own exclusion
  transaction, so any refusal after it rolls the reversal back too and
  the zero-write guarantee holds. `revision` therefore moves twice for
  that exclusion (reopen, then the recorded rebuild);
- the reversal refuses, zero-write, when the land effect
  `merge:aggregate:<project>:<pr>:<designation_revision>` is journalled
  in ANY state (a merge was initiated and may cross the boundary --
  converge with `aggregate-pr land` / `hermes reconcile`), when an intent
  is pending, and when the live pull request is not open at exactly the
  tracked branch and head. `exclusion_plan` checks the land effect up
  front so a refused reopen costs no rebuild. `finalize` and `land` are
  untouched.

### Correction to the brief: `prepare` does not change

The brief (and diagnosis §9.2 row "Prepare") has `_prove_cumulative`
evaluate the remaining ledger for integration authority. It does not need
to, and changing it would widen `prepare` for no case that exists. The
rebuild is journalled as the designation's own publication intent
(prior head = the tracked head, head = the rebuilt head) and recorded by
`reconcile`, so the one place a head that DROPS the prior head is ever
accepted is `_reconcile_exclusion_in`, which proves the remaining-ledger
rule there (`_prove_remaining_ledger`: the seed and every `'stacked'`
member are ancestors, no `'excluded'` member is). Every later `prepare`
has the rebuilt head as its prior head, so the ordinary "prior head is
an ancestor" rule already holds. `prepare`, `stack` and
`_record_member_in` are byte-identical, and founder behaviour is
untouched by construction -- with one intended exception, the founder
pending-member rework recorded under critique m1 below.

A second, smaller correction: the diagnosis's review contract calls the
revision advance "designation revision". It is `revision` (the CAS
token) that advances, once, when the rebuilt head is recorded;
`designation_revision` must NOT move, because every other member's
admission binding is keyed on it (`_bound_member_review`).

### Review contract

Per `docs/review-contract.md` §1.

**`aggregate-pr exclude` (`aggregate_exclusion.AggregateExcluder.exclude`)**

- *Entry point.* `cli.py` `aggregate-pr exclude` dispatch ->
  `AggregateExcluder.exclude`, composed with the real
  `ReviewService` (`flow.reviews`) and the lead outbox. Every test
  drives `cli.main([...])`.
- *State change, in order.*
  1. read-only: shape proof (`get`: the live designation, this
     `--pr`), founder refusal -- both BEFORE `reconcile`, which can
     write;
  2. `reconcile(project)` -- the existing idempotent pass, which also
     completes an interrupted exclusion (below);
  3. read-only: `exclusion_plan` (one pinned snapshot: every state
     refusal), the INFRA-249 rework pre-flight (settlement `recorded`
     and unclaimed, no merge effect journalled);
  4. no durable write: for a `'stacked'` member, the rebuilt combined
     head -- detached scratch worktree at the seed, `git merge --no-ff`
     of each remaining `'stacked'` member's exact sha in stack order,
     then a proof that no excluded sha is an ancestor;
  5. ONE transaction: `exclude_in` (designation CAS on state /
     `designation_revision` / `revision` / tracked head / no intent;
     member row `'stacked' -> 'excluded'`; `reviews.stack_state ->
     NULL` from exactly the value read; the rebuild journalled as the
     pending intent; the `aggregate_pr.member_excluded` receipt under a
     deterministic event id) plus, for an `approved` review,
     `ReviewService.rework_approved_unmerged_in` (review
     `corrections_required`, `review.rework_reopened` with
     `failed_check = "aggregate-pr exclude #N"`, `review.corrections`,
     the `lead_corrections` row, the settlement revoked `failed` with
     `revoked_for_rework:<correction_id>`, the writer lease returned,
     `review.return_pending`);
  6. post-commit: outbox notify; the leased force-push of the rebuilt
     head (`--force-with-lease=refs/heads/integration/...:<tracked>`);
     `reconcile` again, which proves the remaining ledger and records
     `head_sha` with `revision + 1`; then the journalled return to the
     lead (queue back to `in_development`; a failure there is reported,
     never raised, because `reconcile_pending_returns` replays it).
  A pending (never integrated) member takes steps 1-3 and 5 only: no
  rebuild, no push, the designation row untouched.
- *Identity and revision checks.* `expected_revision` against
  `revision`; the member belongs to this pull request at this
  `designation_revision` (a ledger row, or a review with
  `stack_state='pending'`, matching `aggregate_pr_number` and
  `aggregate_revision`); no merge; the remote tip equal to the tracked
  head before the rebuild and again as the push lease; the rebuilt head
  checked against the remaining ledger both before the transaction and
  again when it is recorded.
- *Retry and recovery.*
  - identical replay: the receipt exists, no intent is pending -> no-op
    (`already_excluded`), whatever the revision now is;
  - crash between the transaction and the push: the intent is pending
    with the remote at the prior head. `reconcile` reports
    `exclusion_unpushed` and deliberately does NOT clear it -- a cleared
    intent would leave a tracked head containing an excluded member with
    nothing to say so, and `finalize` could authorize it. Pending, it
    fences `prepare`, `integrate` and `finalize`. Re-running `exclude`
    rebuilds the same content, re-points the intent at that commit
    (`rejournal_exclusion_in`), pushes, and records it (`republished`);
    no second correction, no second receipt;
  - crash after the push, before the record: the next `reconcile` (the
    opening pass of any `exclude` or `integrate`, or `aggregate-pr
    reconcile`) records it as `exclusion_completed`.
- *Refusal behavior.* All typed, all before step 5, zero writes and
  nothing pushed: `AggregateExclusionRefused` for founder authority
  (names `aggregate-pr release` and the normal correction), a
  non-member, an `integrated` or `superseded` member, a merged review, a
  claimed settlement or journalled merge effect, a remaining member that
  does not merge on the seed without it, and a remaining member that
  carries the excluded sha in its own history (both name that member and
  say to exclude it too); `AggregatePrRevisionStale`;
  `AggregatePrNotDesignated` for a settling or closed designation (a `finalizing` one is reopened first);
  `AggregateIntegrationHold` for `head_drift`/`unavailable` or an
  environmental git failure; `AggregateLeaseLost` for a moved branch.
  The one refusal after the transaction is a lost push lease, which
  leaves the recoverable pending state above and says to re-run.

**`aggregate-pr reconcile` (exclusion intent)** -- one early branch: an
intent whose candidate has an `'excluded'` ledger row resolves through
`_reconcile_exclusion_in` (`exclusion_completed` / `exclusion_unpushed`
/ `head_drift`). Conclusive, because `prepare` refuses a candidate with
any non-superseded ledger row. Every other intent takes the unchanged
path.

**`submit-review` rework of a stack member (`MergerTurnService._rework_approved_unmerged`)**
-- a member's bound pull request is the aggregate, whose head is never
the member's sha, so the own-head compare is skipped for a pending member
(the merged check still reads the aggregate). A `'stacked'` member is
refused with zero writes and pointed at `aggregate-pr exclude`, so the
ledger and the review never disagree about a member inside the head
(diagnosis §3.1d).

#### Applicable cases

| Case | Covered | Where (`tests/test_aggregate_exclude.py` unless noted) |
| --- | --- | --- |
| Normal success | yes | `test_excluding_the_middle_member_rebuilds_the_head_and_returns_a_correction` (open + three integrated; seed and the other two ancestors, the excluded sha not; `revision` 4 -> 5, `designation_revision` 1; ledger, mirror, correction, revoked settlement, queue return, receipt); `test_excluding_a_pending_member_rebuilds_nothing`; `test_a_superseded_review_with_a_leftover_pending_mirror_is_excludable` |
| Duplicate or replay | yes | `test_replaying_the_identical_exclude_is_a_no_op` (whole-table snapshot incl. events, remote unchanged) |
| Stale input | yes | `test_a_stale_revision_and_a_non_member_refuse_with_zero_writes`; founder refusal |
| Interrupted external action | yes | `test_a_crash_between_the_transaction_and_the_push_converges_on_rerun` (also: reconcile exits 1 `exclusion_unpushed`, integrate holds); `test_a_crash_after_the_push_is_recorded_by_the_next_run` |
| Competing mutation | partly | the designation and ledger writes are CASes and the push is leased; `integrate` racing a pending rebuild is refused (crash test). A concurrent second `exclude` loses on the receipt's unique event id -- not staged |
| Follow-on lifecycle transition | yes | the first test integrates a fourth member on the rebuilt head afterwards; `test_excluding_from_a_finalized_designation_reopens_it_then_finalizes_again` (finalize -> exclude -> `'accepting'`, member excluded, head rebuilt -> `finalize` succeeds on the rebuilt head, through slice C's real `finalize`) |

Plus: `test_redesignate_returns_a_finalized_integration_designation_to_accepting`
(and refuses a candidate that is not the tracked head),
`test_a_journalled_land_effect_blocks_the_reopen_with_zero_writes`,
`test_exclude_refuses_a_founder_designation_with_zero_writes`,
`test_a_remaining_member_carrying_the_excluded_one_refuses_with_zero_writes`,
`test_a_remaining_member_that_no_longer_merges_refuses_naming_it`, and in
`tests/test_merger_turns.py`
`test_rework_of_a_pending_stack_member_ignores_the_aggregate_head` and
`test_rework_of_a_stacked_member_refuses_and_names_exclude`.

#### Cases deliberately not tested

- **A real merge conflict during the rebuild.** Members that branch from
  the base cannot start conflicting when one is REMOVED -- a three-way
  merge onto a head with fewer changes only loses hunks. The realistic
  "no longer composes" case is a member built on the excluded one, which
  is tested for real; the pure-conflict path is tested with the
  conflict injected at `WorktreeGit.merge_no_ff`.
- **Members seeded through the full admission path.** Member reviews and
  settlements are inserted exactly as `record_verdict_in` /
  `MergeSettlements.record_in` write them (the settlement through the
  real `record_in`), as slices A and B do; the admission path itself is
  unchanged and covered in `tests/test_merger_turns.py`. The two
  `test_merger_turns.py` tests re-bind a real staged approval as a member
  by updating the three binding columns.
- **A `'settling'` designation.** Refused: it already landed, and only
  member settlement (`merge-settle`) is owed.

### Caveats

1. **Slice C must respect the pending exclusion intent.** It does today
   for free: `finalize` counts a pending intent in
   `_nonterminal_obligations`. Any new `_integration_authority_refusal`
   must keep calling it.
2. **`aggregate-pr status`** (§9.3) is not in this slice. This branch
   merges `prep/infra-445-slice-c` (8e77681f) so the finalize round-trip
   is tested against the real `finalize`; the only conflicts were the two
   docs, resolved by keeping both slices' sections and rows.
3. **An admitted-but-unreviewed stack wake** is also a bound obligation
   (`_nonterminal_obligations`), and `exclude` does not clear it: it has
   no review to rework. `candidate-withdraw` is its clearing command.
4. **`needs_rework` is decided by the review's state.** A superseded or
   already-reworked member gets no second correction; only its mirror and
   ledger are cleared.
5. **No authority check**, like every other `aggregate-pr` verb
   (diagnosis §9.6 question 5); `exclude` force-pushes the
   Reviewer-owned branch and sends a correction.

### Critique (453ff477) disposition

The pre-submission critique of slices A + C + D
(`artifacts/agent-orchestration/infra445-critique-acd-453ff477.md`),
folded in after merging `origin/main` (INFRA-403 feb8f195, INFRA-431).
The critic's probes are now regression tests in
`tests/test_aggregate_land.py` (the "critique of 453ff477" block) and
`tests/test_aggregate_exclude.py`.

| id | disposition |
| --- | --- |
| B1 | Applied. `_land_in_flight_in` (merge.py, replacing `_land_effect_refusal`) refuses a reopen only on a `'merging'` gate intent (M1), an `'attempted'` or `'completed'` land effect, or a live claim. A released or expired `'pending'` row is provably unsent (`mark_attempted` precedes the PUT), so `_reopen_integration_in` deletes it in the reopen transaction with INFRA-403's `MergeEffectJournal.discard_unlanded_in`; the effect id and the canonical-candidate owner are freed and the next `land` at the rebuilt head claims afresh. An expired `'attempted'` row whose pull request is closed unmerged is discarded by the same rule (INFRA-403: GitHub can never merge that head). The `aggregate_pr.reopened` event names the discarded row. Test: `test_a_github_405_at_land_is_cleared_by_exclude_and_the_rebuilt_head_lands` (a double that runs claim -> attempted -> release -> `MergeBlocked`, as `GitHubClient.merge` does for a 405 with a message); before, exclude/redesignate/release all refused for ever (probe log 1). |
| B2 | Applied. In `land_aggregate`, when the effect is not completed and the live pull request is merged at exactly the finalized head on the bound branch (both already proven by the head/branch checks), `_complete_observed_land` completes the row with INFRA-403's `complete_observed_in` plus a `merge_effect.resolved` event in one transaction; the existing completed-effect replay then sends nothing and continues to receipt, ledger and settlement. Attempted, not merged: the existing path calls `merge_approved`, whose `MergeEffectJournal.claim` is INFRA-403's reclaim rule (a live lease is `MergeInFlight`; an expired one re-sends the same exact-head merge). Merged with no merge commit reported yet refuses `merge_commit_pending` (rerun). `merge_outcome_unknown` now names `aggregate-pr land`, not the read-only `hermes reconcile`. Test: `test_a_merge_whose_answer_was_lost_after_github_merged_converges_on_rerun` -- before, land/reconcile/land all refused (probe log 6); now the second land closes the designation, both reviews merged, one merge call. |
| M1 | Applied. The gate intent is the fence: `land` supersedes its own consumed intent on `MergeBlocked`/`MergeRaceLost` (`AggregateMergeGate.supersede_unmerged`, a CAS on the exact `'merging'` row; `prove` revives the same id), and `_land_in_flight_in` refuses while this designation revision has a `'merging'` intent, naming `aggregate-pr land`. Both sides are `BEGIN IMMEDIATE` transactions: an exclude that commits first moves `revision`, so `consume` loses; a `consume` that commits first is seen by the exclude. Test: `test_exclude_refuses_while_land_is_in_flight_then_works[merged/blocked]` -- before, the raced land merged ENG-3's code while ENG-3 was excluded (probe log 3). Residual, not closed: a project that configures NO gate obligation has no intent (`prove` returns `None`), so the window between land's pre-checks and the effect claim is unfenced there (the land fixtures configure `ci`, so they always have an intent). |
| M2 | Applied as lead decision option (b). `_reopen_integration_in` accepts a pull request closed unmerged (no head check: it cannot merge); `exclude` reads the pull request (`AggregatePrCoordinator.integration_pull_closed`) and, when it is closed, records the exclusion with no rebuild and no push. `land`'s `pull_not_open` message and the docs row name exclude-every-member, `release`, `open`. Second route closed: `release` now runs the obligations check and the retirement as ONE compare-and-set transaction BEFORE the close, so a racing `integrate` finds no live designation; a failed close after the retirement is a typed refusal and rerunning `release` closes the pull request of a retired, unlanded integration row (this replaces slice A's "a failed close is zero-write" contract, whose test was rewritten as `test_a_failed_close_after_the_retirement_converges_on_rerun`). Tests: `test_a_closed_integration_pull_clears_with_exclude_of_every_member_then_release`, `test_release_retires_the_designation_before_it_closes_the_pull`. Before: land/release/exclude/redesignate/open all refused (probe log 5). |
| m1 | Kept, as an intended founder behaviour change: `MergerTurnService._rework_approved_unmerged` now accepts a `'pending'` stack member of either authority. Under a founder aggregate that member was previously refused ("PR head moved", the head compare ran against the aggregate head) and had no rework route at all; the leftover pending mirror on the reworked review is not an obligation (`_nonterminal_obligations` counts only `state='approved'`). |
| m2 | Applied as the replay. `_reconcile_exclusion_in`'s `head_drift` names the exclude replay; `AggregateExcluder` treats `head_drift` as its own to clear when THIS candidate's exclusion rebuild is pending (`_owes_rebuild`), and `_rebuild` leases the push on the live remote tip instead of refusing. The critique's "when it is not ledger-valid" qualifier is dropped: the pending exclusion intent fences `prepare`/`integrate`/`finalize`/`release`, so no Harness writer produced that tip, and republishing the ledger-proven rebuild is right either way. Test: `test_a_foreign_push_over_a_pending_exclusion_is_cleared_by_the_replay`. |
| m3 | Applied. `ExclusionPlan.reopens` is true only for a `'stacked'` member of a `'finalizing'` designation; the land-in-flight pre-flight is likewise limited to a stacked member. Test: `test_excluding_a_pending_member_leaves_a_finalized_designation_finalized`. |
| T1 | Applied: both impossible-state branches in `_refuse_unexcludable` deleted. |
| T2 | Applied: `landing_unrecorded` deleted; a `'settling'` row settles from its `landed_merge_sha`. |
| T3 | Left, as recommended (keeps the founder refusal zero-write before `reconcile`). |
| N1 | Applied: the `merge_blocked`, `pull_not_open` and `merge_outcome_unknown` rows of `docs/operations/candidate-queue.md` rewritten; `reconciliation_required` split into its own (still Operator) row; rows added for the pending-exclusion `head_drift` replay and the retired-but-unclosed `release`. |
| N2 | Left: `aggregate-pr status` is a follow-up issue. |
| N3 | Applied: `origin/main` merged first (clean); `OriginGitHub` in `tests/test_aggregate_land.py` gained the `merge_error` attribute INFRA-403's `JournalledGitHub` now reads. |

Prompts: `prompts/claude-merger.md` and `prompts/codex-merger.md` name
`exclude` and `redesignate` (flags, effect, the land-in-flight refusal,
the closed-pull-request sequence) inside the existing integration-authority
paragraph; the paragraph count is unchanged (the known
`test_prompt_is_one_operational_paragraph` failure stays at 5 == 3).

## Slice C: `finalize` + `aggregate-pr land` under integration authority

### What shipped

The founder-less merge. An `'integration'` designation (slice A's
`aggregate-pr open`) whose members were stacked by `aggregate-pr
integrate` (slice B) can now be finalized and landed, so two or more
approved members land under ONE GitHub merge and one exact-head CI run,
each settling through its own review.

| File | Change |
| --- | --- |
| `merge.py` `AggregatePrCoordinator.finalize` | one dispatch at the authority fence: `'integration'` -> `_integration_authority_refusal`, `'founder'` -> `_founding_authority_refusal` (unchanged); an integration refusal raises plain `AggregatePrNotFinalized` instead of the misnamed `AggregateFounderUnapproved` |
| `merge.py` `AggregatePrCoordinator._integration_authority_refusal` (new static method, placed directly after `_founding_authority_refusal`) | at least one `'stacked'` member; every stacked member's review `approved` with `merge_sha IS NULL`. One `SELECT`, zero writes |
| `reviews.py` `ReviewService.land_aggregate` (new), `_aggregate_row`, `_land_outcome`; module-level `aggregate_land_effect_id`, `AggregateLandRefused`, `AggregateLandOutcome` | the verb's body, composed only of existing pieces (below) |
| `reviews.py` `ReviewService.reconcile_stacked_candidates` | an integration row with a recorded `landed_merge_sha` is settled on the production cadence instead of being skipped for having no founder |
| `cli.py` | `aggregate-pr land` parser (after `finalize`'s) and dispatch block (before `integrate`'s); the `finalize` printer's `CustodyTarget` branch |
| `prompts/claude-merger.md`, `prompts/codex-merger.md` | one run of sentences inside the existing aggregate paragraph (no new paragraph): `open` -> approvals -> `integrate` each -> `finalize` -> `land` |
| `docs/operations/candidate-queue.md` | nine clear-a-stuck-state rows for `finalize`/`land` refusals and interruptions |
| `tests/test_aggregate_land.py` (new) | 12 tests through `cli.main` |

For merging with the `exclude` slice: in `merge.py` only `finalize` (the
authority dispatch, the refusal-class choice and one docstring paragraph)
and the new `_integration_authority_refusal` are touched; in `cli.py`
only the new `land` parser block, the new `land` dispatch block and the
`finalize` dispatch block. No shared except tuple was edited
(`AggregateLandRefused` subclasses `AggregatePrConflict`).

### Corrections to the diagnosis and the brief

1. **`_prove_landing`, `_settle_aggregate_stack` and
   `settle_stacked_members` needed no change.** Diagnosis §9.2 asks for
   them to become "callable without a founding review id". None of the
   three takes or reads one: they are keyed by `(project_key, pr_number,
   merge_sha, combined head)` already. The only founder-keyed gates on
   the settlement path were `_maybe_settle_stack` (reached only from a
   founder's own merge -- left alone, it is the founder path) and
   `reconcile_stacked_candidates`, which skipped every row with a NULL
   `founding_review_id`. That loop is the one thing extended.
2. **The CI ledger "ownership change" is not an identity change.**
   `ci_merge_ledger` has no owner column. Its identity is `(project_key,
   merge_sha)` plus `(repository, pr_number, integration_branch,
   candidate_sha, candidate_branch)`, and for a founder those are
   already the DESIGNATION's: `_drive_merge` passes `reviewed_sha =
   merge_target_sha` (the combined head) and `branch = record.branch`
   (the aggregate branch) into `IntegrationMerge.merge_approved`, whose
   `ProvenMerge` is what `record_merge` stores. So an integration row is
   byte-identical in shape to a founder's; "owned by the designation"
   means only that `land_aggregate`, not a founder's `_settle_proven`,
   calls `record_merge` / `resolve_pre_merge_gated`. `ci_window.py` is
   untouched and founder behaviour cannot change.
3. **`land` lives on `ReviewService`, not `AggregatePrCoordinator`.**
   The gate (`_merge_gate`), the merge (`_merge`), the journal
   (`_merge_journal`), the window (`_window`) and the settlement
   (`_settle_aggregate_stack`) are all `ReviewService` collaborators,
   and `merge.py` cannot import `reviews.py` (it is the other way round).
   A coordinator method would have had to re-compose every one of them --
   the parallel path the brief forbids. The CLI already holds
   `flow.reviews`.

### The ledger-ownership design, and the decision it leaves

One `ci_merge_ledger` row per landed combined head, keyed `(project_key,
merge_sha)`, carrying `pr_number` = the aggregate pull request,
`candidate_branch` = the integration branch and `candidate_sha` = the
finalized combined head. Written once by `land_aggregate` after the
GitHub merge; `record_merge` is idempotent by exact identity, so a replay
writes nothing. When the exact-head gate proved CI before the merge, the
row is resolved in the same call (`resolve_pre_merge_gated`, zero
CircleCI calls), exactly as a founder's gated merge. Members never get a
row of their own; each member review carries the shared `merge_sha`, as
it does under a founder.

*Operator decision (recommendation: accept as is).* No review row has
`reviewed_sha` equal to the ledger's `candidate_sha` -- but that was
already true for every founder aggregate with a stacked member (the
founder's `reviewed_sha` is the founding candidate, not the combined
head), so no reader can depend on it. The alternative -- a column naming
the designation (`designation_revision`) on the ledger row -- would make
the ownership explicit at the cost of a migration on a shared table every
merge writes. Recommended: no column; the identity already is the
designation's (pull request + branch + combined head), and
`github_merge_effects` names it exactly via the effect id.

### Review contract

Per `docs/review-contract.md` §1.

**`aggregate-pr finalize` (`merge.AggregatePrCoordinator.finalize`), integration dispatch**

- *Entry point.* `cli.py` `aggregate-pr finalize` -> `finalize`.
- *State change.* Unchanged: `'accepting'` -> `'finalizing'`,
  `finalized_head_sha` = tracked head, `revision + 1`, one CAS.
- *Identity and revision checks.* Every existing clause (live row, pr
  number, state, revision CAS, `_nonterminal_obligations`, live head ==
  tracked head) runs unchanged, in the same order, in the same
  transaction; only the authority clause is dispatched on
  `authority_kind`. For `'integration'`: at least one stacked member and
  every stacked member's review approved and unmerged. The founder
  clauses are not evaluated for it.
- *Retry and recovery.* Unchanged.
- *Refusal behavior.* `AggregatePrNotFinalized`, zero writes, naming
  `aggregate-pr integrate` / `aggregate-pr release` (empty ledger) or
  `aggregate-pr exclude` (a retired approval).

**`aggregate-pr land` (`reviews.ReviewService.land_aggregate`)**

- *Entry point.* `cli.py` `aggregate-pr land --project P --pr N
  --expected-revision REV` -> `asyncio.run(flow.reviews.land_aggregate(...))`.
- *State change, in order.*
  1. reads only: the designation row, the effect journal row for
     `merge:aggregate:<project>:<pr>:<designation_revision>`, and (when
     that effect is not completed) the live pull request;
  2. the exact-head gate, unchanged: `prove` (external CI/preview read;
     records evidence and binds an intent in one transaction, or refuses
     with a rollback) then `consume` (`'observed'` -> `'merging'`);
  3. ONE GitHub merge through `IntegrationMerge.merge_approved` ->
     `GitHubClient.merge(expected_head_sha = finalized head,
     expected_head_ref = integration branch, merge_method='squash')`,
     journalled claim -> attempted -> completed by `MergeEffectJournal`;
  4. `record_receipt` on the intent (`'landed'`, merge sha);
  5. one `ci_merge_ledger` row, resolved when gated;
  6. `_settle_aggregate_stack`: landing proof (`combined_head_reachable`
     or `combined_tree_equivalent`) -> `'settling'` with
     `landed_merge_sha` / `landed_combined_head_sha` / `landed_relation`;
     then `settle_stacked_members`: per member, one transaction with its
     review `merged`, its `review.settled` receipt, its membership row
     and `stack_state` `'integrated'`; then its settlement
     `merged`/`settled` and its own post-merge Linear projection
     (`linear:<issue>:after-merge:<review_id>`); then closure to
     `'closed'` only with no residue and no unresolved obligation.
- *Identity and revision checks.* Live row at this `pr_number`;
  `authority_kind='integration'`; `state='finalizing'`;
  `expected_revision == revision`; `finalized_head_sha == head_sha`;
  live pull request open, unmerged, `head_ref` = integration branch,
  `base_ref` = integration branch of the project, `head_sha` = finalized
  head; `_integration_authority_refusal` re-proven; window capacity; the
  gate's own CAS on revision / designation revision / head; GitHub's
  `expected_head_sha`; every member's `stacked_head_sha` proven against
  the landed combined head.
- *Retry and recovery.* The effect row is the idempotency key.
  - completed effect, row still `'finalizing'` (crash after the GitHub
    merge): no pull-request read, no gate; `merge_approved` returns the
    journalled sha with no transport call; the receipt binds to the live
    `'merging'` intent; ledger and settlement proceed;
  - row `'settling'` (crash during the fan-out, or an obligation still
    unresolved): settlement re-driven from `landed_merge_sha` (or the
    completed effect); `reconcile_stacked_candidates` does the same on
    the production cadence with no command;
  - row `'closed'` with a landing: `already_landed`, no writes;
  - the exact finalized head merged OUTSIDE `land` (no effect row):
    proven with `prove_landed`, journalled with `record_external`, and
    settled -- `_settle_aggregate_stack` puts a landing no gate authorized
    through the existing postmerge verification first.
- *Refusal behavior.* All typed; every one decided before the gate is
  zero-write. `AggregatePrNotDesignated`, `AggregatePrConflict`,
  `AggregatePrNotFinalized`, `AggregatePrRevisionStale`,
  `AggregatePrHeadDrift`, and `AggregateLandRefused` with `code` in
  `founder_authority`, `member_unapproved`, `window_full`,
  `pull_not_open`, `github_unavailable`, `gate_<code>` (zero-write: the
  gate rolls back), `merge_blocked` (GitHub refused before any journal
  claim; nothing merged), `merge_outcome_unknown` /
  `reconciliation_required` / `landing_unrecorded` (the journal fences a
  second send; `hermes reconcile`). Each message names the next command;
  the clearing table in `docs/operations/candidate-queue.md` lists them.

#### Applicable cases

| Case | Covered | Where (`tests/test_aggregate_land.py`) |
| --- | --- | --- |
| Normal success | yes | `test_two_approved_members_land_under_one_merge_and_settle_individually`: open -> two members admitted by the real intake gate and approved through `record_verdict` -> `integrate` x2 -> `finalize` -> `land`; one merge at the exact head under the designation's effect id; a real squash on origin; both reviews `merged` with their own receipt, `merge.proven` event and Linear effect id; one ledger row owned by the designation, `resolved`; designation `closed` |
| Duplicate or replay | yes | same test: a second `land` is `already_landed` with every table byte-identical and still one merge |
| Stale input | yes | `test_land_refuses_a_stale_revision_with_zero_writes`; `test_land_refuses_an_accepting_designation_with_zero_writes`; `test_finalize_refuses_a_stacked_member_whose_approval_was_retired` |
| Interrupted external action | yes | `test_a_crash_after_the_github_merge_converges_on_rerun_with_one_merge`; `test_a_crash_after_the_landing_proof_is_resumed_from_settling[land|cadence]` |
| Competing mutation | partly | `test_a_merge_made_outside_land_is_adopted_and_verified_after_landing` (someone else merged the exact head). Two concurrent `land` calls are not staged: the journal's single claim and the gate's consume CAS are each pinned in their own suites |
| Follow-on lifecycle transition | yes | closure only after every member integrated; the refused-then-retried paths (CI pending then green; unmergeable then mergeable) land on the next identical call |

Plus: `test_finalize_refuses_integration_authority_with_no_stacked_member`,
`test_land_refuses_a_founder_designation`,
`test_a_github_merge_refusal_is_typed_and_names_the_next_command`, and
`test_finalize_prints_a_ci_repair_custody_target_instead_of_a_traceback`.
The founder path's own finalize/merge/settle coverage
(`tests/test_stacked_candidates.py`, `tests/test_merge.py`,
`tests/test_reviews.py`) is green and unmodified.

#### Cases deliberately not tested

- **`merge_outcome_unknown`** (a transport failure after the attempt
  fence). The journal's fence is `GitHubClient`'s own behaviour and is
  pinned in its suite; `land` only maps it to a typed refusal.
- **A red postmerge verification on an adopted outside merge.** The
  verification and the repair custody it opens are the founder's existing
  `_verify_unauthorized_landing`, reached unchanged; only the green path
  is exercised here.
- **The `CustodyTarget` printer against a real repair row.** The test
  stubs `finalize`'s return value; `finalize`'s repair dispatch itself is
  covered in `tests/test_stacked_candidates.py`.

### Caveats

1. **The gate writes before the GitHub call.** A `merge_blocked` refusal
   leaves the gate's intent `'merging'` (and its evidence) -- the
   founder's gate behaves identically. The retry re-derives the same
   intent id and consumes it again, so it is harmless and is exercised
   by the unmergeable-then-mergeable test; it is not "zero writes" in
   the strict sense and is recorded rather than hidden.
2. **After `finalize` there is no way back to `'accepting'` for an
   integration designation yet.** `merge_blocked` / `gate_failing` name
   `aggregate-pr exclude` and `integrate`, both of which need
   `'accepting'`; the return is `redesignate`'s integration branch
   (diagnosis §9.1 item 8), owned by slice D. Until it lands, a finalized
   integration designation whose combined head goes red can only wait
   for the check to be fixed upstream or be released after the members
   are excluded -- which also needs slice D.
3. **Members' implementer provenance is not re-proven at the merge
   boundary.** The founder path re-proves only the founder's; members
   were never re-proven there either. `land` keeps that exact behaviour.
4. **No authority check on `land`** (diagnosis §9.6 question 5), as for
   every `aggregate-pr` verb; it merges to the integration branch, the
   widest effect of any of them. Recorded, not closed here.
5. **`test_merger_prompt.py::test_prompt_is_one_operational_paragraph`**
   still fails `5 == 3`, byte-identically before and after: the prompt
   text was added inside the existing aggregate paragraph, not as a new
   one.

## Slice D (reviews.py half): stack_state mirror

### What shipped

Two SQL readers narrowed, one dead field deleted. No migration, no new
command, no compensating write anywhere.

| File | Change |
| --- | --- |
| `merge.py` `AggregatePrCoordinator._nonterminal_obligations` | the `stack_state='pending'` residue count gains `AND state = 'approved'` |
| `reviews.py` `ReviewService._settle_aggregate_stack` | the identical term in the closure residue gains `AND state = 'approved'` |
| `merge.py` `StackMember`, `_member_row_to_model`, `_record_member_in`; `cli.py` `aggregate-pr stack` | `needs_renewed_review` removed from the model, the row mapper, the INSERT column list and the JSON echo |

### Which fix, and why

The brief offered three: (a) never write `stack_state='pending'` for a
non-approved verdict, (b) clear the mirror on supersede, (c) make the
residue/blocking readers filter on `reviews.state`. **(c)**, for one
reason that is not a preference:

> `merge.py` `_bound_member_review` is the ONLY writer that can advance
> `stack_state='pending'` to `'stacked'`, and it refuses anything that is
> not `state='approved' AND merge_sha IS NULL`. A non-approved row
> carrying the mirror is therefore an obligation that **no command can
> ever discharge** — a permanent fail-closed state, not an obligation.
> The counter and the advancer have to agree on what a live member is;
> they did not, and that disagreement *was* the defect.

(b) is the fix the diagnosis proposed (§9.1 item 9), and it is the wrong
shape here: an approved member's mirror is left behind by **three**
distinct state writers —

- `reviews.py` `record_verdict_in`'s supersede
  (`UPDATE reviews SET state = 'superseded' … WHERE issue_id = ? AND
  state IN ('approved','corrections_required','blocked')`),
- `reviews.py` `rework_approved_unmerged_in`
  (`UPDATE reviews SET state = 'corrections_required' … WHERE review_id
  = ? AND state = 'approved' AND merge_sha IS NULL`), reachable for a
  member because a member's approval settles `deferred`, which
  `merger_turns._maybe_rework_approved_unmerged` accepts,
- `reviews.py` `reject_from_qa` / `graph_same_scope`'s `qa_rejected`
  transition (only from `'merged'`, so excluded by `merge_sha IS NULL`
  today, but it is a fourth place the rule would have to be repeated),

— so (b) means the same compensating clear written at three-plus sites
plus eternal vigilance at every future one. (c) is one rule, stated
twice because the residue is spelled twice, and it holds for state
transitions that do not exist yet. It also deletes the counting of rows
rather than adding a write, which is the operator's preference order.

(a) was rejected as **unnecessary and not inert**: see the diagnosis
correction below — no production caller can present a stack binding with
a non-approved verdict, so there is no write to delete; and making the
mirror NULL for a member would widen `merge.py` `_founding_review_id`'s
candidate set (`stack_state IS NULL AND … state IN ('approved',
'corrections_required','blocked','reconciliation_required')`) and flip
`reviews.py` `_aggregate_settlement_fence` from "member" to
`AGGREGATE_NON_MEMBER` for those rows. Behaviour change with no benefit.

### Correction to the diagnosis: §3.1(a) is wrong

> **(a) `'pending'` is written for a `corrections_required` verdict too,
> not only for an approval.** … So the FIRST member the Reviewer sends
> corrections to already lands a `stack_state='pending'` row

This does not happen through any production entry point, and
`test_a_corrections_verdict_binds_no_stack_membership_at_all` pins it.

`reviews.record_verdict_in` does compute `stack_state = None if binding
is None else "pending"` for either verdict — but `binding` is
`admitted.stack_binding`, and INFRA-212 admits a corrections candidate
with the external half of admission switched off:

- `merger_turns._settle_wake`: `needs_external = document.verdict ==
  "approved"`, passed as `external_gates=needs_external` to
  `CandidateAdmission.admit` (and to `validate_only` in `submit_review`);
- `review_intake._run_checks`: `if not external_gates: return snapshot,
  manifest, channel, drift, None` — the fifth element is the binding.

A `StackAdmissionBinding` is produced only by the external half, so a
corrections verdict is never bound to an aggregate, writes no
`aggregate_pr_number` and no mirror, and is no obligation. The live
distribution agrees: `select state, stack_state, count(*) from reviews
group by 1,2` on the production database returns **no `corrections_required`
row with any `stack_state`** (18 with `stack_state NULL`), and no
`'pending'` row at all.

The consequence for §8.2 is narrower than stated: a designation is *not*
stranded by the first corrections verdict. It is stranded by the first
**rework of an approved member** — §3.1(b), which is real, reachable and
now fixed. The rest of §8.2 (the missing combined-head step, and the
founder-less authority problem) is unaffected.

### Existing rows: no operator command is needed

The narrowing is a reader change, so every already-written row converges
the moment the code ships — nothing has to be cleared, replayed or
repaired, and no idempotent step was added to `work-graph reconcile`,
`merge-reconcile` or `aggregate-pr reconcile`. Both end-to-end tests
assert the leaked rows are **byte-identical** before and after the exits
that used to refuse.

Read-only check of the live database at implementation time:

```
$ sqlite3 -readonly -json ~/.local/share/hermes-orchestrator/state.db \
    "select state, stack_state, count(*) from reviews group by 1,2"
corrections_required  NULL         18
externally_integrated NULL          1
merged                NULL        119
merged                'integrated'  3
qa_rejected           NULL         17
superseded            NULL        306
```

No row anywhere carries `stack_state='pending'`, so there is nothing to
converge on this host either way. The fix is for the next designation,
not for a row that exists.

### `needs_renewed_review`: deleted (the reads), not wired

The diagnosis (§3.1c) says it is dead and asks for it to be wired or
dropped, on the ground that "a column that lies is worse than one that is
absent". It does not lie — it is a **constant**, and it could not be
anything else:

`_record_member_in` classifies an incorporation `'rewritten'` **iff**
`intent_renewed_review_id` is not NULL (`_classify_incorporation`:
`if renewed_review_id is None: raise StackMemberRejected(… a rewritten
incorporation requires --renewed-review …)`), and it re-proves that
renewed review through `_bound_member_review` — approved, unmerged,
stack-pending — **before** the member row is inserted. The renewal has
therefore already happened by the time a member row exists, so there is
no state in which "needs a renewed review" could truthfully be `1`, and
nothing for a flag to trigger. The migration comment
(`0110_stacked_candidates.sql:105-107`) describes a design the
`--renewed-review` argument replaced.

So the dead **reads** are deleted: the `StackMember.needs_renewed_review`
field, its row mapping, the literal `0` in the INSERT column list, the
`aggregate-pr stack` JSON key, and the `tests/test_merge.py` pin. The
physical column keeps its `NOT NULL DEFAULT 0` and is left for the table
rebuild that slice A already needs: widening
`aggregate_stack_members.state` to accept `'excluded'` is a CHECK change,
which SQLite cannot do in place, so that migration must rebuild the table
anyway and can simply omit the column. Dropping it here instead would
mean its own migration (colliding with slice A's, which must then
renumber) plus edits to explicit INSERTs in six test files that other
slices own — churn with no behavioural gain.

### Review contract

Per `docs/review-contract.md` §1, for each changed operation.

**`aggregate-pr finalize` (`merge.AggregatePrCoordinator.finalize`)**

- *Entry point.* `cli.py` `aggregate-pr finalize` dispatch → `finalize`;
  driven in test through the real `AggregatePrCoordinator` composed over
  a real migrated `Database`, a real git checkout and the real GitHub
  port double.
- *State change.* Unchanged: one `aggregate_pull_requests` UPDATE to
  `state='finalizing'` with `finalized_head_sha`, plus its event. The
  changed code is read-only (`_nonterminal_obligations`), so this slice
  adds no write and removes none.
- *Identity and revision checks.* Unchanged — `expected_revision`, the
  live PR head, the founding review's id/sha/branch/repository. The
  residue read is now keyed on `(project_key, aggregate_pr_number,
  stack_state='pending', state='approved', merge_sha IS NULL)` — the
  exact tuple `_bound_member_review` requires, so the fence and the one
  writer that can clear it name the same rows.
- *Retry and recovery.* Replay of a committed finalization stays a no-op
  (`test_finalize_ignores_a_non_approved_stack_pending_mirror` finalizes
  twice and asserts the review rows are byte-identical after both).
  Recovery for the state this slice removes is the point: it previously
  had none.
- *Refusal behavior.* `AggregatePrNotFinalized`, message text now
  "N approved review(s) are bound to pull request #P with
  stack_state='pending' and have not been stacked". Zero writes on
  refusal, asserted over the whole `reviews` table and the whole
  aggregate row.

**`aggregate-pr release` (`merge.AggregatePrCoordinator.release`)**

- *Entry point.* `cli.py` `aggregate-pr release` dispatch → `release`.
- *State change.* Unchanged: `state='closed'`, `designation_revision`
  advanced, the PR closed through the GitHub port, one event.
- *Identity and revision checks.* Same narrowed residue read, with
  `include_stacked=True` — the `aggregate_stack_members.state='stacked'`
  term and the admitted-wake term are untouched.
- *Retry and recovery.* Unchanged.
- *Refusal behavior.* `AggregatePrConflict`, zero writes, asserted over
  the whole `reviews` table.

**`ReviewService._settle_aggregate_stack` (aggregate closure)**

- *Entry point.* Not a command: the founding merge's own fan-out, reached
  from `merge-settle` / daemon startup / every intake boundary through
  `resume_settlements` → `_drive_merge` → `_prove_landing` →
  `_settle_aggregate_stack`. Tested through
  `_every_recovery_entry(flow)`, which runs all three production resume
  entries back to back.
- *State change.* Unchanged: the members' `stack_state='integrated'`
  fan-out and, when the residue is zero, the designation's
  `'settling' → 'closed'` transition.
- *Identity and revision checks.* The same narrowed term, re-read inside
  the closing transaction after the member settlements, alongside the
  unresolved-CI re-read.
- *Retry and recovery.* Replay-safe: the extended end-to-end test runs
  every recovery entry a second time after closure and asserts exactly
  one GitHub merge call and a still-`'closed'` designation.
- *Refusal behavior.* Not a refusal — the row stays `'settling'`, durable
  and recoverable. That is precisely the state a reworked member used to
  pin for ever; without the fix the same test observes
  `'settling' != 'closed'`.

**`aggregate-pr stack` (`_record_member_in`) — `needs_renewed_review`**

- *Entry point.* `cli.py` `aggregate-pr stack` → `AggregatePrCoordinator.stack`.
- *State change.* One fewer column named in the `aggregate_stack_members`
  INSERT; the column's `DEFAULT 0` supplies the identical stored value,
  so the written row is byte-identical.
- *Identity, retry, refusal.* Unchanged in every respect.

#### Applicable cases

| Case | Covered | Where |
| --- | --- | --- |
| Normal success | yes | `test_a_reworked_member_never_blocks_the_finalization_it_left_behind` (approved → corrections_required → reworked → approved → stacked → finalized → merged → closed, through the real emitter, admission gate, `submit_review` turn, `aggregate-pr prepare`/`stack`/`finalize` and all three recovery entries) |
| Duplicate or replay | yes | second `finalize` in `test_finalize_ignores_a_non_approved_stack_pending_mirror`; second `_every_recovery_entry` sweep at the end of the e2e test |
| Stale input | n/a for this change | the narrowed clause is not an identity compare; `expected_revision` / binding-revision staleness is unchanged and already covered by the existing suite |
| Interrupted external action | n/a for this change | no external call and no write was added or removed; the push/stack crash window is `aggregate-pr reconcile`'s, untouched here |
| Competing mutation | n/a for this change | both readers are `SELECT count(*)` inside the caller's own transaction; no compare-and-set was added |
| Follow-on lifecycle transition | yes | the e2e test carries the same designation through finalize → founding merge → member fan-out → closure, with the leaked rows present at every step, and asserts each leftover is byte-identical afterwards |

#### Cases deliberately not tested

- A `corrections_required` review carrying a mirror **through a
  production entry point**: unreachable, and the reason is pinned by
  `test_a_corrections_verdict_binds_no_stack_membership_at_all` instead.
  The unit parametrization constructs the row directly, so the reader is
  an allow-list (`state = 'approved'`) rather than a deny-list.
- A `qa_rejected` member with `merge_sha IS NULL`: not reachable, since
  every `qa_rejected` transition requires `state='merged'`. It is kept in
  the unit parametrization only to pin the allow-list shape, at the cost
  of one string.

### Out of scope, deliberately

`aggregate-pr exclude`, `aggregate-pr status`, the rework path accepting
a stack member, slices A/B/C, and the two pre-existing CLI defects in
diagnosis §9.2 (`finalize`'s `CustodyTarget` attribute error and
`reconcile`'s missing `pr_number`). None is touched here.

### Caveats

1. `stack_state` remains a mirror that can disagree with `reviews.state`
   after a rework. Nothing reads it in that state any more, but
   `aggregate-pr status` (diagnosis §9.3) must render it as "the mirror
   of the last approval", not as current membership, and
   `aggregate-pr exclude` must accept a `state='superseded'` row as input
   exactly as §9.1 item 7 says.
2. `reviews.stack_state` still has no CHECK constraint and still no
   writer sets it back to NULL. That is unchanged by this slice and stays
   correct under it, because no reader treats a stale value as live.
3. The rule is spelled twice, in `merge.py` and `reviews.py`. They must
   stay identical; a comment in each names the other.

## Slice B: `aggregate-pr integrate`

### What shipped

The one lifecycle step that had no command. Diagnosis §4: building and
pushing the combined head was prose in `prompts/claude-merger.md`
("Only after prepare succeeds do you push that combined head yourself"),
performed by the Reviewer's own hand; §7 records the search that found
no production code anywhere in this repository that creates a merge
commit, moves a ref, or pushes to an aggregate branch.

This is the **founder shape** only, per operator decision ef1e4d75
option 1 (batched landing first). No migration, no `authority_kind`, no
Reviewer-owned integration branch: the aggregate's branch stays the
founding candidate's own branch exactly as `designate` binds it today,
and `pr2-reboot`'s path is untouched.

| File | Change |
| --- | --- |
| `src/hermes_orchestrator/aggregate_integration.py` (new) | `AggregateIntegrator.integrate`, the composition; four typed refusals, all subclasses of `AggregatePrConflict` |
| `git.py` `WorktreeGit` | `merge_no_ff`, `push_with_lease`; `GitMergeConflict` / `GitPushRefused` |
| `merge.py` `AggregatePrCoordinator` | `member_review` + `BoundMemberReview`: a read-only projection that delegates to the existing `_bound_member_review` |
| `cli.py` | the `aggregate-pr integrate` parser and dispatch; `aggregate-pr reconcile --pr` (a pre-existing defect, below) |
| `prompts/claude-merger.md`, `prompts/codex-merger.md` | the hand-push paragraph replaced by the command |
| `docs/operations/candidate-queue.md` | three rows in the clear-a-stuck-state table |

### The composition, and what is NOT changed

`integrate` owns no SQL statement of its own. Every durable write in it
is one `prepare` or `stack` already made, through those exact services,
unmodified:

```
shape proof (get)  ->  reconcile  ->  already-a-member?  ->  revision CAS
  ->  member_review  ->  fetch + ls-remote + is-ancestor (read-only git)
  ->  git merge --no-ff in a detached scratch worktree
  ->  prepare (UNCHANGED)  ->  git push --force-with-lease
  ->  stack (UNCHANGED)
```

Three ordering decisions are load-bearing:

1. **The shape proof runs before `reconcile`.** `reconcile(project,
   pr_number=N)` dispatches onto a live `ci_repair_custody` row when `N`
   names one, and that dispatch **writes** (it can complete an
   interrupted repair publication). Proving `N` is this project's own
   `'accepting'` aggregate first means a wrong `--pr` is refused before
   `reconcile` is handed it. Having proven it, `integrate` then calls
   `reconcile(project)` with no `pr_number` -- the exact prior
   behaviour, and provably the aggregate body.
2. **`reconcile` runs before the revision CAS.** It can complete an
   interrupted publication, which advances `revision` and records a
   member. Checking the revision first would refuse the very replay that
   is supposed to converge.
3. **The already-a-member check runs before the revision CAS.** An
   identical replay necessarily carries the revision the first call
   consumed, so a stale-revision refusal would be the wrong answer for
   the one case the brief requires to be a no-op.

`--no-ff` is not a style choice. Everything downstream proves membership
by ancestry -- `_prove_cumulative` (`merge.py`), `_classify_incorporation`
and `settle_stacked_members` (`reviews.py`) all ask whether the member's
own reviewed SHA is reachable from the landed combined head. A
fast-forward would make the member's SHA *be* the head; a squash or a
cherry-pick would leave it no ancestor at all, so every incorporation
would classify `'rewritten'` and demand a renewed review.
(`GitVerifier.apply_to_tree` is the wrong primitive for the same reason:
it yields a tree, not a commit.)

The scratch worktree is **detached**, not a new branch. `git worktree
add -b` would leave a local branch that `git worktree remove` does not
delete, so cleanup would need a branch-delete primitive that does not
exist; a detached worktree needs none, and the Reviewer never checks out
a Builder's branch. Removal runs in a `finally` on every path.

### Review contract

Per `docs/review-contract.md` §1.

**`aggregate-pr integrate` (`aggregate_integration.AggregateIntegrator.integrate`)**

- *Entry point.* `cli.py` `aggregate-pr integrate` dispatch ->
  `AggregateIntegrator.integrate`. Every test drives
  `cli.main([... "aggregate-pr", "integrate", ...])`.
- *State change.* Exactly what `prepare` and `stack` already journal,
  plus one remote effect. `prepare`: `intent_state='pending'` with the
  prior head, intended head, candidate and review. `stack`: one
  `aggregate_stack_members` row (`state='stacked'`,
  `incorporation_kind='ancestor'`, next `position`), the
  `reviews.stack_state='stacked'` mirror, and the designation's
  `head_sha` + `revision = revision + 1` with the intent cleared -- all
  in one transaction. `designation_revision` does **not** move; only
  `revision` does. The remote effect is one leased push of the
  aggregate's branch. No other row anywhere is written.
- *Identity and revision checks.* The designation is the project's live
  `'accepting'` row at exactly this `pr_number`; `expected_revision`
  against `revision` (pre-flight here, authoritative inside `prepare`);
  the member's admission binding -- approved, unmerged,
  `stack_state='pending'`, bound to this pull request at this
  `designation_revision` -- through the one existing spelling,
  `_bound_member_review`; the aggregate branch's real remote tip
  (`git ls-remote`) equal to the tracked head; the member's exact
  reviewed SHA reachable from its own remote branch; and the push's
  `--force-with-lease=refs/heads/<branch>:<tracked head>`. `prepare`
  additionally re-proves the full live pull-request identity and the
  cumulative ancestry; `stack` re-probes the live head.
- *Retry and recovery.* `reconcile` runs first, always, so an
  interrupted run converges on the next identical invocation: a landed
  push with no `stack` completes as `intent_completed` and the call
  returns `already_stacked`; a prepared-but-unpushed intent clears as
  `intent_cleared` and the call proceeds normally. An identical replay
  of a completed integration is a no-op returning the recorded member,
  with nothing pushed. `reconcile` reporting `unavailable`, or
  `exclusion_unpushed` / `head_drift` for a pending exclusion
  rebuild (slice D), is a typed hold, never a guess; an
  incorporation intent whose live head is neither of its two is
  superseded by `reconcile` itself and never held.
- *Refusal behavior.* Every refusal is typed and subclasses
  `AggregatePrConflict`, so the CLI's existing except tuple needed no
  entry and `error_type` still names each one exactly. Every refusal
  that can happen before `prepare` does: a conflicting member, an
  unfetchable reviewed SHA, a moved branch, a non-member review and a
  stale revision are all refused with **zero** writes, nothing pushed,
  and the scratch worktree removed. The one refusal after `prepare` (a
  lost push lease, a real race) runs `reconcile` before raising, which
  clears the intent it journalled, and the message names `aggregate-pr
  redesignate`.
- *Reviewer correction: a branch moved between `prepare` and the push.*
  Before, the leased push failed, `reconcile` reported `head_drift` (live
  head neither the intended nor the prior head) and left the intent
  pending, and `prepare`, `redesignate` and `integrate` all refused a
  pending intent, so the refusal named a command that could not clear
  it. `reconcile` now supersedes that intent (`intent_superseded`,
  exit 0): the journalled push is leased against the prior head, so once
  the live head is neither it can never land -- the same fact as the
  never-pushed `intent_cleared` case, cleared by the same statement with
  the tracked head and revision unchanged. `reconcile` was chosen over a
  lease-lost branch in `integrate` because it is the single writer every
  caller (integrate, the CLI, the recovery cadence) already runs, and it
  is a deleted check, not a new one. What remains -- a tracked head that
  differs from the live branch -- is cleared by `aggregate-pr
  redesignate` for the live head, which every lease-lost refusal now
  names; the pre-flight lease-lost refusal no longer names `reconcile`,
  which never cleared it. The CI-repair custody reconcile keeps
  `head_drift` unchanged (out of this packet).
- *Follow-up: a push that landed and was then built on.* `stack` sees a
  third head, so `integrate` now supersedes the intent through
  `reconcile` and refuses naming `redesignate`, exactly as for a lost
  lease. After the redesignate the member's reviewed commit is already
  in the tracked head, and `integrate` used to refuse "already contained
  ... which aggregate-pr reconcile resolves", which it did not. It now
  records that membership at the tracked head (`already_contained`,
  nothing pushed) through the unchanged `prepare`/`stack` proofs; the
  only service change is that `stack` tests "live head == intent head"
  before "live head == prior head", which matters only when the two are
  equal. Chosen over marking members inside `reconcile` because it
  deletes a refusal and adds no new writer: `reconcile` would need its
  own git ancestry probe and member-recording path.

#### Applicable cases

| Case | Covered | Where (`tests/test_aggregate_integrate.py`) |
| --- | --- | --- |
| Normal success | yes | `test_integrate_builds_pushes_and_stacks_one_member` (real push, member SHA a true ancestor, both parents asserted, whole-row member and mirror compare, revision +1, worktree gone); `test_two_members_land_on_one_combined_head` (the ticket's outcome: both members under one head) |
| Duplicate or replay | yes | `test_replaying_the_identical_command_is_a_no_op` (whole-table snapshot identical, nothing pushed) |
| Stale input | yes | `test_a_stale_revision_refuses`; `test_a_review_that_is_not_a_bound_member_refuses` (an ordinary and a founding approval) |
| Interrupted external action | yes | `test_a_crash_between_push_and_stack_converges_on_the_next_integrate` (pushed, not recorded -> the next run completes it, no second push, no second merge commit); `test_a_crash_before_the_push_leaves_the_intent_and_reconcile_clears_it` |
| Competing mutation | yes | `test_a_moved_branch_refuses_the_lease_and_names_reconcile` (a real force-push onto the aggregate's branch; refused before any pull-request read) |
| Follow-on lifecycle transition | partly | `test_two_members_land_on_one_combined_head` carries the designation through two publications. `finalize` and the founding merge are unchanged by this slice and stay covered by `tests/test_stacked_candidates.py` |

Plus the content refusal the ticket's acceptance bullet 4 asks about:
`test_a_conflicting_member_refuses_before_prepare_with_zero_writes`
(a real add/add conflict; whole-table snapshot identical, branch
unmoved, and the clean member integrates immediately afterwards).

#### Cases deliberately not tested

- **A `'rewritten'` (conflict-resolved) incorporation.** `integrate`
  does not build one and takes no `--renewed-review`: by construction
  its `--no-ff` merge always leaves the member an ancestor, so
  `_classify_incorporation` always answers `'ancestor'`. The rewritten
  path stays exactly where it was, `prepare` + a hand push + `stack`,
  and the prompt now says so explicitly. Its coverage is unchanged in
  `tests/test_merge.py` / `tests/test_stacked_candidates.py`.
- **A ci-repair custody target.** `integrate` refuses any `--pr` that is
  not the aggregate designation, which excludes it by construction
  (`CiRepairCustody.begin` refuses a corrective PR that is the
  aggregate), so there is no repair-specific branch to test.
  `test_integrate_refuses_a_pull_request_that_is_not_the_designation`
  pins the refusal.
- **A non-founder shape.** There is no other shape yet. The owned
  branch and its founder-less authority are diagnosis §9.1 items 2, 5
  and 6 (slices A and C).
- **A GitHub read that disagrees with the pushed ref.** The double reads
  the bare origin's real ref rather than holding a head of its own, so
  the disagreement cannot be staged here. `stack`'s three-way live-head
  probe (`AggregatePrPushUnlanded` / `AggregatePrHeadDrift`) is already
  pinned directly in `tests/test_stacked_candidates.py`.

### Pre-existing CLI defects (diagnosis §9.2)

Both were found while mapping and neither is caused by this change.

- **`reconcile` never received `pr_number` -- fixed.** INFRA-364 wired
  `AggregatePrCoordinator.reconcile` to dispatch onto a live
  `ci_repair_custody` row, but the CLI called `coordinator.reconcile(
  args.project)` and the parser had no `--pr`, so `merge.py`'s repair
  branch was unreachable from the command line. One optional argument
  and one call-site keyword; every existing invocation keeps its exact
  prior behaviour (`pr_number=None`).
- **`finalize`'s `CustodyTarget` attribute error -- NOT fixed, noted.**
  `aggregate-pr finalize` against a live `ci_repair_custody` pull
  request returns a `CustodyTarget` (`kind`, `table`, `row`,
  `designation_revision`, `pr_number`) whose attributes the CLI's
  printer does not have (it reads `project_key`, `state`,
  `finalized_head_sha`, `head_sha`, `revision`, `founding_review_id`),
  so it raises `AttributeError` outside the except tuple -- a traceback
  instead of a typed refusal. The fix is a return-type branch in the
  printer, not one line, and it belongs to whichever slice owns
  `finalize` (diagnosis §9.5 puts it in slice C). Left with this note
  rather than half-done.

### Caveats

1. **A member that can never be corrected still pins the designation.**
   `integrate` refuses a conflicting member with zero writes, and the
   rest still land -- but that member stays `stack_state='pending'`,
   which `_nonterminal_obligations` counts, so `finalize` and `release`
   keep refusing until it is corrected and integrated or the whole
   designation is abandoned. The clearing command for that is
   `aggregate-pr exclude` (diagnosis §9.1 item 7), which needs the
   Reviewer-owned branch of slice A to rewrite a head safely. Until
   slice D lands, the Reviewer must integrate only members it is willing
   to see through. This is the one fail-closed state this slice does not
   close, and it is stated here rather than implied.
2. **The combined head is pushed onto a Builder's branch.** That is the
   founder shape, and it is what the operator chose for throughput now.
   Nothing in the prompts forbids it (diagnosis §8.1 tested and rejected
   the ticket's claim that something did), and the push is leased
   against the designation's tracked head so it can never overwrite a
   head the designation does not already own. What it cannot do is
   *drop* a member, which needs a rewrite of someone else's branch --
   diagnosis §8.3, and the real argument for slice A.
3. **No authority check.** `aggregate-pr integrate` is as unguarded as
   every other `aggregate-pr` verb (diagnosis §2: no permit, role, seat
   or custody check on any of them). It pushes to a remote branch, which
   is a wider effect than its siblings have, and that widening is
   recorded here rather than being closed inside this ticket
   (diagnosis §9.6 open question 5).
4. **`tests/test_merger_prompt.py::test_prompt_is_one_operational_paragraph`
   fails on `main`, before and after this change.** It asserts the
   merger prompt is 3 paragraphs; it has been 5 since INFRA-407 added
   the operating-model paragraph (`b0bd9d51`) on top of an earlier
   fourth. This slice adds no paragraph -- it rewrites sentences inside
   the existing aggregate paragraph -- and the failure is byte-identical
   before and after. Not repaired here because deciding whether the
   prompt may have five paragraphs or must be re-merged into three is
   the Reviewer contract's owner's call, not an implementer's.

## Slice A: the Reviewer-owned integration branch

### What shipped

The durable shape the operator chose (decision ef1e4d75 option 1) to
follow slice B: an aggregate designation whose authority is the Reviewer,
not a founding review, and the one command that creates it.

| File | Change |
| --- | --- |
| `migrations/0131_aggregate_integration_authority.sql` (new) | `aggregate_pull_requests.authority_kind TEXT NOT NULL DEFAULT 'founder' CHECK IN ('founder','integration')` and `integration_seed_sha TEXT`; `aggregate_stack_members` rebuilt to widen `state` with `'excluded'` and to drop the dead `needs_renewed_review` column |
| `merge.py` `AggregatePullRequest`, `_aggregate_row_to_model` | the two new fields; `AUTHORITY_FOUNDER`/`AUTHORITY_INTEGRATION`/`AUTHORITY_KINDS` constants |
| `merge.py` `designate` | `authority_kind` / `integration_seed_sha` arguments; `_founding_review_id` SKIPPED for `'integration'`; seed must be the live head; authority is immutable for a live designation |
| `merge.py` `release` | for `'integration'` ONLY, closes the pull request before retiring the row |
| `reviews.py` `record_verdict_in` | the atomic founding-review fill gains `AND authority_kind = 'founder'` |
| `git.py` `WorktreeGit` | `commit_empty`, `push_new_branch` (appended after slice B's `merge_no_ff`/`push_with_lease`) |
| `aggregate_integration_open.py` (new) | `IntegrationBranchOpener`: seed, publish, designate |
| `cli.py` | the `aggregate-pr open` parser and its own dispatch block; `authority_kind` added to `designate`'s JSON echo |

Slice A changes nothing about a `'founder'` designation. The column's
default is `'founder'`, so `pr2-reboot`/3605 and every future plain
`designate` read and behave byte-identically, and
`test_a_founder_designation_round_trips_unchanged_through_the_migration`
plus `test_release_of_a_founder_designation_never_touches_github` pin
that through the real CLI.

### Corrections to the brief

1. **`release` did not close the pull request; now it does, for
   integration authority only.** The brief describes the existing
   `release` as one "which also closes the PR". It does not:
   `AggregatePrCoordinator.release` only updates the row, and the sole
   `close_pull_request` caller in `src` is INFRA-443's publication-slot
   close in `reviews.py`. Left that way, `open` would have had no
   reversal at all -- the retired designation's pull request would keep
   holding the project's single open-PR slot with no supported command
   to close it, which is exactly the fail-closed-without-a-clearing-
   command shape this ticket exists to remove. So `release` now closes
   an `'integration'` designation's pull request, ordered: obligations
   fence first (read-only, so a release that will refuse never touches
   GitHub), then the close, then the durable retirement. A crash between
   the close and the retirement converges on replay
   (`close_pull_request` answers `'already_closed'`); a failed close is a
   typed refusal with zero writes
   (`test_release_refuses_zero_write_when_the_pull_cannot_be_closed`).
2. **`create_branch` was not added; it was not needed.** The brief lists
   `commit_empty` and `create_branch` as the missing primitives.
   `worktree_add_new_branch` (`git.py`) already creates a branch and
   checks it out -- but it creates a LOCAL branch, which survives
   `worktree_remove` and makes the next `open` fail with "branch already
   exists" after any crash. So `open` uses `worktree_add_detached` at the
   fetched base and publishes the branch by refspec
   (`push_new_branch`: `git push -- origin <sha>:refs/heads/<branch>`).
   Nothing local is created, so a crash leaves no residue, and the
   branch that matters -- the remote one -- is created by the same call
   that proves the seed. `GitVerifier.remote_head` (an existing typed
   `ls-remote` query) answers "does the owned ref exist", so branch
   absence is never inferred from a fetch failure.
3. **The seed's parent is proven against the base's HISTORY, not its
   current head.** Pinning it to the current `origin/<base>` would refuse
   a perfectly good replay merely because the integration branch moved
   between the push and the retry.

### Review contract

Per `docs/review-contract.md` §1.

**`aggregate-pr open` (`aggregate_integration_open.IntegrationBranchOpener.open`)**

- *Entry point.* `cli.py` `aggregate-pr open` dispatch → `IntegrationBranchOpener.open`
  → `GitVerifier.fetch`/`remote_head`/`head_of` → `WorktreeGit.worktree_add_detached`
  + `commit_empty` + `push_new_branch` → `PullRequestPublisher.ensure`
  → `AggregatePrCoordinator.designate(authority_kind='integration')`.
  Every test drives the real `cli.main([...])` against a real migrated
  `Database`, a real bare origin and the real publisher over the real
  `PullPublicationJournal`.
- *State change, in order, and what is journaled between.*
  1. **zero writes** while the refusals are evaluated: unknown project,
     a `--base` that is not the configured integration branch, a live
     designation of any authority, an unrepresentable project key;
  2. **one remote ref** — `refs/heads/integration/<project>-<designation_revision>`
     at one empty seed commit on the fetched `origin/<base>`. Nothing
     local: the scratch worktree is detached and removed, and no local
     branch is created. Nothing is journaled at this point — the ref IS
     the record, and step 3 re-derives from it;
  3. **one `candidate_pull_requests` row** (the existing publication
     journal) claimed, attempted and completed by
     `PullRequestPublisher.ensure`, and **one pull request** created
     through the existing `GitHubClient.create_pull_request`. The
     one-open-PR rule is enforced here, by the publisher's own
     `open_pull_request_occupied`, not by new code;
  4. **one `aggregate_pull_requests` INSERT** with `authority_kind='integration'`,
     `integration_seed_sha` = the seed, `founding_candidate_sha` = the
     seed, `founding_review_id` NULL, `state='accepting'`,
     `revision=1`, and the designation revision this call predicted.
- *Identity and revision checks.* The branch NAME carries the
  designation revision it will be designated under, so a released
  designation's branch is never reused by its successor. `designate`
  re-proves the pull request is open, based on the project's integration
  branch, and that its LIVE head is exactly `integration_seed_sha`
  (`AggregatePrHeadDrift` otherwise). A remote ref that already exists is
  adopted only after two exact proofs: its tree equals its first
  parent's (it is empty) and that parent is contained in
  `origin/<base>`. The push is neither forced nor leased, so a remote ref
  at a foreign commit makes it a non-fast-forward and git rejects it —
  the fail-closed answer when the `remote_head` probe was wrong.
- *Retry and recovery.*
  - *crash after the push, before the publication*: the ref survives with
    no journal row; re-running `open` finds it, proves it, reports
    `seed_action="reused"` and publishes THAT seed. One seed commit for
    the branch's whole lifetime
    (`test_a_crash_after_the_push_reuses_the_seed_instead_of_making_another`);
  - *crash after the publication, before the designation*: the journal
    row is `published`; re-running `open` adopts it through the
    publisher's own `_adopt_published` (outcome `reused`) with NO second
    POST, and designates that exact pull request
    (`test_a_crash_after_publication_designates_the_already_created_pull`);
  - *crash inside `ensure`, after the claim*: the journal's own lease
    holds for its window and the retry answers
    `pending: publication_claimed` — the ordinary retryable publication
    state every candidate shares, not a state of this command's own;
  - *`aggregate-pr reconcile` is deliberately NOT extended.* It resolves
    a pending combined-head publication INTENT (`intent_state`), which
    `open` never writes: `open` runs before any member exists, and the
    intent belongs to `prepare`/`stack`. `open`'s own convergence is the
    idempotent re-run above, so the recovery command for a half-opened
    branch is `open` itself.
- *Refusal behavior.* Every refusal is `IntegrationBranchRefused`, a
  subclass of `AggregatePrConflict`, so the existing `aggregate-pr`
  handler exits non-zero and names `error_type` exactly. Refusals that
  precede the push write and push nothing at all, asserted as a
  whole-table compare over `aggregate_pull_requests`,
  `aggregate_stack_members`, `candidate_pull_requests` and `reviews`
  plus the origin's branch list. A refusal after the push says the seed
  is already pushed and that the retry is the same command.

**`aggregate-pr designate` (`merge.AggregatePrCoordinator.designate`)**

- *Entry point.* Unchanged for `'founder'`; `aggregate-pr open` is the
  only `'integration'` caller.
- *State change.* The same INSERT/UPDATE, with two more columns.
- *Identity and revision checks.* For `'integration'`: the seed must be
  the live head; `_founding_review_id` is skipped entirely (not merely
  allowed to answer `None`), so its ambiguity refusal is skipped with
  it; a replay that would change a live designation's authority refuses
  by name and points at `aggregate-pr release`; the founder replay's
  founding-review convergence is not run.
- *Retry and recovery.* A `'founder'` replay is byte-identical to
  before, including the one convergence it may still perform. An
  `'integration'` replay never reaches `designate` — `open` refuses at
  the live designation first.
- *Refusal behavior.* `AggregatePrConflict` for an unknown authority
  kind, a missing/foreign seed argument and an authority change;
  `AggregatePrHeadDrift` for a seed that is not the live head. Zero
  writes on each.

**`aggregate-pr release` (`merge.AggregatePrCoordinator.release`)**

- *Entry point.* `cli.py` `aggregate-pr release` dispatch → `release`.
- *State change.* For `'founder'`: unchanged, and no GitHub call at all.
  For `'integration'`: one `close_pull_request` call, then the same
  `state='closed'` UPDATE with both counters advanced.
- *Identity and revision checks.* The obligations fence
  (`_nonterminal_obligations(include_stacked=True)`) is evaluated before
  the close, so a designation with any outstanding member never has its
  pull request closed.
- *Retry and recovery.* `close_pull_request` is idempotent
  (`'already_closed'`), so a crash between the close and the retirement
  converges on a re-run.
- *Refusal behavior.* A GitHub failure is `AggregatePrConflict` naming
  the retry, with the whole database byte-identical and the pull request
  still open.

#### Applicable cases

| Case | Covered | Where |
| --- | --- | --- |
| Normal success | yes | `test_open_seeds_publishes_and_designates_with_integration_authority` — real ref, one empty commit, one create call, the whole designation row and the whole publication row |
| Duplicate or replay | yes | `test_a_replay_while_the_designation_is_live_refuses_with_zero_writes`; both crash-window tests re-run `open` to convergence |
| Stale input | yes | `test_designate_refuses_to_change_a_live_designations_authority`; `test_open_refuses_a_base_that_is_not_the_integration_branch` |
| Interrupted external action | yes | crash after the push before the publication; crash after the publication before the designation |
| Competing mutation | yes | `test_open_refuses_while_another_pull_request_holds_the_slot` (the publisher's single-slot decision) and `test_open_refuses_a_foreign_branch_occupying_the_owned_name` (a ref at a commit this command did not make) |
| Follow-on lifecycle transition | yes | `test_release_of_an_empty_ledger_integration_designation_closes_the_pull` carries the designation through release and a successor `open` at the next revision |

### The founder-keyed readers, checked

The brief asks that an integration designation never be mis-classified
as `AGGREGATE_NON_MEMBER`. It cannot be, and no `reviews.py` fence
needed changing:

- `ReviewService._aggregate_settlement_fence` answers `None` for a STACK
  MEMBER of the target before it ever consults `_is_bound_founder`, and
  a member of an integration designation is a member by exactly the same
  columns (`stack_state` plus `aggregate_pr_number`) as a member of a
  founder one;
- `_is_bound_founder` compares `founding_review_id` (NULL for ever here)
  and `founding_candidate_sha` (the empty seed commit). No candidate's
  `reviewed_sha` can be the seed — it is a commit the Reviewer made with
  no content and no candidate behind it — so the founder branch is
  unreachable, and every non-member review targeting the integration
  pull request is refused `AGGREGATE_NON_MEMBER`, which is the wanted
  answer: nothing but a member ever touches this pull request;
- `merge.py` `_founding_review_id` is skipped at `designate`, and
  `reviews.py` `record_verdict_in`'s atomic fill is narrowed to
  `authority_kind = 'founder'`, so the two spellings of the founding
  identity can never be filled for an integration row by any path.
  `test_an_integration_designation_never_binds_a_founding_review` seeds
  exactly the review a founder replay WOULD adopt and asserts the column
  stays NULL.

`merge.py` `finalize` still refuses an integration designation with
`AggregateFounderUnapproved` — correctly, for this slice: no member can
be stacked onto it yet, and `_integration_authority_refusal` is slice C.

### Out of scope, deliberately

`aggregate-pr integrate` (slice B, already landed), `finalize`/`land`/
`exclude` and the `ci_merge_ledger` ownership question (slice C/D), the
prompts, `aggregate-pr status`, and the two pre-existing CLI defects in
diagnosis §9.2.

### Caveats

1. **`aggregate-pr open` has no authority check**, exactly like every
   other `aggregate-pr` verb (diagnosis §2) — and it now creates a
   remote branch and a pull request. That widening is recorded here
   rather than closed inside this ticket (diagnosis §9.6 open
   question 5), alongside slice B's identical note about pushing.
2. **The scratch worktree lives under `<state-dir>/integration-worktrees/`.**
   It is created and removed within the single call; the removal is
   best-effort (`suppress`) followed by `git worktree prune`, so a
   failure to remove never turns a successful open into a refusal. A
   leaked directory is inert — it holds no branch and no lease.
3. **`open` predicts the designation revision** by reading the closed
   row and adding one, the same arithmetic `designate`'s replacement
   UPDATE performs. They agree by construction and the test asserts the
   branch name against the written row; if a future change makes
   `designate` advance differently, that assertion is what fails.
4. **The physical `needs_renewed_review` column is gone**, so the six
   test files that named it in explicit `aggregate_stack_members`
   INSERTs were updated in this slice. Slice D deliberately left that
   churn for this rebuild.
