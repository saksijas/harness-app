# INFRA-249 (Part A): the Reviewer owns a merged candidate through CI green

This covers the A1/A2 slice: ledger-driven settlement (`reviews.py`) and
the periodic CI reconciliation tick (`ci_settlement.py`). A3 (the durable
CI-repair wake store, `codex_merger.py`/`codex_queue.py`) and A4 (routing
the existing `PriorMergeFailed` intake sites to a repair wake instead of
Fable) are separate, concurrently developed slices this one depends on
only through two small local Protocols (`CiRepairPort`,
`CiRepairDeliveryPort`) — never a concrete import.

## The problem

Before this change, `ReviewService._settle_proven` recorded the
`review.settled` receipt and returned the worktree lease writer from Sol
to Fable the moment a candidate's merge was *proven landed* — before
CircleCI had said anything about it. A post-merge CI failure therefore
found nobody durably in charge of the merged head: Sol had already been
told "done" and the worktree writer had already moved on.

## The fix: CI custody is a per-project policy

`ReviewService` now resolves a `ci_policy: Callable[[str], str]` exactly
the way `CiWindow` already does — an explicit constructor argument,
defaulting to the window's own `_ci_policy` resolver when it exposes one
(every real `CiWindow` does), falling back to the fail-closed `'circleci'`
only for a minimal test double that exposes neither. `ci_policy` is a
PUBLIC, mutable attribute (`self.ci_policy`), following the existing
`lease_transfer`/`attribution`/`control_operations` idiom: the live
runtime wires it once in `merge_flow.build_merge_flow`; a test can
override it post-construction the same way.

Policy `'none'` keeps every existing behaviour byte-for-byte — settle at
merge, exactly as before this feature. Policy `'circleci'` defers
settlement:

- `_settle_proven` no longer passes the `review.settled` receipt as
  `_transition`'s `on_commit`; it appends one `review.ci_pending` event
  (`issue_id`, `merge_sha`, `reviewed_sha`, `pr_number`) inside the same
  transition transaction instead.
- `_transition_after_merge` (both the ordinary path and the
  completion-barrier `pre_check` hold path) no longer calls
  `_return_merged_writer_to_fable_in` — the lease stays writer `sol` at
  the reviewed sha. The queue/Linear projection to Done or QA is
  unconditional either way: CI custody only withholds write authority
  over the worktree, never the issue's own visible progress.
- `reconcile_merged_leases` and `reconcile_missing_outcomes` (the
  restart-recovery sweeps) both now skip a `'merged'` review under
  policy `'circleci'` whose ledger row has not yet resolved — they must
  never pre-empt CI custody by "repairing" a lease or receipt that is
  correctly still pending.

## Settlement: `ReviewService.settle_ci_outcomes(project_key)`

For every `'merged'` review in the project, resolves the merge sha's
`ci_merge_ledger` row via `_ci_resolution`:

- `'resolved'` settles under itself;
- `'corrected'` with a `correction_json` binding of kind
  `'reviewer_ci_repair'` settles under its `corrective_merge_sha`,
  **exactly one chain step** — provided that corrective's OWN ledger row
  is itself `'resolved'`. A `'corrected'` row bound to a Fable rework
  (any other `kind`) is never settled here: that failure closes through
  its own successor candidate's ordinary merge, as it always has.
- anything else (`'unresolved'`, `'failed'`, or a repair whose
  corrective has not itself resolved) is not ready.

A review that is ready AND still owes a settlement
(`_ci_settlement_still_owed`: no `review.ci_settled` event yet, and
either the lease is still writer sol at the reviewed sha or the receipt
is missing) settles in ONE transaction: `_return_merged_writer_to_fable_in`
(tolerates already-fable), `_record_review_settled_in` (the receipt;
itself dedup-safe), and one `review.ci_settled` event naming both the
original and resolved merge shas. Idempotent: once that event exists,
every later call skips the review immediately — a second call over
unchanged ledger state writes nothing at all.

## The tick: `ci_settlement.CiSettlementTick`

