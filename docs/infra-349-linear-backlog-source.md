# INFRA-349: a Backlog source status is not an invalid mapping

Structured per `docs/review-contract.md` sections 1-2. Only the cases
that can actually occur for these operations are claimed; skipped rows
are named with their reason.

## The production failure

Runtime `681709f5`, generation 82, schema 110. PR2 issue `1ALL-3148`:

1. the review persisted `approved` for the exact candidate `7dd725dd...`
   with `stack_state='pending'`;
2. the settlement then raised
   `ValueError: Linear issue has an unknown or ambiguous configured
   status` out of `LinearClient._logical_status`;
3. the Helper reported durable completion as **uncertain**, because the
   exception escaped the settlement.

The issue sits in the One-All team's "Backlog" workflow state
(`61378307-656e-47e9-922d-91224c3e8d84`) — a legitimate initial planning
status that `LinearStatusIds` (Todo / In Development / Review / QA /
Done) and `LinearProjection` do not model. Two separate defects meet
there: a **valid source status reported as an invalid mapping**, and an
**uncovered fail-soft boundary** that turned that report into an
escaping exception with nothing durable owing the projection.

## 1. Changed operations

### 1a. `LinearClient._logical_status` — the status owner

- **Entry point.** `LinearClient.project`, reached from every projector
  call site: `ReviewService.record_verdict` (approval), `_return_to_lead`
  (corrections / QA rejection), `_project_after_merge` /
  `_apply_after_merge_target`, `_hold_for_acceptance`, `cells`
  activation, and `LinearQueueReconciler.project_completed`. Routed for a
  project through `ProjectLinearRouter.project`. No new caller, no new
  operation, no second read: the workflow state's `type` is selected by
  the **same** `Issue` query `validate_issue` already runs
  (`state { id name type }`), so `LinearIssue` carries it and
  `LinearIssueReader` (the synchronous startup reader) gets it for free.
- **State change and side effects.** None. This is a pure classifier
  over one already-fetched issue; it writes nothing and calls nothing.
- **Identity and revision checks.** The **exact configured state id**,
  never a display name: a state id matching exactly one configured label
  is that logical status. Failing that, Linear's own
  `WorkflowState.type` decides, and only for the two planning types
  (`backlog`, `unstarted`). Both are treated as planning sources: a team
  that files new work into an unconfigured `unstarted` state is in the
  same position as one that files it into `backlog`, and the only fact a
  forward projection needs is that the issue has not started.
- **Refusal behavior.** Unchanged message, unchanged zero writes:
  `"Linear issue has an unknown or ambiguous configured status"` for an
  unconfigured `started` / `completed` / `canceled` state, an unknown
  type, **no type at all** (a truncated payload can never widen what
  counts as a legitimate source), and for a state id configured under two
  labels — a `backlog` type never rescues a genuinely ambiguous
  configuration.
- **Retry and recovery.** Not applicable: no durable state.

### 1b. Projection **from** a Backlog source

- **Entry point.** `LinearClient.project`, as above.
- **State change and side effects.** Exactly as from `Todo`: one
  `IssueUpdate` mutation with the differing fields, then a verifying
  re-read, then the `external_effects` row completed. `BACKLOG_STATUS`
  is **source-only** — it is deliberately absent from
  `LinearProjection.status`'s literal, so no caller can even compose a
  projection *into* Backlog.
- **Identity and revision checks.** Unchanged. The target-only journal
  request, the `source_revision` guard for revision-bearing rows, and
  the post-update verification of `state_id` / `assignee_id` are all
  untouched.
- **Refusal behavior.** `_ALLOWED_STATUS_TRANSITIONS` gains
  `("Backlog", "In Development" | "Review" | "QA")` and nothing else.
  Backlog carries **no terminal completion authority of its own**:
  `Backlog -> Done` on an ordinary effect id refuses exactly as
  `Todo -> Done` does. The one place `BACKLOG_STATUS` joins `"Todo"` is
  the pre-existing, evidence-bound `merge-settled-done` carve-out, whose
  gate is unchanged — only `LinearQueueReconciler.project_completed`
  mints that effect-id prefix, and only for an issue already locally
  `done` with a durable, exact settled-merge proof.

### 1c. `LinearStatusIds.backlog` — optional, source-only

- **Entry point.** `load_settings` -> `LinearRuntimeConfig` ->
  `LinearTeamConfig.status_ids.as_mapping()` -> `LinearClient`.
