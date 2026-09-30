# INFRA-288: one open PR with Merger-owned stacking

(First bounded slice, as corrected by Sol review 23a25779 of candidate
`2ab4ea5` -- four Critical packets: stack-member approval fencing and
founding-review identity, admission-time identity binding, durable
combined-head publication intent, and squash-safe settlement with a
real recovery cadence -- then by Sol review b0507ba1 of candidate
`a1787f1` -- three Critical packets: a durable founding LIFECYCLE with
no timing window, an admission binding made durable at the admission
transaction itself, and strictly CUMULATIVE combined heads -- and then by
Sol review ad0a8238 of candidate `3303f2c` -- two Critical packets:
aggregate identity made authoritative on the pull request's OWN branch,
with an explicit founding-successor path, and wake admission made ONE
compare-and-set with the designation that authorizes it. -- and then by
Sol review 18c2b69e of candidate `9e1b78b` -- one Critical packet: a
founding correction must have a supported, durable recovery path even
when stack-member work was already admitted, approved or INCORPORATED
before the founder's verdict, which re-founds a corrected CUMULATIVE
head while atomically RETAINING and re-proving the existing member
ledger -- then by Sol review d3b8d453 of candidate `aa748af` -- one
Critical packet: finalization requires the approved bound founder, and a
rejected founder returns the aggregate to accepting -- and then by Sol
review d68e2f38 of candidate `7e29013` -- one Critical packet: the
supported post-finalize head-drift path, which makes the founding review
`stale`, must ALSO be recoverable through corrected-founder
redesignation, with the operator-only reconciliation holds named
explicitly instead of being folded into the same refusal.)

## The operator's chosen shape

The operator explicitly chose to keep exactly one open integration pull
request per project and have the Merger stack additional reviewed
candidates onto it, rather than opening a pull request per issue. Every
stacked candidate is still admitted and independently reviewed as its own
immutable candidate; only the GitHub pull request is shared. A candidate
branch or SHA never needs to equal the aggregate PR's own branch or SHA.

## The live recurrence this unblocks

D2 PR 3605 on `feature/1ALL-3276` at `d36261d90459` is open. DSCR 3148's
candidate `7dd725ddada9731558da0fe10d3ccc90ae75b805` is independently
pushed on its own branch, from the same integrated `3160e331` base, and
cannot enter normal review: `GitHubIntakeGate.validate`
(`merge.py:481-487` at `02ffd972`) required the one open pull request's
branch and head to equal the candidate exactly, so a second candidate
toward the same integration branch was always `OpenPullRequestOccupied`.

## The model

Three new durable objects, all additive to the existing schema (migration
`0110_stacked_candidates.sql`):

- **`aggregate_pull_requests`** (one row per project): the project's
  single designated aggregate integration pull request --
  `repository`, `pr_number`, `branch`, `base_branch`, the tracked
  `head_sha`, an optimistic-lock `revision`, `designated_at`/
  `designated_by`, and `state`, the durable founding LIFECYCLE
  (`'accepting'` -> `'finalizing'` -> `'settling'` -> `'closed'`).
- **`aggregate_stack_members`** (one row per project/PR/candidate): a
  reviewed candidate's durable incorporation into the aggregate PR --
  `issue_id`, `review_id`, the exact `stacked_head_sha` it was proven
  contained in, its stack `position`, `incorporation_kind`
  (`'ancestor'` or `'rewritten'`), `needs_renewed_review`, and `state`
  (`'stacked'`, `'superseded'`, or `'integrated'`).
- **`reviews.stack_state`** / **`reviews.aggregate_pr_number`** /
  **`reviews.aggregate_revision`** (three new nullable columns on the
  existing `reviews` table): the **admission binding**, carried on the
  review row itself rather than a side table -- `NULL` for an ordinary
  review, `'pending'` the moment a review is recorded for a candidate
  admitted as a stack member, `'stacked'` once the Merger records its
  combined-head incorporation, `'integrated'` once the aggregate PR
  merges and that member's own completion gate is proven, `'superseded'`
  once a renewed review replaced it.

Everything else -- the review verdict state machine, the settlement
ledger, the CI window, the completion barrier -- is the SAME machinery
every ordinary (non-stacked) review already goes through. Stacking
changes: (1) what the intake gate does when a candidate's branch
differs from the one open PR's branch, (2) how the Merger durably
records a reviewed candidate's incorporation into that PR's combined
head, and (3) how that PR's own merge fans out completion to every
member it contains.

INFRA-372 splits (1) into two boundaries with different authority.
**Queue admission**, at candidate-submit (`merge.GitHubIntakeGate.
validate_enqueue`, called through `review_intake.CompositeIntakeGate.
validate_enqueue` from `emission.CandidateEmitter._intake`), durably
proves only that a candidate may be RECORDED and later considered --
never that it is already a stack member. **Integration admission**, run
by `review_intake.CandidateAdmission` at turn time and settlement
(`merge.GitHubIntakeGate.validate`, unchanged), is the only place a
candidate's full aggregate identity, base ancestry and `'accepting'`
state are proven and the only place a `StackAdmissionBinding` is
produced and durably bound. See "Candidate admission: queue admission,
then integration binding" below.

`aggregate_pull_requests` additionally carries, per project:

- **`designation_revision`** -- the DESIGNATION revision, distinct from
  the head-publication `revision`. It identifies WHICH designation is
  live: this pull request, this repository, this branch and this member
  ledger. It advances only when that identity is retired or replaced --
  a `release`, or a fresh `designate` after one -- never when a member is
  stacked and never (Sol correction 18c2b69e) when the FOUNDER is
  corrected, because re-founding changes none of those things. So two
  candidates admitted under the same designation can both incorporate,
  and a candidate admitted before a founding correction stays bound
  across it, while a candidate admitted under a designation that has
  since been released or replaced can never bind to the replacement.
  `revision`, by contrast, identifies the published HEAD: it advances on
  every `stack` and on every `redesignate`, so a `prepare` holding a
  stale value loses RETRYABLY with zero writes.
- **`founding_review_id`** -- the ONE open, non-stack review that owns
  this pull request's own branch and head. Only a merge driven by this
  review id may substitute the tracked combined head for its own
  reviewed SHA.
- **`founding_candidate_sha`** (Sol correction b0507ba1 packet 1) --
  the founding candidate bound by a `designate` that ran BEFORE any
  review row existed for it. `ReviewService.record_verdict_in` fills
  `founding_review_id` atomically, in the same transaction that inserts
  that candidate's review row. Exactly one of the two is ever set.
- **`finalized_head_sha`** (packet 1) -- the exact combined head
  `aggregate-pr finalize` authorized. Only in `'finalizing'`, and only
  while the live pull-request head, this column and the tracked
  `head_sha` are all the same commit, may `_drive_merge` merge.
- **the publication intent** (`intent_state`, `intent_prior_head_sha`,
  `intent_head_sha`, `intent_candidate_sha`, `intent_review_id`,
  `intent_renewed_review_id`, `intent_created_at`) -- the durable claim
  that serializes combined-head publication ahead of the Merger's push.
- **the landing proof** (`landed_merge_sha`, `landed_combined_head_sha`,
  `landed_relation`) -- how the founding merge landed the exact combined
  head every member is then proven against.
- **`state`** is `'accepting'` (members may still be admitted, reviewed
  and stacked; the FOUNDING merge is fenced), `'finalizing'` (an exact
  combined head has been authorized and only that head may merge),
  `'settling'` (the founding merge landed but at least one member is not
  yet terminally integrated), or `'closed'`.

