# INFRA-361 packet 2: the review-custody fence and verdict recovery

Sol correction `0d222b2c`, packet 2 (Critical), over candidate `69e59db`,
and Sol correction `e2327a29`, packet 2 (Critical), over candidate
`3895bc1` — the exact scope-transfer identity below.

This documents the two operations that close the INFRA-284 cycle, in the
shape `docs/review-contract.md` sections 1 and 2 ask for.

## The incident this closes

Graph completion marked INFRA-284 Done and authorized reclaiming lease
`16c02ec4e689431c8df8e17a17ccf0dc` at candidate
`521447e1cdbaff55573fecc151f133f20bb7874a` **before** that candidate's
`corrections_required` verdict settled. The residue was a closed loop:

- the wake stayed `delivered`;
- `submitted_verdicts` stayed `submitted`;
- the reviewer channel went `uncertain`;
- `MergerTurnService.reconcile_uncertain_channel` refused
  `verdict_outstanding` because a submitted verdict existed
  (`merger_turns.py`);
- `MergerTurnService._settle_wake` refused `stale_submission` because the
  verdict's reviewed thread/generation was no longer the *ready* channel.

Neither existing review-side recovery covered it:
`ReviewService.reconcile_rework_lease` requires an already-created
`corrections_required` review **and** an already-settled verdict, and
`recover_skewed_correction_verdict` is restricted to the one legacy
pre-INFRA-217 schema mismatch. Only a manual operator repair
(`manual-repair:b13cde3c328d4592983fcdb5893730d2`) disposed the
submission while preserving Done and the moved scope.

## Operation A — the review-custody fence

### Entry point

Every terminal authority, each consulting the fence **on its own
connection, inside the transaction it commits**:

| Authority | Production entry point | Fence call site |
| --- | --- | --- |
| Issue Done completion | `QueueService.complete`, `QueueService.transition/transition_if/transition_if_in` (so `reviews._transition_after_merge`, `linear_reconcile`, `completion-dispose`, `queue-complete`) | `graph_lifecycle.complete_bound_node_in`, which every Done write already composes on its own connection |
| Roadmap-node completion | the same helper | same |
| Ownership finalization | `terminal_ownership.settle_issue_ownership_in` | `review_custody_active` hold, before any write |
| Worktree lease reclamation | `WorktreeLeases.claim_cleanup`, `claim_cleanup_set_in` (and therefore `WorktreeCustodian.reclaim`, `reclaim_completed`, `reclaim_completed_strict`, `request_cleanup`) | `_refuse_under_review_custody_in`, before the `state = 'reclaiming'` CAS |

The predicate itself lives in one module,
`hermes_orchestrator/review_custody.py`, and is pure SQL:
`active_review_custody_in(connection, project_key=..., issue_id=...)`.

### State change and side effects

None. Every function in `review_custody.py` is read-only. On a refusal:

- `complete_bound_node_in` raises `ReviewCustodyActive`, which propagates
  out of the caller's `BEGIN IMMEDIATE` and rolls the **whole**
  completion back: no `admitted_issues` state change, no
  `issue.completed` / `issue.transitioned` event, no closed work claims,
  no `work_nodes` write. Byte-for-byte zero writes.
- `settle_issue_ownership_in` returns `OwnershipSettlement` held with
  `review_custody_active:<event_id>` — the same zero-write shape as every
  other hold in its vocabulary.
- `claim_cleanup` / `claim_cleanup_set_in` raise `CleanupBlocked` before
  their CAS; in the batch form the caller's transaction rolls every prior
  claim in the call back too.

### Identity and revision checks

Custody is held when either durable fact exists for the issue:

- a `wake_deliveries` row in `delivered` or `admitted`
  (`CUSTODY_WAKE_STATES`) — `pending`, `completed`, `deferred`,
  `rejected` and `review_held` never hold custody; or
- a `submitted_verdicts` row still `submitted`.

Both are reported with the exact `event_id` and `candidate_sha`, never a
timestamp and never "the row that happens to be open".

