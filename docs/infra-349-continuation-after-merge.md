# INFRA-349: scope terminal ownership settlement to the settled candidate's own epoch

## The defect (production, 2026-09-15 17:52 UTC, INFRA-284)

A bounded candidate (`735c92f`) merged as PR 276. Because planned scope
remained, Hermes published a NEW continuation assignment (`36110fa0`,
`queue_transition` `review` -> `in_development`, created 17:36:47,
acknowledged 17:37:24) for the SAME issue. At 17:52:18, a later run of
`terminal_ownership.settle_issue_ownership_in` -- reached from `reviews.py`'s
post-merge projection for the ALREADY-settled `735c92f` review -- retired
`36110fa0` anyway (`assignment.retired_terminal`, reason
`terminal:merged:review:...735c92f...`) and closed its work claim, even
though that assignment was published AFTER the merge, while the issue was
back in development. Ordinary progress then needed Hermes to republish
(`1e632713`); the harness must never need that republication.

The root cause was scope, not sequencing: the finalizer's three retirement
queries (`lead_assignments` in a live state, `work_claims` in `active`,
unreleased `assignment_replay_holds`) all matched EVERY live row for the
issue, with no notion of which candidate's lifecycle a row belonged to. A
settlement proves exactly one candidate terminal; it must never reach past
that proof into scope Hermes has already moved the issue onto.

## The repair: one epoch cutoff, applied everywhere the finalizer writes

`settle_issue_ownership_in` now derives a single cutoff, `settled_at`, from
the resolved terminal review's OWN settled `merge_settlements` row --
specifically that row's `updated_at` (`_ResolvedReview.settled_at`, set in
`_resolve_terminal_review`) -- and partitions every issue-scoped row it
would otherwise touch into two epochs:

- **same epoch** (`created_at`/`opened_at` <= `settled_at`): the settled
  candidate's own ownership. Retired/closed/released exactly as before this
  fix -- including a row that is itself a re-publish of the SAME candidate,
  live before settlement finished.
- **later epoch** (`created_at`/`opened_at` > `settled_at`): a continuation
  Hermes already published for further scope on this issue. Left completely
  untouched -- not retired, not closed, not released, and never turned into
  a `held` verdict either. Skipped `lead_assignments` rows are reported by
  id in the new `continued_assignments` field, on both the returned
  `OwnershipSettlement` and the `ownership.terminal_settled` event payload.

### Why `merge_settlements.updated_at`, not `reviews.updated_at`

Both were candidates (per the issue brief). `settlement.py`'s `_advance`
writes `merge_settlements.updated_at` on EVERY state transition
(`recorded` -> `merging` -> `merged` -> `settled`) and nothing else touches
it once a row reaches `settled` (the only other writer, `reviews.py`'s
thread-rebinding `UPDATE`, is guarded to rows still `recorded`/`merging`).
So for a row this function has already proven `state = 'settled'`, its
`updated_at` is EXACTLY the instant settlement finished -- durable and
never revised afterward.

`reviews.updated_at` is set earlier, when `_settle_proven` transitions the
review to `merged` -- strictly BEFORE the caller drives the settlement's own
`mark_merged`/`mark_settled` tail (see `_settle_proven`'s own docstring).
Using it as the cutoff would draw the line too early: a row published in the
gap between "review marked merged" and "settlement marked settled" -- still
squarely the settled candidate's own epoch -- could be misclassified as a
continuation. `merge_settlements.updated_at` is the later, tighter, and
already-precedented choice: `projection_drift_issues` (this same module)
already aliases it as `settled_at` for its own drift report.

### The three effects this scopes

1. **Assignment retirement** -- the live-assignment query now also selects
   `created_at`; a row with `created_at > settled_at` is appended to
   `continued_assignments` and skipped instead of retired.
2. **Claim closing** -- see "Claim disposition follows linkage, not
   `opened_at`" below; a timestamp comparison alone is no longer sufficient.
3. **Replay-hold release** -- the join query now also filters
   `a.created_at <= settled_at` on the joined `lead_assignments` row, so a
   continuation's own unreleased hold is left exactly as found, while an
   earlier, already-superseded epoch's stale hold (this module's original
   `test_settle_releases_a_prior_epoch_hold_on_an_already_superseded_packet`
   shape) is still released precisely as before.