- **State change and side effects.** None beyond configuration loading.
- **Refusal behavior.** `min_length=1`: a declared-but-blank id is a
  configuration defect, not an implicit "unset". Leaving it unset stays
  fully supported — the workflow-state type covers that case — so this is
  not a new required key, and `LinearProjection` gains no target.

### 1d. `ReviewService.record_verdict_in` (approved branch) — **the approval transaction**

- **Entry point.** `MergerTurnService.submit_review` ->
  `ReviewService.complete_review` -> `record_verdict` -> `record_verdict_in`.
- **State change and side effects.** On ONE connection, in ONE
  transaction: the `reviews` row and its `review.recorded` event, the
  `merge_settlements` binding, the queue transition to `review`
  (`QueueService.transition_if_in`, the same composed-into-the-caller's-
  transaction primitive `return_corrections_to_lead` uses), and the
  exact Linear projection INTENT — one `external_effects` row at
  `linear:<issue>:review:<review>` carrying the target-only
  `projection_request` for `Review`/`operator`, written through
  `ExternalEffectStore.begin_in`.

  Sol correction a08be9ae packet 1 moved the last two INTO this
  transaction. Before it, `record_verdict` committed the review and
  settlement, transitioned the queue in a SECOND transaction, and
  created the projection row in a THIRD write — so an interruption
  anywhere between them left a durably approved review whose Linear
  obligation nothing recorded. That is exactly the persisted production
  shape (approved review, recorded settlement, zero approval effects).
  The invariant is now structural: **every committed approval carries
  exactly one recoverable intent.**
- **Identity and revision checks.** The effect id binds the exact issue
  AND the exact review. `begin_in` adopts an existing row with a
  byte-identical request untouched (so a replayed approval never
  double-journals) and refuses a different request at the same id.
- **Retry and recovery.** The post-commit EXECUTION is
  `_project_approved_review`, which fails soft; the durable row is
  replayed by `reconcile_returned_projections` at the next
  `resume_settlements` boundary.
- **Refusal behavior.** Any failure inside this transaction rolls back
  the whole approval — review, settlement, queue move and intent
  together — exactly as before.

### 1e. `ReviewService._project_approved_review` — the fail-soft execution

- **Entry point.** `record_verdict`'s approved branch, post-commit.
- **State change and side effects.** Claims the effect row (1g), then
  re-validates (1h), then one idempotent `LinearClient.project` call,
  then the row completed. On failure: a stderr report, the row left
  pending, and the settlement's own typed outcome returned to the
  caller — never an escaping exception, never a rollback of a proven
  approval.
- **Retry and recovery.** `reconcile_returned_projections`, riding the
  `resume_settlements` boundary every daemon entry, every intake
  boundary and the `merge-settle` CLI already cross.

### 1f. `_reconstruct_missing_approval_intents` — the bounded backfill

- **Entry point.** `ReviewService.resume_settlements` ->
  `reconcile_returned_projections` (its first step).
- **State change and side effects.** Selects every review that is STILL
  `approved` — an ordinary approval awaiting its merge, or an
  aggregate-fenced stack member that stays approved until the aggregate
  finalizes — and has no row at its exact deterministic effect id, and
  creates exactly that one row through `begin_in`. Nothing else is
  touched: no verdict, settlement, stack membership, merge, wake or
  queue transition is re-driven. The sweep that follows is what projects
  it, once.
- **Identity and revision checks.** The effect id and the target are
  pure functions of the review row, so the backfill is idempotent
  against a real intent, against a concurrent fresh approval, and
  against itself.
- **Refusal behavior.** A per-row failure is reported and skipped; the
  pass is bounded by `project_key` and never raises.

### 1g. The durable EXECUTION CLAIM (packet 2)

`external_effects`'s primary key makes the INTENT unique. It never made
the EXECUTION unique: the fresh approval path and the recovery sweep
could both read one pending row and both mutate, and an older `Review`
projection could resume AFTER a newer `QA`/`Done` projection for the
same issue had landed.

- **Shape.** Two columns on the effect row itself — no new table, no
  second registry — added by migration
  `0111_external_effect_claims.sql`:
  `claim_owner` (the worker identity currently executing, `NULL` when
  unclaimed) and `claim_expires_at` (the ISO-8601 UTC instant the claim
  lapses, `linear.CLAIM_TTL_SECONDS` ahead of acquisition).