`wake_deliveries` additionally carries the DURABLE admission binding
(Sol correction b0507ba1 packet 2): `stack_aggregate_pr_number`,
`stack_aggregate_revision` and `stack_aggregate_head_sha`, written by
the very compare-and-swap that admits the wake. `_settle_wake` and
`record_verdict` consume ONLY those three columns.

Sol correction ad0a8238 packet 2 makes that write a genuine
COMPARE-AND-SET. `CodexMerger.admit_wake`'s admission `UPDATE` now
additionally requires, in its own `WHERE` clause and inside its single
`BEGIN IMMEDIATE` transaction, that an `aggregate_pull_requests` row for
the project is still `'accepting'` with exactly the binding's
`pr_number`, `designation_revision`, `head_sha`, `repository` and
`branch`. A `release`, `redesignate` or `finalize` that commits between
`CandidateAdmission._run_checks` (the read-only proof) and that
transaction therefore makes the admission LOSE: nothing transitions, no
stack columns are written, and a typed
`review_intake.StackDesignationChanged` refusal leaves the wake
`delivered` and RETRYABLE -- `CandidateAdmission.admit` surfaces it and
`MergerTurnService._settle_wake` reports `stack_designation_changed`
with zero durable writes, never a terminal rejection. `release`,
`redesignate` and `finalize` each keep their own obligation checks
inside their own `BEGIN IMMEDIATE` transaction, so SQLite's
serialization -- not the order of two independent reads -- yields
exactly one winner in either direction: if admission commits first,
`release` observes the admitted obligation and refuses with zero
designation change.

## The protocol

```
designate -> queue admission (candidate-submit)
   -> candidate admission (durable binding, turn time/settlement)
   -> independent review -> prepare -> push -> stack -> finalize
   -> founding merge -> settle -> reconcile
```

Queue admission and (integration) candidate admission are two distinct
boundaries, not two names for one step -- see "Candidate admission:
queue admission, then integration binding" below.

### The founding lifecycle (Sol correction b0507ba1 packet 1)

The corrected protocol has NO timing window to rely on. The real
production path, `MergerTurnService.submit_review`, records the founding
approval and drives `complete_review` -> `merge_approved` ->
`_drive_merge` in ONE call, and every later submit begins with
`resume_settlements`; there is nowhere for an operator to interpose a
designation between recording a verdict and merging it. So:

1. `designate` runs as soon as the founding candidate's pull request
   exists and its wake is admitted. The review row may be in any
   nonterminal state, or not exist yet -- in which case the pull
   request's own live head is bound as `founding_candidate_sha` and
   `record_verdict_in` fills `founding_review_id` atomically later. The
   row enters `'accepting'`.
2. While `'accepting'`, the founding review's approval is persisted
   completely and normally -- the review row, its settlement, its
   receipt -- and its MERGE SETTLEMENT is fenced with a typed reason
   (`reviews.AGGREGATE_ACCEPTING`) at `complete_review`, at
   `merge_approved` (the one boundary every resume entry crosses) and
   again inside `_drive_merge` as defence in depth.
3. `aggregate-pr finalize --project P --pr N --expected-revision REV` is
   the one durable transition out of that phase. It refuses while ANY
   nonterminal bound obligation exists -- a pending publication intent,
   an admitted stack wake that has not been reviewed, or an approved
   review still in `stack_state='pending'` -- and (Sol correction
   d3b8d453) unless the founding AUTHORITY it is about to unfence
   actually exists: `founding_review_id` must name an `approved`,
   non-stack-member review of this same repository, pull request and
   branch whose `reviewed_sha` is the aggregate's current
   `founding_candidate_sha`. Anything else -- no founding review at all,
   a review id that names nothing, a `corrections_required` / `blocked` /
   `superseded` / `reconciliation_required` founder, a stale founding
   SHA, a foreign repository / pull request / branch, or a stack member
   -- refuses with `AggregateFounderUnapproved` and ZERO aggregate,
   member and review writes. The proof is READ INSIDE the finalization
   transaction, so it is serialized with the compare-and-set: a founding
   correction that commits first makes this finalization refuse, and a
   finalization that commits first can never be rebound afterwards
   (`record_verdict_in` fills `founding_review_id` only while it is
   still NULL). Otherwise it compare-and-sets `'accepting'` ->
   `'finalizing'`, recording `finalized_head_sha` = the tracked head.
   The founding candidate need NOT equal that head: members stack ON TOP
   of the founder, and `prepare` / `stack` / `redesignate` each prove
   with real git that every published head preserves it.
4. Only in `'finalizing'`, and only when the live pull-request head ==
   `finalized_head_sha` == the tracked `head_sha`, does `_drive_merge`
   merge. Any difference is stale or head drift and merges nothing: the
   drive marks the founding review `'stale'` without calling GitHub's
   merge endpoint at all, and (Sol correction d68e2f38) that aggregate is
   recovered by `redesignate` at the new head exactly as a
   `corrections_required` or `blocked` founder is -- see the
   founding-state matrix in 1b.
5. After the founding merge proves landed, the existing settle ->
   `'settling'` -> `'closed'` logic applies unchanged.

Only an `'accepting'` aggregate admits NEW stack members, so nothing can
bind to a designation whose authorized head has already been fixed.

Every step below names its refusals exactly. Every refusal is
fail-closed, performs zero durable writes unless stated otherwise, and
exits non-zero from the CLI.

### 1. `aggregate-pr designate --project P --pr N [--by WHO] --json`

Designates pull request `N` as project `P`'s aggregate integration pull
request and binds its **founding identity** in the same transaction: the
one open review (any nonterminal state, unmerged) whose own `pr_number`
is `N` and whose `stack_state` IS NULL, or -- when no such review row
exists yet (Sol correction b0507ba1 packet 1) -- the pull request's own
live head, as `founding_candidate_sha`.

Refusals: `AggregatePrConflict` when the pull request cannot be read, is
not open, is not based on the project's integration branch, when a
DIFFERENT pull request is already live, or when **more than one** open
non-stack review owns `N` (the founding identity would be ambiguous). `AggregatePrHeadDrift` when a replay names the same
already-open pull request but its LIVE head (or head branch) is no
longer the tracked one -- a replay is a true no-op only for identical
durable and live identity, and never blesses an unrecorded push: neither
`head_sha` nor either revision is mutated. A previously released
(`'closed'`) designation may be replaced, which advances
`designation_revision` and clears any stale intent/landing columns.

### 1b. `aggregate-pr redesignate --project P --pr N --candidate SHA --expected-revision REV [--by WHO] --json`

Sol correction ad0a8238 packet 1: the ONE supported FOUNDING-SUCCESSOR
path. A founding correction replaces the aggregate pull request's own
head with a new candidate SHA and supersedes the old review. Before this
correction that corrected candidate was admitted as an ORDINARY
exact-head review of the same pull request: its review id was not the
stored `founding_review_id`, so every accepting/finalizing fence missed
it and `complete_review` drove the aggregate PR's merge before
`finalize` had authorized any combined head.