**The settlement exemption.** The ordinary approval path completes the
issue *as part of* settling its own verdict: `_settle_proven` marks the
review `merged`, and only then does `_transition_after_merge` run the
Done CAS — while the `submitted_verdicts` row is still `submitted` and
the wake still `admitted` (both are settled by `MergerTurnService` after
`complete_review` returns). Fencing that would deadlock every merge. So a
wake/verdict is exempt when its **own** review —
`review:<project_key>:<event_id>`, the deterministic id
`record_verdict_in` mints — is already durably `merged`, at exactly that
candidate, with a non-empty merge sha. A review merged for some *other*
candidate of the same issue never excuses this candidate's custody. The
discriminator is durable and exact, so no caller has to thread a "this is
my own settlement" flag through the queue.

### Retry and recovery

A replayed completion re-evaluates the same predicate and refuses the
same way, with nothing written either time. The supported way out when
the review can no longer settle the ordinary way is operation B below;
the refusal message names the exact `verdict-recover` invocation.

### Refusal behavior

Typed reason `review_custody_active`, suffixed with the wake `event_id`
in the ownership-hold and `ReviewCustodyActive.hold_reason` forms. Zero
writes on every path. `queue-complete` and `completion-dispose` report it
as `{"refused": "review_custody_active", "held_by": ..., "event_id": ...,
"candidate_sha": ...}` and exit 1.

### Applicable cases

| Case | Covered by |
| --- | --- |
| Normal success | the whole existing suite: an uncontested completion still completes, and the merged-review exemption keeps every approval path byte-for-byte |
| Duplicate or replay | a replayed refused completion writes nothing, twice |
| Stale input | n/a — the fence compares live durable state, not caller input |
| Competing mutation | `test_review_custody_fences_completion_and_cleanup_across_two_connections` |
| Follow-on lifecycle transition | after operation B disposes the verdict, the identical completion entry point commits |

Interrupted external action is not reachable: the fence performs no
external effect at all.

## Operation B — `ReviewService.recover_submitted_verdict`

### Entry point

`hermes verdict-recover --project <p> --event <wake event id>`
(`cli.py`), and the service method for any other composition. Optional
compare-and-set pins: `--issue`, `--candidate`, `--thread`,
`--generation`, `--verdict-digest`, `--channel-generation`,
`--issue-state`, `--successor`. `--disposition <disposition_id>`
(`transfer_disposition_id`) is **not** a pin: it is the exact scope
transfer identity, and naming it is the only way an open parent issue
reaches the moved-scope disposal at all.

It consumes the **immutable** persisted verdict bytes and the wake's own
registered manifest identity. No reviewer is asked anything, no thread is
pulled, no verdict is ever re-inferred, and **no ready reviewer channel
is required**.

### State change and side effects

Everything durable commits in ONE `self._database.transaction()`.

**Same-scope rework** — the issue is not terminal, no `new_scope`
transfer exists, and the issue's single live worktree lease is writer
`sol` at exactly this candidate:

1. `record_verdict_in` on that same connection — the `reviews` row, its
   `review.recorded` / `review.corrections` events, the canonical
   `lead_corrections` insert **exactly once** (a replay finds the
   existing review and republishes nothing), the `review.return_pending`
   intent, and the sol -> fable lease CAS **exactly once**. A refused
   lease CAS raises `ReworkSettlementBlocked` and rolls everything back.
2. `submitted_verdicts` -> `settled` with the ordinary
   `corrections_required` result plus a `recovery` block.
3. `wake_deliveries` `delivered`/`admitted` -> `completed`.
4. One `review_custody.recovered` event, deterministic id.

Post-commit only: `lead.notify(correction)` and
`return_corrections_to_lead(record)` — exactly the follow-ons
`MergerTurnService._settle_rework_in_one_transaction` runs after its own
transaction commits. No new reviewer submission is needed.

**Moved scope** — `--disposition` names the exact applied `new_scope`
`residual_dispositions` row, and `_prove_scope_transfer_in` proves inside
the recovery's own transaction that it is a transfer of this project and
issue whose journaled provenance binds it to **this** wake, **this**
candidate sha and **these** verdict bytes (the INFRA-284 ->
INFRA-350–357 shape):