- **Acquisition.** `ExternalEffectStore.claim` is ONE compare-and-set in
  its OWN short transaction, requiring atomically that the row is still
  `pending`, that its own claim is absent or LAPSED, and that **no other
  Linear projection row for the same `target` (the issue id) holds a
  live claim**. Exclusivity is therefore per ISSUE — the serialization
  authority the race needs, because the competing writers are two
  DIFFERENT effects for one issue.
- **Never held across the network.** The claim is taken, the transaction
  commits, and only then is Linear called. `complete`/`retire` clear the
  claim with the terminal write; `release` drops a failed worker's claim
  immediately. A worker that dies leaves a LAPSED claim, never a
  permanent one, and the same recovery operation re-claims and
  converges.
- **Who takes it.** `_execute_approval_projection` (fresh approval and
  recovery sweep), `_execute_projection_under_claim` (the after-merge
  QA/Done projection, fresh and replayed) and
  `LinearQueueReconciler.project_completed` (the terminal
  `merge-settled-done` Done).

### 1h. The state matrix (packet 3)

`ReviewService.approval_projection_disposition` is the explicit,
exhaustive disposition for one pending approval projection. It resolves
the review by the **exact review id encoded in the effect id** — never
through `current_review`, whose `_LIVE_STATES` set excludes `stale`,
`qa_rejected`, `superseded` and `externally_integrated` and would strand
those rows pending forever — and never from `state != 'approved'` as a
proxy for "some other projection happened". It runs UNDER the claim,
immediately before the mutation, so it is never a pre-race read.

The ORDERING guard runs first and applies to every state: a strictly
later (by effect-journal `rowid`) projection for the same issue whose
target ranks strictly higher in `_LIFECYCLE_RANK`
(`In Development` < `Review` < `QA` < `Done`) supersedes this one
outright. "Later" is insertion order, never a timestamp and never "any
Done row for this issue" — an issue that was merged, reworked and
approved again legitimately carries an OLDER Done projection, and the
fresh approval still owes its `Review` move.

Correction 4f392a0c packet 1 generalizes that guard from the approval's
`Review` to the whole rank order, and gives every NON-approval
projection its own disposition — `_lifecycle_disposition` — which asks
exactly this one question. One rule therefore orders every writer that
shares an issue's journal, and it is evaluated under the claim,
immediately before the mutation, never from the pre-race read that
selected the row.

| Review state | Disposition | Durable proof required | Resolving operation |
| --- | --- | --- | --- |
| *(effect names no review row)* | **hold** | — | diagnosis; never discarded |
| `approved` | **project** | — | — |
| `blocked` | **hold** — `Review` is still owed | — | the merge path once the block resolves |
| `reconciliation_required` | **hold** | — | `reconcile_external_merge` (integration reconcile) |
| `merged` | **retire** if the merge's own later target is durable, else **project** | the `after-merge` / `merge-settled-done` `QA`/`Done` intent | `reconcile_post_merge_projections` (which reconstructs that intent on the same boundary, ahead of this sweep) |
| `externally_integrated` | as `merged` | as `merged` | as `merged` |
| `qa_rejected` | **retire** on proof, else **hold** | the `linear:<issue>:qa-rejected:<review>` return intent | `reject_from_qa` / CI escalation |
| `corrections_required` (rework) | **retire** on proof, else **hold** | the `linear:<issue>:corrections:<review>` return intent | `return_corrections_to_lead` |
| `stale` | **retire** on proof, else **hold** | the EXACT replacing review's own `linear:<issue>:review:<review>` intent (see 1k) | the review that replaced it |
| `superseded` | as `stale` | as `stale` | as `stale` |
| *(any state)* | **retire** | a strictly later, strictly higher-ranked projection for the issue | — |

A **retire** is `ExternalEffectStore.retire`: completed WITHOUT a write,
carrying `{"retired": true, "reason": "..."}` so an operator reading the
journal can see exactly which proof closed it. A **hold** leaves the row
pending and untouched for the next boundary, and every hold names the
supported operation that resolves it — so there is no permanently
pending residue and no row is ever prematurely discarded.

### 1i. `reconcile_returned_projections` — recovery

- **Entry point.** `ReviewService.resume_settlements` (daemon startup,
  every intake boundary, `merge-settle --project`), plus its own direct
  CLI/service call.