Sol correction 18c2b69e packet 1 makes that path work in the ordering the
protocol actually permits. The aggregate accepts, reviews and STACKS
members while its founding review is not yet approved, so a founding
correction routinely arrives after members are already recorded.
Refusing to re-found while any `'stacked'` member existed made that
ordering a PERMANENT deadlock: a member becomes `'integrated'` only
through the founding merge, a `corrections_required` founder can never
drive that merge, `release` refuses for the identical reason, and intake
correctly refuses the corrected same-branch candidate until redesignate
has run. The operator chose the second escape the packet offered: a
corrected CUMULATIVE head is re-founded while the existing member ledger
is atomically RETAINED and re-proven.

In ONE `BEGIN IMMEDIATE` transaction `redesignate` requires a live
designation for exactly `N` that is `'accepting'` -- or (Sol correction
d3b8d453) `'finalizing'` while its bound founding review is NOT approved,
or absent, in which case this call is the durable transition BACK to
`'accepting'`: it clears `finalized_head_sha`, returns the row to
`'accepting'` under the same compare-and-set, and retains and re-proves
every member exactly as the accepting path does. That is the recovery for
an aggregate that reached `'finalizing'` without an approved founder
(possible only before `finalize` grew its founding-authority fence, or
when the bound founder stopped being approved afterwards -- a founding
merge refused at the GitHub boundary leaves it `'blocked'`): with a
member `'stacked'`, `release` refuses and, before this correction, so did
this method. A `'finalizing'` aggregate whose bound founder IS approved
still refuses -- that approval authorized an exact head, so the
designation is released, never re-founded -- and `'settling'` /
`'closed'` always refuse. It then compare-and-sets `revision == REV`, refuses while a combined-head publication INTENT is pending (the
Merger may be pushing that head to this very branch, so the tracked
prior head is not knowable until `aggregate-pr reconcile` has resolved
it -- retryable, never terminal), refuses when a review EXISTS for the
prior founding candidate and is not `corrections_required`, `superseded`,
`blocked` or -- Sol correction d68e2f38 -- `stale` (an `approved` founder
is merely fenced pending `finalize` and is never re-founded out from
under its approval; NO review at all is not a refusal -- once a member
has stacked, the founding candidate is no longer the pull request's head
and can never enter review through it, so refusing there left exactly the
both-refusing state this correction forbids), re-proves the LIVE pull
request (open, based on the
integration branch, still on the tracked branch, head exactly `SHA`),
and proves with REAL git that `SHA` is CUMULATIVE: the tracked `head_sha`
-- which already carries the founder and every stacked member -- must be
an ancestor of (or equal to) it, and every `'stacked'` member's own
recorded `stacked_head_sha` must be too. A corrected head that drops a
reviewed member is refused with `AggregatePrNotCumulative` and ZERO
writes.

An admitted-but-unreviewed stack wake, an approved `stack_state='pending'`
review and a recorded `'stacked'` member are NO LONGER refusals. They are
retained obligations of the SAME designation, and re-proving them is what
this method does.