`tick()` / `tick_project(project_key)` run one bounded pass per
`'circleci'`-policy project that has at least one outstanding ledger
item (`unresolved` or `failed`): `window.reconcile_at_intake` (CI errors
are caught and reported on the returned `CiSettlementReport.reason`,
never raised), then `reviews.settle_ci_outcomes`, then — for every
currently `failed` item with no existing wake
(`repairs.ci_repair_wake(...) is None`) — `repairs.register_ci_repair`
from the failed row and its stored packet, then one delivery attempt
(`delivery.deliver_ci_repair`) for every still-`pending` wake. Every
step is independently idempotent; a second tick over unchanged committed
state writes nothing.

`CiRepairPort` and `CiRepairDeliveryPort` are narrow local Protocols —
this module never imports `codex_merger`/`codex_queue` — so A3's
concrete wake store evolves independently and this module's own tests
(`tests/test_ci_settlement.py`) drive it entirely through fakes.

## `CiWindow` additions (`ci_window.py`)

- `failed_items(project_key)` / `failure_packet(project_key, merge_sha)`:
  read-only listings the tick and `reject_from_qa`/`escalate_ci_failure_in`
  (see below) both need. `failure_packet` reads by merge sha alone, with
  no state filter — `packet_json` is written once, at the moment of
  failure, and is never cleared by a later transition, so it still
  answers correctly for a failure already closed (corrected, superseded,
  or QA-discovered well after the fact).
- `bind_reviewer_repair_in(connection, project_key, *, failed_merge_sha,
  corrective)` / `bind_reviewer_repair(...)`: the one atomic primitive
  A3's `ci-repair-merged` CLI needs — inserts the corrective merge as a
  fresh `unresolved` row (the same identity fields `record_merge` itself
  writes) and CASes the failed row to `corrected` with a
  `{"kind": "reviewer_ci_repair", "corrective_merge_sha": ..., "pr_number":
  ...}` binding, in one transaction on the caller's own connection. A
  refused CAS (the failed row is not `'failed'`) raises `ValueError`
  with zero writes — the caller's own transaction rolls the fresh
  corrective insert back too.