- **State change and side effects.** First the bounded backfill (1f).
  Then, for each pending `linear:%:corrections:%`, `linear:%:qa-rejected:%`,
  `linear:%:review:%` and (correction 4f392a0c packet 1)
  `linear:%:acceptance-satisfied:%` / `linear:%:acceptance-hold:%` row:
  the approval shape runs through the claim (1g) and the review state
  matrix (1h); the return and acceptance shapes run through the same
  claim with the generic ordering disposition. Adding the acceptance
  pair here is what guarantees that an acceptance worker which LOSES the
  claim can never strand a terminal `Done` — the intent it journaled is
  replayed at the next `resume_settlements` boundary. No GitHub, merge
  or queue effect.
- **Retry and recovery.** Each failure is reported and left pending for
  the next boundary; each success completes or retires exactly one row.

### 1j. `LinearQueueReconciler.project_completed` — the composed Done proof

- **Entry point.** The reconciler pass itself (`reconcile --linear`, the
  recovery cadence). It is the ONLY production owner that mints the
  `linear:<issue>:merge-settled-done:<settlement>` effect-id prefix, and
  therefore the only caller that can reach the terminal carve-out.
- **Identity and revision checks.** `_completion_proof` requires, in one
  query: an `admitted_issues` row that is exactly `done` locally, a
  `reviews` row for **that issue** in state `merged` with a merge sha,
  and a `merge_settlements` row whose `settlement_id` equals that
  `review_id`, whose `state` is `settled`, **and whose `issue_id` is the
  same issue** (packet 4 — without that last clause a settlement bound
  to a different issue would still satisfy the join).
- **State change and side effects.** Only after the proof is
  established: one target-only intent journaled through
  `ExternalEffectStore.begin`, the per-issue execution claim, one
  `LinearClient.project` to Done, then the claim released and the
  `issue.linear_restored_done` event journaled. The local
  `admitted_issues` row is never written.
- **Refusal behavior.** Missing, unsettled, cross-issue, cross-review or
  locally-not-Done proof: **zero external effects and zero Linear
  mutations** — journaling happens after the proof, so a refused issue
  leaves nothing durable behind. An issue whose claim is held elsewhere
  is reported `unchanged` and retried at the next pass.
- **No widened authority.** An ORDINARY effect id still refuses
  `Backlog -> Done` with the unchanged message and journals nothing.

### 1k. The supersession rule for `stale` / `superseded` (packet 2)

`_newer_review_projection` previously selected every later Linear effect
for the issue and returned the first id that merely did **not** end with
the old review id. A production-store reproduction inserted only
`linear:ENG-20:activation:unrelated` — naming no review at all — and the
sweep retired a live obligation, reporting that activation effect as "a
newer review's intent".

Supersession is now resolved from **durable review identity** and
nothing else. All four conditions must hold:

1. the stale review itself exists and is bound to this issue;
2. the candidate review shares its **exact `project_key` and
   `issue_id`** — the issue's review slot is single-occupancy, so a
   same-project/same-issue review is the one that can replace it; a
   cross-project or cross-issue row never is;
3. the candidate is strictly **later by durable recorded order**: its
   `review.recorded` event `sequence` (the authoritative append order),
   falling back to `(created_at, rowid)` when a row predates that
   marker;
4. that exact review owns the deterministic approval intent
   `linear:<issue>:review:<review_id>`.

The proof returned is therefore always a review-shaped effect id whose
review row exists and is provably later. Effect-journal row order and
effect-id suffixes are never consulted. Anything else — an activation,
acceptance, corrections or qa-rejected projection, a review-shaped id
naming a missing / cross-project / cross-issue / earlier review — is
refused as proof, and the obligation stays **held** with zero writes.

### 1l. Exactly-once completion for `project_completed` (packet 3)

`LinearQueueReconciler.project_completed` allowed a failed claim to
continue whenever the effect was already completed. `LinearClient` then
returned the cached completed response with no network mutation — but
the pass unconditionally appended a fresh **random-id**
`issue.linear_restored_done` event and reported another `completed`
outcome. A sequential reproduction with a stale `Backlog` read kept the
`IssueUpdate` count at 1 while the event count grew from 1 to 2.

The completion event id is now `uuid5(_COMPLETION_EVENT_NAMESPACE,
effect_id)` — a pure function of the deterministic merge-settled effect
— and `events.event_id` is `NOT NULL UNIQUE`, so the single insert IS
the compare-and-set (`_journal_once`). There is no read-then-write
window for a racer to slip into. Consequently:

- a replay whose event already exists writes nothing and reports
  `unchanged`, never a second `completed`;
- a crash that completed the effect but died before the event backfills
  that event **exactly once** on the next pass, and later replays write
  nothing;