Every existing hold reason, the replay/idempotence guarantees, and the
completion barrier's own residual logic are untouched -- this is purely a
narrowing of what one proven settlement is allowed to retire.

## Correction (Sol review 518079a3, packet 1): claim disposition follows linkage, not `opened_at`

The version of this fix above closed every active claim whose `opened_at`
was no later than `settled_at`, and never read `lead_assignments.
work_claim_id` at all. That timestamp rule is invalid for claims:
`WorkClaims.open_in` (`work_claims.py`) deliberately returns an EXISTING
`active` claim UNCHANGED across any number of assignment publications (it
never opens a new row for the same `(issue_id, cell_id, role, child_lane)`
key while the old one is still active), and `issue_targeting.py` composes
every continuation assignment with that EXACT reused claim. So a claim
opened before `settled_at` and still active is routinely the
CONTINUATION'S OWN claim, not the settled candidate's residue -- the
original fix would close it out from under a still-live continuation, the
exact same class of defect INFRA-349 exists to prevent, just one level
down (claims instead of assignments). A candidate-local reproduction --
an old active claim, a superseded pre-settlement assignment, and an
acknowledged post-settlement continuation linked to the SAME claim --
returned `continued_assignments=('assignment-b',)` but
`closed_claims=('claim-a',)`, leaving the preserved continuation
acknowledged with its exact claim closed underneath it.

**The corrected rule.** Live assignments are partitioned first, using the
same stable `settled_at` boundary as before. For each CONTINUATION
(`created_at > settled_at`), its `lead_assignments.work_claim_id` is read
and re-proven, on the SAME connection, against a `work_claims` row that is
`state = 'active'` and matches this exact continuation's `project_key`,
`issue_id`, `cell_id`, and the development role with an empty child lane
-- the identical predicate `issue_targeting.py`'s own
`acknowledge_target_in` and `repair_residual_same_scope_link_in` each
re-prove a composed target's claim against. Every proven claim id is then
excluded from closure, and from the `close_claims=False` `active_claim`
hold, regardless of `opened_at`. **Missing or contradictory linkage fails
CLOSED**: a continuation whose `work_claim_id` is null, names no row, names
a non-`active` row, or names a row that mismatches project/issue/cell/role/
lane holds the WHOLE settlement with zero writes
(`continuation_claim_unproven:<assignment_id>`) rather than guessing which
claim it owns.

Claims are then closed only when they are proven to belong to the settled
ownership actually being retired: the exact `work_claim_id` a RETIRED
(same-epoch) assignment names. The one place `opened_at`/`settled_at`
still governs a claim directly is the **legacy fallback**, kept because it
is the pre-existing behaviour for every row this module already retired
correctly before `work_claim_id` linkage existed to check: a claim that NO
`lead_assignments` row (in any state) names at all is disposed by the
original `opened_at <= settled_at` rule, since no assignment row can
disambiguate it any other way. A claim linked to some OTHER, non-retired,
non-continuation live assignment is never closed here either -- disposition
never falls back to inferring an epoch from bare `issue_id` plus
timestamp.

### Tests added for this correction

- `test_settle_never_retires_a_continuation_published_after_settlement` was
  rewritten so B's assignment reuses A's exact `work_claim_id` (the
  `WorkClaims.open_in` idempotent-reuse shape), with A superseded
  pre-settlement rather than merely retired -- the shape the original
  fixture could not detect because `_seed_assignment` never populated
  `work_claim_id` and gave B a separately opened post-settlement claim.
- `test_close_claims_false_never_holds_on_a_reused_continuation_claim`
  proves the corresponding `close_claims=False` regression: the reused
  claim is never reported as the settled candidate's `active_claim` hold.