- `_supersede_failure_with_newer_head` correction: the existing
  "newest unresolved head on the branch supersedes the failure" logic
  (needed because unrelated issue branches keep merging past an
  outstanding failure — INFRA-165 acceptance criterion 5) could
  previously pick up a reviewer-repair corrective bound to a DIFFERENT
  failure as a generic successor, silently "closing" an unrelated
  failure it had nothing to do with. It now skips any unresolved
  candidate already earmarked (via another row's `correction_json`) as
  someone else's reviewer-repair corrective, trying the next-newest
  candidate instead — ordinary supersession, with no reviewer repair
  involved, is unchanged (see
  `test_supersede_still_closes_an_ordinary_unrelated_successor`).

## Coordinator-directed additions (live evidence, gen 238 / PR 3537)

- `reject_from_qa` is now fully atomic: the review's `qa_rejected`
  transition and the correction delivered to the lead
  (`lead.deliver_in`) commit on the SAME connection. Before this fix,
  the state transition committed first (its own transaction), and the
  delivery ran afterward, unguarded — a refusal from the outbox's own
  strict packet validation (`required_tests` must be non-empty) rolled
  back only the correction, stranding the review `qa_rejected` with
  none ever delivered. `_qa_rejection_packet` also now reuses the stored
  CircleCI failure packet for the merge (`CiWindow.failure_packet`) when
  one exists — carrying CircleCI's own non-empty `required_tests`
  evidence — falling back to a synthesized packet only when none exists,
  and that fallback's `required_tests` is never empty.
- `ReviewService.escalate_ci_failure_in(connection, project_key,
  merge_sha, *, reason)`: the transactional primitive
  `hermes-orchestrator ci-repair-escalate` composes with the repair
  wake's own CAS to `'escalated'` (see cli.py). Appends
  `review.ci_escalated`, delivers the stored CircleCI failure packet via
  `lead.deliver_in(source="ci_failure")`, and returns the Sol writer to
  fable — all on the caller's own connection. Refuses with `ValueError`
  (zero writes) when no stored packet exists, when its `required_tests`
  is empty, or when no `'merged'` review in the project carries this
  merge sha.

## Integration (wired in this candidate)

- `merge_flow.build_merge_flow` passes the project CI policy to both
  `CiWindow` and `ReviewService`, composes `CiSettlementTick` over the
  real `CodexMerger` (repair wakes) and the contract-aware queue
  delivery, and exposes it as `MergeFlow.ci_settlement`; the daemon loop
  ticks it next to `PostMergeAdvance.tick()`, contained like every other
  tick.
- Both `PriorMergeFailed` intake sites (`emission._intake`,
  `MergerTurnService.handle_turn`) no longer deliver the failure to the
  Fable lead: the blocked candidate is released `deferred` and the tick
  wakes the bound Reviewer. Only `ci-repair-escalate` returns a failure to
  Fable, as a `ci_failure` correction built from the stored packet.
- Operator commands: `ci-settle --project` runs one tick step;
  `ci-repair-merged` binds a failed merge to the corrective merge Sol
  opened and merged itself (ledger CAS to `corrected`, corrective row
  `unresolved`, wake `repaired`, one transaction); `ci-repair-escalate`
  appends `review.ci_escalated`, delivers the stored packet, returns the
  Sol writer, and marks the wake `escalated`, one transaction, then
  notifies the outbox.
- Tests that prove the AT-MERGE writer return (`test_merger_turns`,
  `test_completion_barrier`) pin `ci_policy` to `"none"`; CI custody is
  proven in `test_reviews`, `test_ci_settlement`, and the CLI tests.

## Exactly-once CI-repair dispatch (`codex_merger.py`, `codex_queue.py`)

- **Exclusive claim.** `claim_ci_repair_delivery` takes a token with a
  bounded expiry inside one transaction that first requeues every lapsed
  claim; a concurrent deliverer gets `in_flight` with no invoke.
- **Dispatch receipt before invoke.** Under the live claim the stable
  envelope key (`event=ci-repair:<merge_sha>`) and the exact
  thread/generation are written BEFORE any external call. A deliverer
  that dies afterwards leaves the receipt; the next claimant reads the
  exact downstream thread (queue items and recent turns' user messages)
  for the key and completes without a second wake when it landed, clears
  the receipt and dispatches once when it provably did not, and refuses
  to invoke at all when the thread cannot be read. An owner-start
  `started=False` is never taken as proof that nothing landed (a lost
  response after acceptance reports the same), so the receipt is kept
  and reconciled.
- **Per-binding guarantee.** Completion requires the live unexpired
  token and the exact ready reviewer channel. A receipt naming a
  since-retired binding is dispatched once more to the live binding:
  one wake per ready reviewer binding, never two on the same binding.

## Wake lifecycle and custody lineage (correction efca6e5e)

- **Started evidence gates delivery.** On every queue-based path the
  bounded start runs while the receipt and claim are still pending and
  the wake is marked delivered only after a confirmed start; a refused
  or lost start releases the claim but keeps the receipt, so the next
  claimant reconciles queue versus turn history and retries the start
  without a second enqueue. A queue hit never proves no turn started:
  the covered history is always scanned and started evidence dominates.
- **Binding transfer and retirement.** A delivered wake whose reviewer
  binding was replaced is reopened once for the live binding
  (`ci_repair.binding_retired`); a wake whose failure is no longer
  actionable (resolved, superseded, or repaired) is retired
  (`ci_repair.retired`) and never dispatched. The tick runs reconcile,
  settle, retire, transfer, register, deliver, in that order.
- **Lineage.** A corrective may not be the failed merge itself, share
  its candidate sha or pull request, already exist in the ledger, or
  close a cycle. Settlement and escalation follow reviewer-repair and
  successful-successor bindings to their proven terminal with a bounded,
  cycle-safe traversal, and escalation of a failed repair merge returns
  the ORIGINATING issue and writer.
- **Escalation is the canonical return.** `ci-repair-escalate` moves the
  review out of `merged` into the post-merge rework state, the issue
  durably into development, journals the Linear projection intent the
  crash-recovery sweep replays, delivers the stored packet, and returns
  the exact writer, in one transaction; a second escalation refuses.
- **Recovery never partially settles.** The legacy lease and receipt
  sweeps route CI-governed reviews through the strict atomic settlement
  only; a blocked settlement stays blocked until its proof is restored.