- two racing workers produce exactly one event and exactly one
  `completed` outcome — the loser reports `unchanged`.

## 2. Applicable cases

| Case | Where it is proven |
| --- | --- |
| Normal success | `test_backlog_source_projects_forward_without_a_configured_id`, `test_unstarted_source_type_is_a_planning_source_too`, `test_explicitly_configured_backlog_id_is_the_logical_status` (test_linear.py); `test_linear_status_ids_expose_a_configured_backlog_id` (test_config.py) |
| Duplicate or replay | `test_a_stale_backlog_replay_is_a_stable_no_op`, `test_a_crash_after_effect_completion_backfills_the_event_once` (test_linear_reconcile.py: the completion event is exactly-once under a stale external read and across an interrupted completion); `test_backlog_settlement_replay_duplicates_nothing` (test_reviews.py): one review row, one `review.recorded` event, one settlement, no merge call, the same single pending obligation adopted rather than re-journaled; and the exactly-once tail of `test_backlog_projection_recovers_exactly_once_once_the_mapping_resolves` |
| Stale input | `test_a_real_later_review_and_its_exact_intent_prove_supersession`, `test_an_unrelated_later_projection_is_not_supersession_proof` and `test_a_review_shaped_effect_without_a_valid_review_is_refused` (supersession is durable review identity, never effect-row order); `test_a_stale_approval_retires_against_a_landed_later_target` (test_reviews.py): an approval whose issue already carries a landed later `Done`/`QA` target is retired with a durable reason and zero Linear writes; `test_every_reachable_review_state_disposes_its_approval_projection` covers the full matrix |
| Interrupted external action | `test_submit_review_commits_the_approval_intent_with_the_approval` + `test_submit_review_replay_and_recovery_apply_one_linear_mutation` (test_merger_turns.py, through `MergerTurnService.submit_review`); `test_pre_fix_approved_stack_member_reconstructs_one_exact_intent` (the already-persisted pre-invariant shape, through `resume_settlements`); `test_an_interrupted_claimed_execution_replays_without_duplication` (a lapsed claim re-claims and converges, with and without the mutation having landed) |
| Competing mutation | `test_acceptance_satisfied_done_cannot_bypass_a_live_approval_claim` and `test_the_losing_done_intent_replays_to_done_at_the_recovery_boundary` (two connections, a barrier after the approval reads In Development, `reconcile_acceptance` on the other: the Done worker is refused the live claim, and its losing intent replays to Done at the recovery boundary); `test_every_lifecycle_projection_entry_point_holds_the_claim` (every mutation is attributable to a live claim, plus a structural check that no direct `LinearClient.project` caller exists); `test_two_racing_reconcilers_produce_one_completion_event`; `test_racing_recovery_and_fresh_approval_cross_the_boundary_once` (two connections, a barrier inside the first live read: one initial read, one `IssueUpdate`, one completed effect); `test_review_projection_is_never_written_after_a_later_done` (the settled-merge `Done` worker is refused while the approval holds the issue claim, then lands unblocked); `test_a_stale_approval_retires_against_a_landed_later_target` (the reverse interleaving, for both `Done` and `QA`) |
| Follow-on lifecycle transition | `test_backlog_source_never_reaches_done_on_an_ordinary_effect_id` (test_linear.py) proves the forward set is bounded; `test_blocked_merge_never_discards_the_owed_review_projection`, `test_reconciliation_required_holds_until_integration_reconcile`, `test_merged_review_still_projects_until_its_done_target_is_durable` and `test_every_reachable_review_state_disposes_its_approval_projection` (test_reviews.py) prove every reachable review state has an exact, durable disposition; `test_backlog_source_reaches_done_only_through_the_composed_proof`, `test_backlog_source_reaches_done_with_no_proof_left_behind_on_refusal` and `test_composed_backlog_done_keeps_the_ordinary_refusal_and_in_development` (test_linear_reconcile.py) prove the terminal Done target through `LinearQueueReconciler.project_completed` with the real client |

Refusal coverage that belongs to no single row above:
`test_unconfigured_started_state_still_raises_invalid_mapping`,
`test_unconfigured_terminal_states_still_raise_invalid_mapping`,
`test_absent_state_type_is_unknown_not_a_planning_source`,
`test_ambiguous_configured_ids_still_raise`,
`test_backlog_is_never_a_projection_target`,
`test_linear_status_ids_refuse_an_empty_backlog_id`.

## 3. The boundary finding (design item 3)