It then sets `founding_candidate_sha = SHA`, CLEARS `founding_review_id`
(filled atomically again by `record_verdict_in` when the corrected
candidate's review row is inserted), advances the tracked `head_sha` to
`SHA`, clears `finalized_head_sha`, advances `revision`, leaves
`designation_revision` UNCHANGED, leaves every member `'stacked'`, and
journals `aggregate_pr.refounded` with the prior STATE, the prior and new
founder, the prior and new head, and every retained member. An identical
replay -- the aggregate is already `'accepting'` at exactly this founding
candidate and head -- is a true no-op; a `'finalizing'` row at that same
SHA is NOT a replay, because it still owes the transition back to
`'accepting'`.

Because `designation_revision` holds, every admitted wake, pending review
and stacked member bound to it stays valid across the correction:
`consume_admitted_binding` still consumes the retained binding, and
`prepare`'s binding compare-and-set still matches. Only the head
`revision` advances, so a `prepare` still holding the older value loses
with `AggregatePrRevisionStale` and zero writes and is simply re-run.
`CodexMerger.admit_wake`'s compare-and-set includes the tracked
`head_sha`, so an admission racing a redesignate LOSES retryably -- the
wake stays `'delivered'`, nothing is written, and re-proving it yields
the corrected head under the same designation revision.

**`release` is not the recovery path.** It still refuses while any member
is `'stacked'`, because releasing around an independently reviewed member
strands it with no aggregate incorporation path and no own-PR merge.
Re-founding is the recovery path; `release` retires a designation that
owes nothing.

#### The founding-state matrix (Sol correction d68e2f38)

`redesignate_founder` decides on exactly two durable facts: the
aggregate's own lifecycle `state`, and the state of the review (if any)
that owns the aggregate's current `founding_candidate_sha`. The whole
decision is this table, and `tests/test_merge.py::
test_redesignate_founding_state_matrix` is it, row for row.

| aggregate | founding review | outcome |
| --- | --- | --- |
| `accepting` | none yet | re-founds; ledger retained |
| `accepting` | `corrections_required` / `superseded` / `blocked` | re-founds; ledger retained |
| `accepting` | `stale` | re-founds; ledger retained |
| `accepting` | `approved` | `AggregatePrConflict` -- the approval is fenced pending `finalize`, never re-founded out from under |
| `accepting` | `merged` / `externally_integrated` | `AggregatePrConflict` -- already landed |
| `accepting` | `reconciliation_required` | **`AggregateReconciliationHold`** -- operator-only; `hermes integration-reconcile` |
| `finalizing` | none yet | recovers to `accepting`; ledger retained |
| `finalizing` | `corrections_required` / `superseded` / `blocked` | recovers to `accepting`; ledger retained |
| `finalizing` | `stale` | recovers to `accepting`; ledger retained |
| `finalizing` | `approved` and exactly bound | `AggregatePrConflict` -- that approval authorized an exact head; `release` it, never re-found |
| `finalizing` | `reconciliation_required` | **`AggregateReconciliationHold`** -- operator-only; `hermes integration-reconcile` |
| `settling` | any | **`AggregateReconciliationHold`** -- the founding merge LANDED; only member settlement is owed (`merge-settle`, plus `aggregate-pr reconcile` for an unresolved intent) |
| `closed` / none | any | `AggregatePrNotDesignated` |

Every "re-founds" row is subject, unchanged, to every other proof this
method already owed: no pending publication intent, `expected_revision`
still current, the LIVE pull request open / on the tracked branch / based
on the integration branch / at exactly the corrected SHA, and the
corrected SHA proven CUMULATIVE with real git over the tracked head AND
over every `'stacked'` member's own recorded `stacked_head_sha`. Every
refusal row is byte-for-byte zero-write, including the journal.

`'stale'` belongs with the recoverable rows for one reason, and it is the
reason the whole table turns on: **no mutation boundary was crossed.**
`_drive_merge` reads the live pull request, finds its head is no longer
the authorized combined head, calls GitHub's merge endpoint ZERO times,
and transitions the founding review to `'stale'`
(`reviews.py`'s "pull request no longer matches the approved candidate").
Nothing landed, so nothing is dropped by succeeding it. The two
`AggregateReconciliationHold` rows are exactly the complement: a
`reconciliation_required` founder got that state from a merge attempt
that DID cross the boundary and could not prove what happened, and a
`'settling'` aggregate's founding merge demonstrably landed. Those two
are refused by NAME -- a distinct exception type and a message naming the
supported operator verb -- rather than being folded into the generic
"only a ... founding review may be succeeded" refusal, so an operator is
never left retrying a verb that will never work.

Because only an `approved` review ever reaches the `'stale'` transition
at all, and an `approved` founder is exactly the one re-founding always
refuses, the inverse race is structurally impossible: a re-designation
that arrives BEFORE the drive's `'stale'` write is refused (zero writes,
and the drive's own transition is unaffected), and one that arrives after
it succeeds. Both transitions are single `BEGIN IMMEDIATE`
compare-and-sets on their own rows, so SQLite serialization yields
exactly one winner and neither ordering strands the aggregate or loses a
stacked member.

One ordering constraint follows from the pull request's own branch being
the founder's only review surface: review the corrected founding
candidate BEFORE stacking anything further on top of it. Once the head
moves past it, that candidate is no longer the pull request's head and
intake refuses it -- which is precisely why an unreviewed founding
candidate must remain re-foundable.

### 2. Candidate admission: queue admission, then integration binding

INFRA-372: candidate admission is two boundaries with different
authority, never one. **Queue admission** runs at candidate-submit,
before the candidate is even durably enqueued. **Integration admission**
runs later, when the Merger actually admits the candidate for review --
at turn time and again at settlement -- and it alone binds a stack
member. A candidate that is durably enqueued has proven only that it
may WAIT; it has proven nothing yet about stack membership.

#### Queue admission (candidate-submit)

`GitHubIntakeGate.validate_enqueue` (called through
`review_intake.CompositeIntakeGate.validate_enqueue`, from
`emission.CandidateEmitter._intake`) reuses every STRUCTURAL check
`validate` runs and shares its wording: at most one open pull request
toward the integration branch (`_open_project_pull` -- more than one is
always `CandidateRejected`, regardless of stacking), and, when that open
pull request IS the candidate's own branch, the exact same own-PR
identity proof `validate` runs (`_validate_own_pull`, including the
founding-authority re-proof -- `AggregatePrHeadDrifted` /
`AggregateFoundingSuccessorRequired` -- when that branch is itself the
designated aggregate).

When the open pull request's branch differs from the candidate's own,
queue admission does NOT re-prove the full aggregate identity or base
ancestry a stack membership needs -- that proof belongs to integration
admission alone:

- no aggregate designation in any LIVE state (`'accepting'`,
  `'finalizing'` or `'settling'` -- `AGGREGATE_LIVE_STATES`) names that
  exact pull request: the slot is occupied by an unrelated candidate.
  INFRA-404: that is a fact about the SLOT, not the candidate, so queue
  admission RETURNS a typed `EnqueueWait` (`queued_open_pull_request`,
  naming the occupying pull request) instead of raising
  `OpenPullRequestOccupied` -- the candidate is registered exactly as a
  clear one is and the Reviewer's release and publication step waits
  for the slot (see `docs/operations/candidate-queue.md`);
- a LIVE aggregate designation, in ANY of those three states, names that
  pull request: the candidate is admitted for durable ENQUEUE as a stack
  candidate awaiting the aggregate. Queue admission never returns a real
  `StackAdmissionBinding` here -- it proves eligibility to wait, never
  membership; the binding is produced only later, by integration
  admission;
- a LIVE CI-repair custody row (`'accepting'` or `'finalizing'` --
  `REPAIR_OPEN_STATES`, resolved through the same
  `custody_target_for_pull` integration admission uses since INFRA-375)
  names that pull request: the candidate is admitted for durable ENQUEUE
  behind the corrective pull request on exactly the terms above, so
  queue admission and integration admission never disagree about which
  open pull request a candidate may wait behind.

Durable effects of a clear queue admission (`emission.CandidateEmitter.
emit`): the candidate's immutable manifest is written before intake
runs (a refused candidate leaves it orphaned rather than reused);
implementer provenance is captured and gated; any named lead correction
is sealed and its reservation retired at this same durable point,
whether the candidate goes on to be dispatched or only queued; and then
`codex_queue.CodexQueueDelivery.deliver` durably registers the wake
(`register_wake`) -- that row IS the queue. A registration that wins the
one-candidate-at-a-time reviewer slot (INFRA-221) reports
`delivered=True`; one that does not reports
`delivered=False`/`reason="candidate_queued"`, exactly the same outcome
whether the candidate is queued behind an active review on its OWN
branch or behind one on a different branch as a stack candidate -- the
one-reviewer-at-a-time gate is orthogonal to aggregate stacking. A
replay of the identical candidate (the same immutable manifest) is a
zero-duplicate no-op: the existing manifest and wake row are reused,
never re-registered and never re-retired.

Every other refusal `validate_enqueue` can raise is typed exactly as
`validate`'s own structural checks: a closed or draft pull request, a
retargeted base, a moved head branch, a foreign head/base repository or
an uncleanly mergeable OWN pull request is `CandidateRejected`. An
UNCOMPUTED mergeability on the candidate's own pull request is decided
last and, since INFRA-404, is the second queued wait
(`queued_mergeability_unknown`): mergeability is an integration-time
fact `validate` re-proves before any approval or merge, where
`PullRequestMergeabilityUnknown` stays the ordinary self-resolving wait.

#### Integration admission (turn time and settlement) -- unchanged

`GitHubIntakeGate.validate`, run by `review_intake.CandidateAdmission`
(`submit_review` prevalidation and `_settle_wake`), is unchanged for
every project that has never designated an aggregate PR, and unchanged
in what it proves for one that has. For a candidate on the aggregate
pull request's OWN branch the existing exact-head "own PR" checks still
apply, but they are no longer the WHOLE judgement (Sol correction
ad0a8238 packet 1): when that one open pull request IS this project's
live designated aggregate, the gate first re-proves, read-only and with
zero durable writes,

- that the LIVE pull-request head is still exactly the head the
  aggregate row tracks. Any other head on that branch is refused
  (`AggregatePrHeadDrifted`) and is NEVER admitted as an ordinary
  exact-head review -- not a corrected founder, not a force-push, not
  anything; and
- that this head is the aggregate's FOUNDING candidate. A head that is
  the tracked head but not the founding candidate is refused
  (`AggregateFoundingSuccessorRequired`), and the refusal names
  `aggregate-pr redesignate`.

Both are ordinary, self-resolving waits -- one supported Merger command
clears them -- so intake classifies them `blocked_aggregate_authority`
and never files a coordinator action.

When the branch differs, the gate looks for an OPEN aggregate
designation naming that exact pull request AND currently `'accepting'`
(`_designated_aggregate_pr`) -- only an accepting aggregate admits and
binds a new stack member:

- none designated, or designated but not currently `'accepting'` (a
  `'finalizing'` or `'settling'` aggregate, which queue admission is
  willing to enqueue behind but integration admission is not):
  `OpenPullRequestOccupied`, byte-for-byte the prior behavior;
- designated and `'accepting'`: the gate re-proves the **full live
  pull-request identity** exactly as the own-PR path does -- open,
  non-draft, head and base both in the project repository, base == the
  configured integration branch, head branch still the tracked one,
  live head == the tracked `head_sha`, and cleanly mergeable -- and only
  then proves, read-only against a real local checkout, that the
  candidate's base commit is an ancestor of the aggregate head or of the
  integration branch.

It then RETURNS the immutable `StackAdmissionBinding`
`{aggregate_pr_number, aggregate_revision (the designation revision),
aggregate_head_sha}`, and (Sol correction b0507ba1 packet 2)
`CodexMerger.admit_wake` PERSISTS that triple onto the admitted wake
row, inside the very compare-and-swap that admits it. A crash between
wake admission and review insertion therefore leaves the binding
durable. A replay of an already-admitted wake reads this same durable
binding back rather than re-deriving it, so no duplicate binding or
duplicate stack member is ever produced.

Every later consumer reads exactly those columns through
`merge.consume_admitted_binding`: `_settle_wake`, `submit_review`'s
prevalidation for an already-admitted wake, and through them
`ReviewService.record_verdict_in`, which persists `stack_state='pending'`,
`aggregate_pr_number` and `aggregate_revision` verbatim. A
branch-mismatched candidate with NO durable binding, and a binding that
does not name the live designation, both REFUSE with zero durable writes
(`StackBindingUnavailable`) rather than re-proving the candidate into
whichever designation happens to be open.

Refusals, each in its own vocabulary: a closed or draft pull request, a
retargeted base, a moved head branch, a foreign head/base repository and
an uncleanly mergeable pull request are structural `CandidateRejected`s;
`PullRequestMergeabilityUnknown` (GitHub has not recomputed) and
`StackBaseUnproven` (base not yet reachable, or the live head is ahead
of the tracked head -- exactly the window between `prepare`/push and
`stack`) are ordinary self-resolving waits that never file a coordinator
action.

#### The fate of a durably-queued candidate

Integration admission always re-reads the LIVE aggregate row at the
moment it runs; it never trusts what queue admission observed. So a
candidate's fate follows whatever is live when its turn actually
arrives, not whatever was live when it was enqueued:

- **`'accepting'`**: integration admission succeeds -- the candidate is
  admitted as a stack member, in the order the one-candidate-at-a-time
  reviewer slot releases each queued wake, exactly as
  `test_queued_candidates_admit_approve_and_stack_in_serialized_order`
  drives all three of INFRA-372's stranded candidates through real
  `CandidateAdmission.admit` and `prepare`/push/`stack`, in order.
- **`'finalizing'` or `'settling'`**: integration admission refuses
  typed (`OpenPullRequestOccupied`) with zero durable writes -- the same
  refusal as no designation at all, per the `'accepting'`-only read
  above. The wake stays exactly as queue admission left it (durably
  registered, `delivered`/`queued`, never re-enqueued and never
  rejected), and the identical candidate is simply re-evaluated the next
  time it is redelivered, exactly as
  `test_candidate_queued_during_finalizing_and_settling_reaches_admissible_fate`
  proves across both states with zero additional `reviews` rows written
  either time.

  INFRA-372 correction: this typed `OpenPullRequestOccupied` (and its
  branch-mismatch sibling `StackBaseUnproven`, the aggregate-head
  mid-publication window between `prepare`/push and `stack`) is an
  ordinary, self-resolving wait -- never a structural defect in this
  candidate -- and `MergerTurnService.submit_review`'s OWN prevalidation
  (both the `prove_stack_admission` pre-fetch and the settlement-
  mirroring `validate_only` dry run immediately before persistence) must
  agree with that classification exactly as `_settle_wake`'s generic
  `CandidateRejected` handler already does (the retryable
  `admission_race` outcome). Before this correction, prevalidation
  passed through only `MergeWindowExhausted`/`PriorMergeFailed` and
  converted every other `CandidateRejected` -- including this one --
  into a terminal `SubmissionRejected`, so a real reviewer approval of a
  legitimately queued candidate was bounced as a hard rejection during
  an ordinary `'accepting'` -> `'finalizing'`/`'settling'` transition.
  Now the verdict is durably persisted and settlement is deferred
  instead: the outcome is `admission_race`, the wake stays exactly
  `'delivered'`, the `submitted_verdicts` row stays `'submitted'` (never
  terminally recorded -- `_is_settling_outcome` excludes
  `admission_race` on purpose), and a replay of the identical submission
  is idempotent. Once the aggregate is admissible again the SAME
  verdict -- never resubmitted -- settles exactly once, with one review
  row and the wake completing. `AggregateAuthorityRequired` (raised only
  on the SAME-BRANCH path, when this candidate IS the aggregate's own
  live pull request but not its authority-bound founder) is
  deliberately NOT included in this deferral: an out-of-band branch
  hijack or an unredesignated corrected founder must still refuse hard,
  with zero writes, exactly as
  `test_out_of_band_same_branch_head_replacement_never_merges` and
  `test_corrected_founder_merges_only_through_redesignate_and_finalize`
  pin. See
  `test_self_resolving_aggregate_wait_defers_an_approved_verdict_not_rejects_it`
  and
  `test_structural_rejection_still_raises_during_a_self_resolving_wait`
  (both `tests/test_merger_turns.py`) for the `submit_review`-level
  proof, including that a genuinely structural rejection (incomplete
  provenance, in that test) still raises `SubmissionRejected` with zero
  writes in the same window.
- **released**: `AggregatePrCoordinator.release` advances
  `designation_revision` and moves the row to `'closed'`; the pull
  request itself is not necessarily closed by that alone, so a queued
  candidate whose branch still differs from the (now unrelated) open
  pull request's own branch is refused exactly as the no-designation
  case above. If and when that pull request also closes, `_open_project_pull`
  finds no open pull request at all, and the SAME queued candidate
  reaches the fate below.
- **re-designated**: `aggregate-pr redesignate` (a corrected founder on
  the SAME branch) leaves `designation_revision` and `pr_number`
  unchanged and returns the row to `'accepting'`; a stack candidate
  queued behind it is unaffected by the founder correction and is
  simply re-proven, on its next admission attempt, against whichever
  identity is live then.
- **no open pull request at all** (the aggregate's own pull request has
  since merged and closed): `_open_project_pull` returns `None` and
  `validate` returns early with no binding -- the queued candidate is
  admitted as an ORDINARY own-branch candidate, never a stack member,
  exactly as `test_candidate_queued_during_finalizing_and_settling_
  reaches_admissible_fate` proves once `resume_settlements` closes the
  aggregate and its pull request is genuinely no longer open.

### 3. Independent review -- through the ordinary submit path

`MergerTurnService.submit_review` prevalidation and the settlement-time
validation in `_settle_wake` both take a first-class STACK-MEMBER
branch, decided by the same shared proof the intake gate uses: when the
project has an open aggregate designation whose branch is not this
candidate's, own-branch pull-request discovery is **skipped entirely**
(a stack member has no pull request of its own, and the contract forbids
opening one) and the immutable GitHub identity bound to the approval is
the aggregate pull request the system itself proved. The ordinary
exact-own-PR path is byte-for-byte unchanged for every other candidate.

`ReviewService.complete_review` persists the approval and, for a stack
member, does NOT call `merge_approved`. `merge_approved` itself carries
THE fence: a review whose `stack_state` is `'pending'` or `'stacked'` is
never claimed and never driven.

Sol correction ad0a8238 packet 1 widens the aggregate half of that fence
from "the review id the aggregate stored" to "every review that TARGETS
this aggregate pull request". `_aggregate_settlement_fence` -- shared by
`complete_review`, `merge_approved`, `_drive_merge` and the final
mutation boundary -- reads the live aggregate row for the review's own
`(project_key, repository, pr_number)` and decides:

- no live aggregate: `None`, byte-for-byte the prior behavior;
- a stack member of that aggregate: left to the `stack_state` fence;
- any other review that is not the CURRENTLY bound founder -- proven by
  review id OR by `reviewed_sha == founding_candidate_sha`, the two
  durable spellings of one fact -- is refused with
  `reviews.AGGREGATE_NON_MEMBER`;
- the bound founder while the aggregate is `'accepting'`:
  `reviews.AGGREGATE_ACCEPTING`, as before.

The founder therefore merges only in `'finalizing'`, and only when the
live pull-request head, `finalized_head_sha` and the tracked `head_sha`
are all the same commit. That whole judgement is re-proven a final time
immediately before the GitHub merge call, against a FRESH read of the
aggregate row, so a `release`, `redesignate`, `finalize`, `stack` or
admission that commits after the earlier checks still merges nothing.
`designate` additionally now binds `founding_review_id` only from a
review that reviewed EXACTLY the pull request's live head, so the
founding review id and the founding candidate SHA can never name
different commits. Every settlement-resume entry in the
system converges on that method -- daemon startup and reopen
(`MergerSession._recover`), every `MergerTurnService` intake-boundary
resume, and the `merge-settle` CLI -- so all of them are fenced at once;
`_drive_merge` repeats the fence as defence in depth. A member
integrates only through `settle_stacked_members`, under its own claim.

### 4. `aggregate-pr prepare --project P --pr N --candidate SHA --combined-head SHA --expected-revision REV [--renewed-review ID] --json`

Publication is serialized HERE, ahead of any remote mutation. In ONE
transaction `prepare`:

1. requires an open designation for exactly `N`;
2. refuses when another publication intent is already pending (an
   identical replay of the caller's own intent is a no-op);
3. compares-and-sets `revision == REV` (`AggregatePrRevisionStale`);
4. re-proves the full live pull-request identity, and that the LIVE head
   still equals the tracked prior head (`AggregatePrHeadDrift`);
5. proves with REAL git that the tracked prior head is an ANCESTOR of
   the proposed combined head -- Sol correction b0507ba1 packet 3's
   cumulative rule -- refusing `AggregatePrNotCumulative` before any
   intent row is written and therefore before the Merger is ever told to
   push. `stack` and `reconcile` re-prove the identical relation, from
   the intent's own recorded `intent_prior_head_sha`, before the tracked
   head is advanced, so the head is never advanced merely because the
   newest candidate is contained. The rule is STRICT for a renewed
   (rewritten) incorporation too: a renewal replaces one member's
   content, never the prior head that carries the founder and every
   other member;
5. compares-and-sets the candidate's admission binding -- review
   `approved` and unmerged, `stack_state='pending'`,
   `aggregate_pr_number == N`, `aggregate_revision ==` the current
   `designation_revision` (`StackMemberRejected` on any mismatch, with
   zero writes: an ordinary or FOUNDING approved review, a review bound
   to another pull request, and a binding taken under a released or
   re-designated aggregate are all refused);
6. decides the incorporation kind from the local checkout, and
7. records `intent_state='pending'` with the prior head, the intended
   head, the candidate and the review.

A second `prepare` racing from the same revision therefore LOSES with
zero writes, before it can overwrite the remote head.

**Rewritten incorporation.** A candidate that is not an ancestor of the
combined head is a conflict-resolved REWRITE and is refused outright
unless `--renewed-review` names an approved, stack-pending review, bound
to this same aggregate designation, for the same issue, whose own
reviewed SHA is proven contained in the combined head. A rework failure
therefore leaves zero falsely stackable or integrable state: nothing is
prepared, nothing is stacked, the head is not advanced, and the CLI
exits non-zero. There is no catch-all that reports a failure and still
exits 0.

### 5. The Merger pushes

Only after `prepare` succeeds. `prompts/codex-merger.md` states the
order as prepare -> push -> stack and never any other, and instructs the
Merger to push nothing at all when prepare refuses.

### 6. `aggregate-pr stack --project P --pr N --candidate SHA --combined-head SHA --json`

Requires a PENDING intent for exactly this candidate and combined head
(`AggregatePrConflict` otherwise -- the head is never published without
one), then probes the LIVE remote pull-request head:

- live head == the intent's head: the push landed. In ONE transaction
  the identity is re-proven against the new head, the member is recorded
  at the next position, `reviews.stack_state` becomes `'stacked'`, the
  aggregate `head_sha`/`revision` advance, and the intent is cleared.
- live head == the intent's PRIOR head: `AggregatePrPushUnlanded`. The
  push never happened; the intent is KEPT so the identical push/stack
  pair can be retried, and nothing is mutated.
- anything else: `AggregatePrHeadDrift`, with no mutation at all.

A replay naming the identical candidate and combined head after the
member is recorded is a no-op returning the existing member; a different
combined head for an already-stacked candidate is `AggregatePrConflict`.

For a rewritten incorporation the member is recorded for the RENEWED
review's candidate, and in the SAME transaction the old member is marked
`'superseded'` exactly once (`superseded_by_candidate_sha` naming the
renewal) and the original review's `stack_state` becomes `'superseded'`
(with its `state` compare-and-set to `'superseded'` if the ordinary
review state machine has not already retired it). The original approval
is never left integrable.

### 7. The founding merge

`_drive_merge` substitutes the tracked combined head for a review's own
`reviewed_sha` **only** when the driving `review_id` equals the
aggregate row's `founding_review_id`. Every existing check is unchanged
in shape -- exact pull-request-head binding, the `'stale'` transition on
any mismatch, the GitHub mutation's `expected_head_sha` -- simply
evaluated against the tracked combined head. A live head that has moved
past the tracked one goes `'stale'` and merges nothing.

### 8. Settlement

At the founding merge the **landing proof** is recorded on the aggregate
row, proven with real git: either the combined head is an ancestor of
(or equal to) the merge SHA (`combined_head_reachable` -- a merge commit,
fast-forward or rebase), or the merge commit's tree is byte-identical to
the combined head's tree (`combined_tree_equivalent` -- a GitHub SQUASH,
whose only parent is the integration base and which therefore never has
the pull request head as an ancestor). Neither proof holding settles
nothing and leaves the row `'settling'`.

`settle_stacked_members` then proves each member's recorded
`stacked_head_sha` is an ancestor of, or exactly equal to, the LANDED
COMBINED HEAD -- never the squash commit -- and integrates it exactly
once through `_finish_proven_transition`, the identical CAS, receipt and
post-merge-projection tail a direct merge uses, so each stacked issue
completes through its own completion gate exactly once. The CI window's
merge ledger is recorded once, by the founding review. `'superseded'`
members are skipped entirely. A member that cannot be proven is left
`'stacked'`.

The aggregate row moves to `'closed'` only when NO member is still
`'stacked'`; otherwise it stays `'settling'` -- durable and recoverable
-- instead of closing around residue.

### 9. `aggregate-pr reconcile --project P --json` and the production cadence

`AggregatePrCoordinator.reconcile` resolves every publication crash
window from live remote plus local state, idempotently:

- pending intent, remote == the prior head: the push never landed --
  clear the intent, leave the tracked head and revision untouched
  (`intent_cleared`);
- pending intent, remote == the intent head: the push landed but the
  process died before `stack` -- complete exactly what `stack` would
  have (`intent_completed`);
- anything else: SUPERSEDE the intent (INFRA-445; the CI-repair custody
  twin since INFRA-480) -- the push is leased against the prior head, so
  it can no longer land. Clear it exactly as the never-pushed case does,
  leave the tracked head and revision untouched, and report
  `intent_superseded` naming the command that clears what remains
  (`merge.moved_branch_next_step`). Only a pending EXCLUSION rebuild still
  reports `head_drift` and stays pending, naming its `aggregate-pr
  exclude` replay.

`AggregatePrCoordinator.release` -- and the aggregate's own closure --
refuses while ANY nonterminal bound obligation exists: an admitted stack
wake that has not been reviewed, an approved review still in
`stack_state='pending'`, a pending publication intent, or a recorded
member still `'stacked'`. That is deliberate and unchanged by Sol
correction 18c2b69e: `release` is NOT the recovery path for a corrected
founder, because it drops the designation (and with it the member
ledger's only incorporation path). `redesignate` is. Before Sol correction b0507ba1 packet 2 only
the last of those was counted, which is exactly how an admitted or
approved-pending candidate could be released around and left with no
aggregate incorporation path and no own-PR merge.

`ReviewService.reconcile_stacked_candidates` is the other half -- the
local convergence of an interrupted member settlement. It rides
`resume_settlements`, the ONE boundary every production recovery entry
crosses (daemon startup and reopen, every intake-boundary resume, and
`merge-settle`), and is additionally driven once per project by the
periodic `CiSettlementTick` pass, fail-soft.
`MergerTurnService.reconcile_stacked_candidates` is a thin delegation to
it, so there is exactly one implementation.

## Verified (Sol correction d68e2f38)

`tests/test_merger_turns.py` drives the packet through the REAL
`MergerTurnService.submit_review` path and the supported `aggregate-pr`
service methods over a REAL, disposable git repository, with no direct
`record_verdict` call and no SQL-seeded review row:

- the supported post-finalize head-drift path end to end: the founder
  approved, member one approved and STACKED, `finalize` authorizing the
  exact cumulative combined head, then the aggregate branch's live head
  moved to the corrected founding candidate. The production merge drive
  observes the drift, calls GitHub's merge endpoint ZERO times, and marks
  the founding review `'stale'` -- Sol's terminal tuple
  `('finalizing', 'stale', ['stacked'])`, reached through production
  paths. `release` refuses "stacked but unmerged"; `redesignate_founder`
  returns the row to `'accepting'` with `finalized_head_sha` cleared, the
  founder binding cleared for the corrected review to fill,
  `designation_revision` unchanged, the member retained with its recorded
  `stacked_head_sha` intact and re-proven against real git, and
  `aggregate_pr.refounded` journalled with the prior state and every
  retained member head;
- the same scenario continued to the end: the corrected founding
  candidate admitted on the pull request's OWN branch, approved through
  `submit_review`, still fenced while accepting, `finalize` authorizing
  exactly that head, a REAL squash landing, and the founder and the
  RETAINED member settling exactly once each (one `merge.proven` per
  review, idempotent under every further recovery entry) with the
  aggregate closing and the stale original founder never merging
  anything;
- the race, with the re-founding committing on a SECOND `Database` over
  the same file and a hook interposed inside the merge drive's own read
  sequence: a re-founding that lands in that gap BEFORE the drive's
  `'stale'` write is refused with zero writes (the approved finalizing
  founder stays protected even under the race) and the drive's own
  transition proceeds untouched; the identical call AFTER the committed
  `'stale'` write succeeds, and the first connection reads back exactly
  the committed row; a merge drive that runs after the committed
  re-founding, with the live head moved BACK to the old authorized
  combined head, refuses to merge it, never re-marks the replaced
  founder, and leaves the member ledger byte-identical; and the aggregate
  then completes normally. After every ordering, a direct query over the
  durable tables proves no `'finalizing'` aggregate retains a `'stacked'`
  member while its founding review is in a state that neither `release`
  nor `redesignate_founder` can recover.

`tests/test_merge.py` pins the founding-state MATRIX above row for row at
the coordinator boundary, with a stacked member present throughout: every
recoverable row returns to `'accepting'` with the ledger retained,
`designation_revision` unchanged and the member's admission binding still
naming the live designation revision; every refusal row is byte-for-byte
zero-write (the aggregate row, the ledger and the journal length); and
the two operator-only reconciliation holds raise the distinct
`AggregateReconciliationHold` naming their own supported verb, never the
generic "only a ... may be succeeded" message.

## Verified (Sol correction d3b8d453)

`tests/test_merger_turns.py` drives the packet through the REAL
`MergerTurnService.submit_review` path and the supported `aggregate-pr`
service methods over a REAL, disposable git repository, with no direct
`record_verdict` call and no SQL-seeded review row:

- finalization attempted with NO founding review (an early designation,
  and again after a `corrections_required` founding verdict, which binds
  no pull request of its own and therefore never becomes the founding
  review id) and with a `blocked` bound founding review (an approval
  whose own merge GitHub refused, bound by a later `designate`): each
  refuses, and a byte-for-byte snapshot of the aggregate row, the member
  ledger, every review row and the journal length is unchanged across the
  refusal;
- the exact approved founder bound by `record_verdict_in` authorizes
  finalization at the tracked CUMULATIVE head; a founding review id that
  names nothing, a founding candidate SHA the bound review never
  approved, and a bound review that is a STACK MEMBER of this same
  aggregate each refuse with zero writes, and the same call succeeds the
  moment the real binding is restored;
- Sol's reproduction end to end: designate an unreviewed founder, stack a
  member, re-found at a cumulative corrected head, attempt the premature
  finalization (refused, zero writes, `release` still refusing "stacked
  but unmerged" -- so the aggregate stays accepting), return
  `corrections_required` for that corrected founder through
  `submit_review`, prove a SECOND re-founding is still available with the
  member retained and re-proven, approve the final founder, finalize,
  merge, and settle the founder and the retained member exactly once each
  with the aggregate closing;
- the race matrix on a SECOND database connection over the same file,
  with the transaction hook interposed between the admission's read-only
  proof and its durable compare-and-set: a finalization committed before
  the founding verdict row exists LOSES with zero writes; the committed
  correction is then SEEN by a later finalization on either connection,
  which refuses; only the committed exact approval lets a finalization
  win; and nothing recorded afterwards rebinds the founding identity --
  after every ordering, `finalizing` with an absent, missing,
  non-`approved` or stale-SHA founding review is proven UNREACHABLE by a
  direct query over the durable tables;
- the transition back: a founding merge refused at the GitHub boundary
  leaves the founder `'blocked'` while the aggregate is `'finalizing'`
  with a member `'stacked'` -- Sol's terminal tuple, reached through
  production paths. `release` refuses; `redesignate` returns the row to
  `'accepting'` with `finalized_head_sha` cleared and the member retained
  and re-proven; and the recovered aggregate then completes normally.
  While that founder is still APPROVED, `redesignate` refuses.

`tests/test_merge.py` pins the fence axis by axis at the coordinator
boundary, including the shapes only a corrupted row could produce: every
non-approved state, a stale reviewed SHA, a foreign repository, pull
request or branch, a missing review row, and a stack member; plus the
`'finalizing'` -> `'accepting'` recovery and its refusal for an approved
founder.

## Verified (Sol correction 18c2b69e)

`tests/test_merger_turns.py` drives the packet end to end through the
REAL `MergerTurnService.submit_review` path and the supported
`aggregate-pr` service methods over a REAL, disposable git repository,
with no direct `record_verdict` call and no SQL-seeded review row:

- the whole recovery workflow -- an early designation, a
  `corrections_required` founding verdict, then a member admitted,
  approved and STACKED while the founder is still corrected, reaching the
  exact state Sol reproduced (`release` refuses, "stacked but unmerged");
  a `redesignate` to the corrected CUMULATIVE head that retains the
  member ledger and keeps `designation_revision`; the corrected founder
  admitted on the aggregate's own branch and approved through
  `submit_review`, still fenced while accepting; and `finalize`
  authorizing exactly that head, whose REAL squash landing settles the
  founder and the member exactly once each, with the aggregate closing;
- the race matrix, with the re-designation committing on a SECOND
  database connection over the same file and a transaction hook
  interposed between `CandidateAdmission._run_checks` and
  `CodexMerger.admit_wake`: a pending publication intent blocks
  `redesignate` retryably and `reconcile` CANCELS it; a `prepare` holding
  the pre-refound `revision` loses with zero writes and the identical
  publication then succeeds and stacks; with that member stacked
  `release` refuses while `redesignate` does not, and a non-cumulative
  corrected head is still refused with zero writes; a `redesignate` that
  wins the admission race leaves the wake `'delivered'` and retryable
  with no stack columns written, and re-proving it yields the corrected
  head under the SAME designation revision; and the inverse ordering,
  where the admission commits first, no longer refuses the re-founding
  and leaves that binding still consumable afterwards;
- the chosen policy's own obligation -- members remain admissible before
  the founder is approved, so they must never strand: a member admitted
  and approved under a `corrections_required` founder publishes and
  stacks against the corrected head under the SAME `designation_revision`
  after the re-founding, and settles with it.

`tests/test_merge.py` pins the unit-level refusals and retentions: an
approved `stack_state='pending'` member is RETAINED (not refused) and
keeps a binding naming the live designation revision; a pending
publication intent is the one remaining obligation refusal and names
`aggregate-pr reconcile`; a corrected head that drops the tracked
aggregate head, and one that drops a stacked member's own recorded
combined head, are both refused with zero writes; and a cumulative
corrected head retains the ledger, journals the retained member SHAs, and
leaves `designation_revision` unchanged while `release` still refuses.

## Verified (Sol correction ad0a8238)

`tests/test_merger_turns.py` drives packet 1 end to end through the REAL
`MergerTurnService.submit_review` path and the supported `aggregate-pr`
service methods over a REAL, disposable git repository, with no direct
`record_verdict` call and no SQL-seeded review row: the founder
designated and returned `corrections_required`; the aggregate branch
moved to the CORRECTED candidate and refused at BOTH boundaries (the
emission intake gate, composed exactly as `merge_flow` composes it, and
the turn-time `submit_review` prevalidation) with zero durable writes,
no merge effect and an unchanged tracked head and revisions; every
startup / intake-boundary / merge-settle reconciliation entry run between
each step; then `redesignate`, the corrected approval recorded and still
fenced, and only `finalize` authorizing that exact corrected head to
merge -- proven against a REAL squash landing. An out-of-band same-branch
head replacement is refused the same way, before finalization and after
it. And a stale approved review that still owns the aggregate pull
request's number, but is no longer its bound founding candidate, is
refused at `merge_approved`, at `_drive_merge` and through every
reconciliation entry, both while accepting and while finalizing.

`tests/test_stacked_candidates.py` pins packet 2's races with a REAL
second database connection over the same file and a transaction hook
interposed between `CandidateAdmission._run_checks` and
`CodexMerger.admit_wake`: a `release` committed in that gap makes the
admission lose with no stack columns, no state transition and the wake
still `delivered` -- and the identical wake is then admitted unchanged
once a designation is live again; a re-designation raced the same way
never commits the old binding and never rebinds the candidate to the
replacement; and the inverse ordering, where the admission commits
first, makes `release` observe the admitted obligation and refuse with
zero designation change. `tests/test_merge.py` pins the own-branch
intake refusals and every `redesignate` refusal (approved founder, stale
revision, live-head mismatch, outstanding obligation) with zero writes.

## Verified (Sol correction b0507ba1)

`tests/test_merger_turns.py` drives the whole corrected lifecycle through
the REAL `MergerTurnService.submit_review` entry point and the supported
`aggregate-pr` service methods over a REAL, disposable git repository,
with no direct `record_verdict` call and no SQL-seeded review row: the
founder from an open pull request through designation and submit-review
with the pull request left open for stacking; two members approved
through submit-review with every startup/intake/merge-settle
reconciliation entry run between each step and nothing merging or
closing before `finalize`; `finalize` then the merge, with the exact
founder and every member settling exactly once; `release` refused with
an admitted stack wake and with an approved `stack_state='pending'`
review, each with zero state change; a restart between admission and
verdict recording the exact pre-crash pull request, designation revision
and admitted head; and a crash after `admit_wake` whose retained binding
is refused, never rebound, once the designation has turned over.

`tests/test_stacked_candidates.py` adds the cumulative-head proofs
against the real repository: a combined head containing the new member
but omitting the tracked prior head refused at `prepare` with no intent
and no push; a second head dropping the first member refused by
`prepare` and `stack` with the tracked head, revision, reviews and
member rows all unchanged; and the valid cumulative chain proven through
an exact `stack` replay and the `reconcile` recovery path, ending in a
real squash landing that settles the founder and both members.

## Verified (Sol correction 23a25779)

`tests/test_stacked_candidates.py` exercises the whole protocol against a
real, disposable temporary git repository and the real `Database`/
`ReviewService`/`CiWindow`/`CandidateAdmission`/`GitHubIntakeGate`
composition, with only GitHub faked: two independently reviewed
candidates stacking and integrating through a REAL `git merge --squash`
commit whose tree equals the combined head but whose ancestry does not
contain it; a stale head never authorizing a merge; every ineligible
aggregate pull request refused at the composed intake boundary; a
released/re-designated aggregate refusing an earlier binding; the
founding review refused as a member with zero writes; all three
publication crash windows (before push, after push before record, after
record) recovered idempotently; two prepares from one revision
serializing before any push; an out-of-band head move plus a `designate`
replay refusing `head_drift`; a rewritten incorporation failing closed
and then a renewed review superseding the old member exactly once; a
member left unproven keeping the aggregate open and recoverable; and a
crash after the founding settle recovered by the real production
recovery entry. `tests/test_merger_turns.py` drives a no-own-PR
candidate's approval through the real `MergerTurnService.submit_review`
path and proves no own-branch discovery and no merge, pending or
stacked, through startup/intake resume and merge-settle.
`tests/test_merge.py`, `tests/test_reviews.py`, `tests/test_db.py`,
`tests/test_ci_settlement.py` and `tests/test_cli.py` pin the unit-level
refusals, the schema, the cadence wiring and the CLI verbs.

## Caveats and what this slice still defers

- **A stack limited to one linear chain per PR.** A rewritten
  incorporation is modelled as supersession by an independently renewed
  review rather than as a patch-reconstruction ladder, so a candidate
  rebased into the MIDDLE of an already multi-member stack still needs
  its own renewed review.
- **No `aggregate-pr status` reporting verb.** `AggregatePrCoordinator`
  exposes `get`/`members`/`intent` for this already.
- A pre-existing, unrelated failure
  (`tests/test_merger_turns.py::
  test_issue_scoped_retry_loads_a_not_loaded_thread_before_proving_idle`)
  is present on pristine `main` and is untouched by this work.

## See also

[INFRA-381](infra-381-candidate-pr-publication.md) publishes the ONE
pull request a non-stacked candidate needs through the normal submission
flow; a candidate that stacks behind this doc's sole open aggregate/
repair-custody pull request instead reports `awaiting_integration_binding`
and needs no pull request of its own.