- `test_continuation_with_null_claim_link_holds_with_zero_writes`,
  `..._missing_claim_link_...`, `..._closed_claim_link_...`,
  `..._mismatched_cell_claim_link_...`, and
  `..._mismatched_issue_claim_link_...` cover the zero-write refusal for a
  continuation whose claim linkage is null, missing, closed, or mismatched
  on cell/issue identity respectively.
- `_seed_assignment` gained an optional `work_claim_id` parameter
  (defaulting to `None`, unchanged for every pre-existing test, which
  disposes of its claim through the legacy no-linkage fallback exactly as
  before this correction).

## Tests (`tests/test_terminal_ownership.py`)

- `test_settle_never_retires_a_continuation_published_after_settlement`
  reproduces the INFRA-284 shape end to end with a real `Database` --
  see "Correction (Sol review 518079a3, packet 1)" below for its current
  (post-correction) shape and assertions, which supersede the original
  version of this bullet: B's assignment now reuses A's exact claim
  rather than opening a separate one, matching the `WorkClaims.open_in`
  idempotent-reuse behaviour a real continuation actually has.
- `test_settle_still_retires_a_same_epoch_assignment_republished_before_settlement`
  proves the complementary case: a second (re-published) live assignment for
  the SAME candidate, created before `settled_at`, is still retired (and its
  hold released) -- same epoch, never mistaken for a continuation.
- Every pre-existing test in the module passes UNCHANGED: every row those
  tests seed uses the module's single shared `STAMP` for both the
  settlement's `updated_at` and every assignment's/claim's `created_at`/
  `opened_at`, so the new epoch comparison (`<=`) resolves exactly as the
  old "retire every live row" logic did. No pre-existing assertion needed
  adjustment.
- The seeding helpers `_seed_settlement`, `_seed_merged_settled`,
  `_seed_claim`, and `_seed_assignment` gained optional `updated_at`/
  `settled_at`/`opened_at`/`created_at` parameters (all defaulting to the
  existing shared `STAMP`) so a test can place a row in either epoch without
  touching any other call site.

## Caveats

- No caller (`reviews.py`) needed a new parameter: the epoch cutoff is
  derived entirely from data `settle_issue_ownership_in` already reads
  (the resolved settlement row), so `reviews.py` is unchanged by this fix.
- `continued_assignments` reports only skipped `lead_assignments` rows, not
  skipped claims or holds, matching the issue brief's required payload
  shape; a skipped claim/hold is still fully inferable from the assignment
  id it belongs to.
- The five pre-existing `tests/test_completion_barrier.py` failures around
  `same_scope` dispositions (`no leases/claims/git/repo_path collaborator
  wired for the composed same_scope target`) are unrelated to this change
  and were failing before it; left untouched per the assignment brief.

## Second production occurrence (2026-09-15 20:39 UTC, INFRA-349 itself)

The same gap recurred on this issue before this fix deployed: PR 277
(candidate `1dc4bfc`) merged and activated at generation 79, Hermes
published continuation assignment `2e6563e7` at 20:38:12 for the
remaining task-model scope, the seat acknowledged it at 20:39:07, and at
20:39:10 the merged review's terminal settlement retired it
(`assignment.retired_terminal`, reason
`terminal:merged:review:agent-orchestration:fable_ready-infra-349-1dc4bfcca0a3-20260915T185028`).
The next candidate then failed intake with partial implementer provenance
and, because Linear already showed the issue Done, `target-issue` refused
to compose a replacement. Under the epoch rule above, assignment
`2e6563e7` (created 20:38:12, after the settlement finished at 20:04:02)
is a continuation and is left untouched, reported under
`continued_assignments`.

## Correction (Sol review of candidate `eb9e1f8`, packet 1, Critical): legacy claim epoch by identity, never `opened_at`