1. `submitted_verdicts` -> `settled` with
   `kind = "verdict.disposed_moved_scope"`, carrying the sha256 digest of
   the exact verdict bytes disposed, the verdict kind and packet count,
   the issue state, the wake's prior state, the proven successor issue
   and its `disposition_id`, and the lease id.
2. `wake_deliveries` -> `completed` (obsolete custody released).
3. One `review_custody.recovered` event.

**Terminal scope** — the parent issue is already Done or cancelled and no
transfer is named. The terminal state alone authorizes the disposal: the
result is `kind = "verdict.disposed_terminal_scope"` and it claims **no**
transfer identity (`successor_issue_id` and `transfer_disposition_id` are
both `None`). Whatever dispositions the issue carries are preserved and
none of them authorized anything, so a terminal issue is always
disposable — an unprovable historical transfer can never deadlock it.
This is the choice the correction left open: the terminal fallback is
reached whenever no transfer is *named*, not only when the issue carries
no disposition at all, because refusing a terminal disposal over an
unnameable legacy row would strand the very residue this recovery exists
to clear, while still claiming nothing it cannot prove.

Done is preserved, every disposition row is preserved, no correction is
published against moved scope, no review row is invented, and the issue is
never reopened.

**An open parent issue with no named transfer never moves scope.** Its
live lease decides: a same-scope rework when the one live worktree lease
is writer `sol` at exactly this candidate, and otherwise a typed
zero-write refusal — `transfer_provenance_ambiguous` when the issue
carries more than one applied transfer, `transfer_provenance_missing`
when it carries one, `custody_scope_indeterminate` when it carries none.
This never guesses which disposition an operator meant.

After either disposition there is no `submitted` row and the wake no
longer holds the reviewer, so `reconcile_uncertain_channel` stops
refusing `verdict_outstanding` and
`CodexMerger.next_releasable_candidate` hands the reviewer to the next
queued candidate.

### Identity and revision checks

Before anything is written: the verdict row's project/event; the pinned
issue, candidate sha, reviewed thread, reviewed generation and verdict
digest; the wake row's existence, state (`delivered`/`admitted`/
`completed` only), issue and candidate; the wake's registered manifest
re-read under the confined `manifest_root` with **both** the registered
digest and the registered device/inode/size/mtime/mode identity; the
verdict parsed by the ordinary strict `parse_verdict` bound to that
manifest; the pinned live channel generation; the issue's admitted
project and pinned queue state; the live lease's writer role and
submitted candidate sha; and — when a transfer is named — the whole
scope-transfer proof below.

#### The scope-transfer provenance (Sol correction `e2327a29`)

The defect this closes: the recovery selected the newest applied
`new_scope` row for the issue with
`ORDER BY created_at DESC, rowid DESC LIMIT 1` and treated its mere
existence as proof that this verdict's reviewed scope had moved. Migration
0076 gives `residual_dispositions` no candidate sha, wake event, review id
or verdict linkage, so an older or unrelated transfer for the same issue
silently settled a *later* candidate's corrections verdict as
`verdict.disposed_moved_scope` instead of returning it for rework.

The durable linkage is a **journaled event, not a migration** — the table
is written by three owners and the fact is per-application, not per-row
state:

| | |
| --- | --- |
| Event | `residual_disposition.scope_transferred` (`SCOPE_TRANSFERRED_EVENT`) |
| Event id | `event:residual_disposition.scope_transferred:<disposition_id>` — deterministic, so a replayed apply writes no second record and the reader looks it up by the exact disposition identity it was given |
| Written by | `ResidualDispositionStore._apply_new_scope` -> `_journal_scope_transfer`, on the **same connection and transaction** as the `residual_dispositions` row, the follow-up admission and the roadmap link — the lifecycle `completion-dispose` composes through `CompletionBarrier.dispose_in` |
| Payload | `project_key`, `issue_id`, `disposition_id`, `follow_up_issue_id`, `follow_up_node_id`, `idempotency_key`, `recorded_at`, and `custody` |
| `custody` | every wake/candidate/verdict in **exact review custody** at that instant, from `review_custody.outstanding_review_custody_in` (the same predicate the fence evaluates): `event_id`, `candidate_sha`, `wake_state`, `verdict_state`, `verdict_digest` (sha256 of the exact submitted verdict bytes) and `review_id` |