**The projection failure was NOT recorded as a retryable obligation.**
The exception escaped, and state was left uncertain. Two things were
missing at the same site, and both are now fixed there.

**Which boundary.** `ReviewService.record_verdict`'s `approved` branch —
`src/hermes_orchestrator/reviews.py`, formerly:

```python
elif record.state == "approved":
    self._queue.transition(issue_id, IssueState.REVIEW, ...)
    await self._linear.project(
        issue_id,
        LinearProjection(status="Review", assignee_alias="operator"),
        effect_id=f"linear:{issue_id}:review:{record.review_id}",
    )
```

**Evidence that it was uncovered.**

1. *The exception escaped.* Unlike `_project_after_merge` (wrapped by
   `_project_fail_soft`), `_return_to_lead`'s corrections branch (which
   journals and defers), and `reconcile_*` (each with its own per-item
   `except Exception`), this call had no fail-soft wrapper at all. It
   therefore propagated out of `record_verdict`, out of
   `complete_review`, and out of `MergerTurnService.submit_review` —
   exactly the escape the production trace shows.
2. *Nothing durable owed the projection.* `LinearClient.project` reaches
   its own `ExternalEffectStore.begin` only **after** `validate_issue`
   and the transition-legality check that calls `_logical_status`. The
   raise happens strictly before that `begin`, so no `pending` row was
   ever written. Grepping the two recovery sweeps confirms the gap was
   structural, not incidental: `reconcile_post_merge_projections` selects
   `linear:%:after-merge:%` and `reconcile_returned_projections` selected
   only `linear:%:corrections:%` / `linear:%:qa-rejected:%`. The approval
   shape `linear:%:review:%` was owned by **no** sweep.
3. *Reproduced through the production entry point.* In
   `test_backlog_settlement_persists_the_approval_and_owes_the_projection`
   the real `LinearClient` is composed over the real Backlog state id
   with no workflow-state type — the pre-INFRA-349 payload — and
   `complete_review` is driven. Before the fix this test's
   `complete_review` call raises; after it, the call returns the
   settlement's own outcome, the review is durably `approved`, and
   exactly one `pending` row exists at
   `linear:ENG-20:review:<review_id>` carrying the exact
   `projection_request` payload.

**The fix.** The intent is journaled INSIDE the approval transaction
(1d), not at a later boundary; `_project_approved_review` is the
fail-soft EXECUTION of that already-durable intent (1e) under the
per-issue execution claim (1g); `reconcile_returned_projections` — the
mirror sweep for pre-merge projections, already riding
`resume_settlements` — backfills any pre-invariant approval (1f) and
disposes of every row through the explicit state matrix (1h).

**What was deliberately not done.** No terminal completion authority was
broadened: the approval's projection target is `Review`, the
`merge-settled-done` carve-out's gate is untouched, and `Backlog -> Done`
on an ordinary effect id still refuses. No PR2-specific state id,
project key or issue prefix appears anywhere in the source.

## 4. Caveats

- `_logical_status` needs the whole `LinearIssue`, not just a state id.
  Callers constructing a `LinearIssue` by hand (test doubles in
  `test_reconcile.py` and `test_linear_reconcile.py`) get
  `state_type=None`, i.e. UNKNOWN — the conservative default.
- Correction 4f392a0c packet 1 closed the earlier round's own caveat:
  the per-issue execution claim is now taken by EVERY Linear lifecycle
  projection in `reviews.py` and by
  `LinearQueueReconciler.project_completed` (the full list is the table
  in 1g). The one remaining unclaimed client call is
  `_apply_after_merge_target`'s legal-walk hops, which run inside the
  base effect's held claim and are covered by its per-issue exclusivity;
  a structural test asserts no third caller exists. `cells`' activation
  projection is deliberately out of scope: it runs before any review
  exists for the issue, so it cannot order against one.
- A `hold` disposition deliberately leaves the row pending. That is the
  correct outcome for `blocked` and `reconciliation_required` (the
  `Review` move is still owed and must not be discarded), and for any
  outcome whose later target is not yet durably proven. Each such hold
  names the supported operation that resolves it, and the row is
  re-examined at every `resume_settlements` boundary — it is a bounded
  wait, not permanent residue.
- Migration `0111_external_effect_claims.sql` adds two nullable columns
  and one index to `external_effects`. It is the next free number on this
  branch (`0110_stacked_candidates.sql` is the previous one); the
  migration runner applies any version not yet recorded, in file order,
  so a parallel candidate that takes 0111 first still applies cleanly.