The "Correction (Sol review 518079a3, packet 1)" section above narrowed
claim closing to two cases: the exact `work_claim_id` a RETIRED
(same-epoch) assignment names, or -- the **legacy fallback** -- a claim NO
`lead_assignments` row (in any state) names at all, disposed by comparing
that claim's own `opened_at` to `settled_at`. Sol proved that fallback was
the SAME timestamp inference INFRA-349 exists to prohibit, merely moved
down into the one branch the prior correction left alone: an active,
unreferenced development claim whose `opened_at` happens to fall AFTER
`settled_at` was silently left active forever, even when it was, by every
other durable signal, the settled candidate's own claim. The finalizer then
emitted `ownership.terminal_settled` with `closed_claims=[]`, and the
completion barrier immediately rediscovered the still-active claim as a
residual, leaving a merged issue stuck in `review`. Eight
`tests/test_terminal_ownership_flow.py` end-to-end scenarios (1, 2, 3, 6,
7, 8, 9, 11) failed on the pre-correction candidate and all eight passed on
the exact base commit, `e47246e`, that predates INFRA-349 entirely (whose
unconditional "close every active claim for the issue" never depended on
`opened_at` at all).

**The corrected rule.** An unreferenced claim is no longer classified by
its own timestamp. Instead, for every `active` `work_claims` row with the
development role and an empty child lane that NO `lead_assignments` row
for the issue names by `work_claim_id` (the same "legacy, no linkage at
all" population the prior correction already scoped this fallback to), the
finalizer associates it to its owning epoch BY IDENTITY --
`project_key`/`issue_id`/`cell_id` shared with a live assignment -- BEFORE
any write:

- Exactly one RETIRING (same-epoch, `created_at <= settled_at`) assignment
  shares the claim's `cell_id`, and no continuation does: the claim belongs
  to the epoch being settled now and is closed with it, **regardless of
  `opened_at`**.
- Exactly one CONTINUATION (`created_at > settled_at`) assignment shares
  the cell instead, and no retiring one does: the claim is that
  continuation's own and is excluded, exactly like a linked continuation
  claim.
- No live assignment at all shares the cell (**absent**), or more than one
  candidate matches -- on either side, or a retiring AND a continuation
  assignment both naming the same cell (**ambiguous**): the association
  cannot be resolved. The WHOLE settlement fails CLOSED with ZERO writes
  under a new hold reason, `legacy_claim_unassociated:<claim_id>`, added to
  `HELD_REASONS` and the module docstring's vocabulary -- never a guess,
  and never a partial retirement that disposes of everything else while
  this one claim's epoch stays unexplained.

A harness/review-role claim, or one with a non-empty child lane, that is
similarly unreferenced is OUTSIDE this identity path and keeps the
original bare `opened_at <= settled_at` legacy disposition unchanged --
this correction narrows only the development/empty-lane shape Sol's
production evidence actually exercised.

The identical identity association also extends the `close_claims=False`
`active_claim` hold (`_active_claim`'s new `force_eligible` parameter): an
unreferenced development claim proven, by identity, to belong to a
retiring assignment now surfaces this hold regardless of `opened_at` too,
fixing the same class of false-negative for the read-only legacy-residue
sweep (`reviews.py`'s `reconcile_terminal_ownership`, which calls
`settle_issue_ownership_in` with `close_claims=False`). An absent or
ambiguous association under `close_claims=False` was, at this packet, left
to the pre-existing bare-timestamp `_active_claim` check instead of a new
hold reason -- see "Correction (Sol review of candidate `bbea5c1`, packet
1, Critical)" below, which proved that exact fallthrough was production's
own fail-open residue mode and removed it.

### Why the flow-test fixtures needed two changes, not just the source fix

`tests/test_terminal_ownership_flow.py`'s `_publish_and_acknowledge` never
set `work_claim_id` on the assignments it publishes -- unlike real
production code (`issue_targeting.py`), which always links an assignment
to the claim it composes with. Six of the eight scenarios (1, 2, 3, 6, 7,
11) drive both the assignment and its claim through the real, live
harness clock, so their `created_at`/`opened_at` values stay correctly
ordered relative to `settled_at` regardless of the missing linkage, and the
identity association above is all they needed.

Scenario 8 additionally seeded its `merge_settlements` row with this
module's own `STAMP` constant (`2026-01-01T00:00:00+00:00`) while its
assignment was published through the harness's real `LeadAssignments`
collaborator, fixed to a LATER clock (`HARNESS_NOW`,
`2026-08-28T12:00:00+00:00`, imported from
`tests.integration.test_codex_merge_acceptance`). That made the
assignment's own `created_at` appear AFTER `settled_at` purely because two
unrelated fixed clocks disagreed, misclassifying the settled candidate's
own residual assignment as a continuation and holding on
`continuation_claim_unproven` instead of ever reaching the claim-epoch
question this packet fixes. The scenario's `_seed_merged_settled_review`
call now pins `stamp=HARNESS_NOW.isoformat()`, restoring the chronology the
scenario's own docstring already describes (a pre-existing, same-epoch
residual, not a later continuation) without changing what it tests.