A transfer applied while nothing was in custody records `custody: []`.
That is a positive, durable statement that it bound no reviewed verdict —
which is exactly what makes a historical transfer provably unable to
authorize disposal of a verdict submitted later.

`ReviewService._prove_scope_transfer_in` runs inside the recovery's own
transaction and refuses unless **every** one of these holds: the named
row exists; it belongs to this project and this parent issue; it is an
`applied` `new_scope` transfer with a successor; its provenance event
exists; the provenance agrees with the row about project, issue and
successor; the provenance binds this exact wake `event_id`, at this
`candidate_sha`, for these exact verdict bytes (and, when a review row
already existed, this wake's own `review:<project>:<event>` id); and no
**newer** applied transfer of the same issue binds the same wake and
candidate. Row order is consulted only to decide which of two
equally-bound transfers is newer — never to select a transfer.

The writes themselves are compare-and-sets:

The writes themselves are compare-and-sets:

- `submitted_verdicts`: `state = 'submitted'` **AND** `verdict_json` equal
  to the exact bytes read — a different submitted verdict that replaced
  the row refuses `verdict_changed` with zero writes;
- `wake_deliveries`: `state IN ('delivered','admitted')` — a wake that
  moved refuses `wake_state_changed`;
- the named transfer: its `state` and `updated_at` (migration 0076's only
  revision column) **and** the issue's applied-transfer count are re-read
  immediately before the settlement write and must still be exactly what
  the proof accepted, else `transfer_provenance_changed`. Authorization
  and write are one compare-and-set on one connection inside one
  `BEGIN IMMEDIATE`, so a competing provenance writer either commits
  wholly before (the proof sees it and refuses `transfer_provenance_stale`
  / `_foreign`) or wholly after (the settled receipt already names the
  exact disposition it disposed against). There is no ordering in which a
  replaced transfer silently authorizes a disposal.

### Retry and recovery

Replay is exact: once disposed, the settled `result_json` carries the
`recovery` block, and a repeat call returns the identical disposition as
`{"status": "already_recovered", ...}` with zero new writes and no second
event (deterministic event id) — including its exact
`transfer_disposition_id` and `successor_issue_id`. A replay that *names*
a different transfer or successor refuses `transfer_provenance_mismatch`
with zero writes instead of returning a receipt that looks like it
agreed: the settled disposition is the one it was proven against, and a
transfer written after the settlement never rewrites it. A row settled by anything *other* than
this recovery refuses `verdict_settled_elsewhere` — it never overwrites
an ordinary settlement. A crash between the commit and the same-scope
post-commit return is converged by the existing
`reconcile_pending_returns`, which the in-transaction
`review.return_pending` intent exists for.

### Refusal behavior

Typed, from `VERDICT_RECOVERY_REASONS`, raised as
`VerdictRecoveryRefused(reason, detail)` (a `ValueError` subclass, so
existing CLI handlers keep working): `unknown_project`,
`no_lease_transfer_port`, `no_submitted_verdict`,
`verdict_identity_mismatch`, `verdict_settled_elsewhere`, `wake_missing`,
`wake_state_unexpected`, `wake_identity_mismatch`,
`verdict_document_invalid`, `verdict_requires_merge_boundary`,
`channel_generation_moved`, `completion_state_moved`,
`custody_scope_indeterminate`, `transfer_provenance_mismatch`,
`transfer_provenance_missing`, `transfer_provenance_ambiguous`,
`transfer_provenance_stale`, `transfer_provenance_foreign`,
`transfer_provenance_changed`, `verdict_changed`, `wake_state_changed`.
Every one is zero writes. The transfer family, precisely:

| Reason | When |
| --- | --- |
| `transfer_provenance_missing` | no such disposition; not an applied `new_scope` transfer with a successor; no journaled provenance (every transfer written before this correction); provenance that bound no reviewed verdict at all (`custody: []`); or an open issue with exactly one applied transfer and none named |
| `transfer_provenance_foreign` | the named transfer belongs to another project or issue, or its provenance binds another wake, another candidate sha, another verdict document, or another review id |
| `transfer_provenance_stale` | a newer applied transfer of the same issue binds the same wake at the same candidate and supersedes the named one |
| `transfer_provenance_ambiguous` | an open issue carries more than one applied transfer and none was named |
| `transfer_provenance_changed` | the named row's state/revision, or the issue's applied-transfer count, moved between the proof and the write |
| `transfer_provenance_mismatch` | `--successor` pins a successor this recovery does not dispose to |

An **approved** verdict is deliberately out of scope
(`verdict_requires_merge_boundary`): an approval must cross the GitHub
merge boundary, which this credential-free recovery never does.

### Applicable cases

| Case | Test |
| --- | --- |
| Normal success (moved scope) | `test_verdict_recovery_disposes_the_exact_infra284_moved_scope_shape` — now naming the exact transfer, whose provenance the production writer journaled |
| Normal success (terminal scope) | `test_verdict_recovery_disposes_terminal_scope_without_a_transfer` |
| Normal success (same scope) | `test_verdict_recovery_settles_same_scope_rework_without_a_ready_channel` |
| Duplicate or replay | those tests assert an identical second call with zero new writes; the race test replays with four different `--disposition` arguments and gets the identical receipt |
| Stale input | `test_verdict_recovery_refuses_every_mismatch_with_zero_writes`, and the `transfer_provenance_stale` case of `test_verdict_recovery_binds_moved_scope_to_one_exact_transfer` |
| Identity (historical transfer) | `test_verdict_recovery_ignores_a_historical_scope_transfer`, `test_verdict_recovery_refuses_a_historical_transfer_without_a_lease`, `test_verdict_recovery_refuses_a_transfer_bound_to_other_verdict_bytes` |
| Identity (ambiguous / foreign / missing) | `test_verdict_recovery_binds_moved_scope_to_one_exact_transfer` |
| Competing mutation | `test_verdict_recovery_refuses_every_mismatch_with_zero_writes`' `channel_generation_moved` / `completion_state_moved` / `verdict_changed` cases, the two-connection fence race, and `test_verdict_recovery_races_transfer_provenance_on_two_connections` |
| Follow-on lifecycle transition | the moved-scope test drives `reconcile_uncertain_channel` and `next_releasable_candidate` to green afterwards |

The provenance writer has its own cases in
`tests/test_residual_dispositions.py`:
`test_new_scope_journals_the_reviewed_custody_it_moved_scope_away_from`
(normal success plus replay), `test_new_scope_without_review_custody_
records_an_empty_binding` and `test_obsolete_disposition_journals_no_
scope_transfer`. `tests/test_cli.py::test_verdict_recover_carries_the_
exact_transfer_disposition_identity` covers the command-line wiring.

Interrupted external action is limited to the same-scope post-commit
return, whose deterministic `review.return_pending` intent
`reconcile_pending_returns` already replays.

## Known gaps

- The pre-fence residue in the moved-scope test (issue Done + lease
  reclaimed while a verdict is in custody) is reconstructed with a
  documented direct write, because this change is exactly what makes that
  state unreachable through production entry points. Everything else in
  that test — the wake, the verdict, the uncertain channel, and the whole
  recovery — runs through production.
- Transfers created **before** this correction carry no provenance event,
  so they can never be named for a moved-scope disposal. That is
  deliberate — none of them can be proven to have bound any verdict — and
  an operator facing one disposes a terminal parent issue without naming
  it, or reworks an open one against its live lease.
- `tests/test_cli.py` observes only the `--disposition` boundary: proving
  a transfer needs a real wake manifest and a real reviewed verdict,
  which `tests/test_merger_turns.py` drives end-to-end through the
  production service instead.
- An approved-but-unsettled verdict is refused rather than recovered; the
  merge boundary makes it a different operation.
- `prompts/codex-merger.md` is unchanged: `verdict-recover` is operator
  and CLI vocabulary, not something the Sol reviewer does inside its
  thread, so no review vocabulary changed.