### Tests added for this correction

- `test_legacy_unreferenced_claim_closes_despite_later_opened_at` is the
  direct regression for Sol's evidenced defect: a legacy claim opened
  strictly AFTER `settled_at` still closes with its uniquely-associated
  retiring assignment, and the `ownership.terminal_settled` event's own
  `closed_claims` payload, together with a fresh `work_claims` query, prove
  no active same-epoch claim remains -- the exact signal the production
  incident's retained database showed missing.
- `test_legacy_unreferenced_claim_holds_with_zero_writes_when_unassociated`
  and `..._when_ambiguous_between_epochs` cover the `absent` and
  `ambiguous` refusal shapes (the latter via two distinct retiring
  assignments naming the same cell, since a database-level uniqueness
  constraint on `work_claims (issue_id, cell_id, role, child_lane)` makes a
  same-cell retiring-AND-continuation pair of DISTINCT active development
  claims unconstructible).
- The continuation mismatch matrix in the section above gained
  `test_continuation_with_mismatched_project_claim_link_holds_with_zero_writes`,
  `..._mismatched_role_claim_link_...`, and `..._mismatched_child_lane_claim_link_...`,
  completing project/role/child-lane coverage alongside the pre-existing
  null/missing/closed/issue/cell cases.
- `_seed_claim` gained optional `project_key`/`role`/`child_lane`
  parameters (all defaulting to the existing production shape) for the new
  mismatch cases.
- All eight `tests/test_terminal_ownership_flow.py` scenarios (1, 2, 3, 6,
  7, 8, 9, 11) pass again from the candidate checkout.

## Caveats

- Correction (Sol review of candidate `28eb494`, packet 3, Important):
  the caveat directly above previously (and wrongly) described SIX
  `tests/test_completion_barrier.py` failures as this same pre-existing
  `same_scope` shape. Only FIVE are: `test_check_in_same_scope_after_
  applied_disposition`, `test_queue_complete_refuses_after_same_scope_
  disposition`, `test_acceptance_2_after_merge_same_scope_holds_in_
  development`, `test_reconcile_never_replays_a_stale_pending_done_
  effect_after_same_scope`, and `test_writer_returns_to_fable_on_a_held_
  merge_before_same_scope` -- every one of them raising `residual_
  dispositions.py`'s `no leases/claims/git/repo_path collaborator wired
  for the composed same_scope target`, confirmed failing identically on
  exact base `e47246e` (a throwaway `git worktree add --detach` probe),
  unrelated to `terminal_ownership.py`, and left untouched per the
  assignment brief.
  The sixth failure, `test_reconcile_converges_a_held_completion_once_
  the_residual_closes`, was NOT this same pre-existing shape: it is
  CANDIDATE-INDUCED, with a different terminal-ownership cause. The
  test seeded only a bare active `work_claims` row for the issue with NO
  `lead_assignments` row at all, then expected that unassociated claim
  to close and the issue to reach Done. That shape passed on base
  `e47246e` only because base still associated a legacy claim to its
  epoch by bare `opened_at` timestamp; on this candidate,
  `settle_issue_ownership_in`'s identity association
  (`_associate_legacy_claim`) correctly refuses to guess an epoch for a
  claim no live assignment names or shares a `cell_id` with, and holds
  the whole settlement closed (`legacy_claim_unassociated`) instead --
  exactly the fail-closed behavior this module's other tests already
  required. The fixture has been corrected to seed the exact
  same-epoch retiring `lead_assignments` row (naming the claim by
  `work_claim_id`, created before the settlement) that models
  production ownership, so the claim now closes, ownership settles
  once, and the issue reaches Done after the packet residual clears --
  the test is unchanged in every assertion about that convergence. A
  separate end-to-end test,
  `test_reconcile_holds_forever_on_a_genuinely_unassociated_claim`, now
  covers the negative shape explicitly: a bare claim with NO assignment
  at all holds forever, with zero writes, and recovery never projects
  Done -- proving this candidate's fail-closed contract rather than
  silently depending on it by accident.

## Correction (Sol review of candidate `bbea5c1`, packet 1, Critical): the `close_claims=False` fallthrough was the same fail-open split, removed

The "Correction (Sol review of candidate `eb9e1f8`, packet 1, Critical)"
section above deferred exactly one case: under `close_claims=False`, an
`absent` or `ambiguous` legacy-claim identity association was left to fall
through to the pre-existing bare-timestamp `_active_claim` check instead
of the new `legacy_claim_unassociated` hold. Sol proved that fallthrough
was production's OWN residue mode -- `reviews.py`'s
`reconcile_terminal_ownership` always calls
`settle_issue_ownership_in(close_claims=False)` -- and reproduced it
locally: a done issue with one acknowledged same-epoch assignment on
`cell-retiring`, and an unreferenced active development claim on
`cell-other` opened strictly AFTER `settled_at` with no live assignment
sharing that cell at all. `settle_issue_ownership_in(close_claims=False)`
returned `kind='settled'`, superseded the retiring assignment, released its
replay hold, and emitted `ownership.terminal_settled` -- while leaving the
unassociated claim active and unexplained, letting a later recovery pass
reclaim the issue's development lane out from under it. An ambiguous
two-assignment reproduction did the same. This is the identical fail-open
timestamp split INFRA-349 exists to prohibit, merely deferred one branch
further than the `eb9e1f8` correction reached.

**The fix.** The `legacy_claim_unassociated` refusal now runs BEFORE
either `close_claims` branch, unconditionally: an absent or ambiguous
identity association fails the WHOLE settlement CLOSED with ZERO writes
in BOTH modes, exactly like `close_claims=True` always did. The
`close_claims=False` `active_claim` hold (`_active_claim`) now also
excludes every unreferenced development claim identity-associated to a
CONTINUATION assignment (`legacy_continuation_claim_ids`), matching the
`close_claims=True` closing loop's own exclusion, and the closing loop
itself no longer consults `opened_at` at all for a development/empty-lane
claim -- it closes a claim only when `legacy_retiring_claim_ids` names it,
never as a fallback. Every opened_at-based classification for the
development/empty-lane shape is gone; only a harness/review-role or
non-empty-child-lane claim left unreferenced still keeps the original bare
`opened_at <= settled_at` disposition, since the identity association
never covered that shape to begin with.

### Tests added for this correction

- `test_legacy_unreferenced_claim_unassociated_holds_when_close_claims_false`
  and `..._ambiguous_holds_when_close_claims_false` are the direct
  `close_claims=False` regressions for Sol's evidenced defect: zero writes,
  the retiring assignment/hold left exactly as found, and the unassociated
  claim still `active`.
- `test_legacy_unreferenced_claim_holds_active_claim_when_close_claims_false`
  retains the identity-proven retiring-claim `close_claims=False` shape
  (`active_claim:<claim_id>`, not `legacy_claim_unassociated`) so the new,
  conservative refusal does not reintroduce a false hold on a claim already
  proven to belong to this settlement's own epoch.
- `tests/test_terminal_ownership_flow.py`'s
  `test_scenario9c_legacy_residue_holds_on_unassociated_development_claim`
  drives the exact production shape through
  `ReviewService.reconcile_terminal_ownership`: the issue is neither
  reported touched nor removed from `reconcile_terminal_ownership`'s
  `touched` tuple, the retiring assignment/hold are left exactly as found,
  and the issue's residual development lane (a registered `WorktreeLease`)
  is never reclaimed -- proving the read-only sweep itself, not just the
  library function, never lets recovery move past this hold.
