# INFRA-302 (reopened): fresh capacity before first seat, and the failed-launch reseat

Operator correction 2026-09-13 (INFRA-323 incident): a brand-new Builder was
seated on `max-a` before current capacity was proven; a bounded real-inference
probe later recorded `max-a` capped until 2026-09-20. Its first assignment
stayed `published` and unacknowledged, with no child, packet, Candidate, or
Review work, and `rotate-lead` refused because the fresh cell had no submitted
handoff. Two narrow extensions of the accepted INFRA-302 lifecycle close that
gap. Nothing here raises the safety cap, creates another Fable seat, evicts a
protected Candidate, or works outside the managed assignment plane.

## 1. Fresh real-inference capacity before first seat launch

`ProfilePool.acquire` (first seating) now applies the SAME strict
`_capacity_refusal` rule `reserve_replacement` already applied: with a
capacity-evidence port wired, a candidate is seatable only on a fresh
`available` fable-capacity observation (or a passed, still-fresh reset
horizon). A profile with no observation is not "eligible-to-probe" at first
launch any more; it must be probed first (`provider-probe --fable-capacity`
records the observation). `last_refusal` names every refused candidate's
evidence gap. An un-ported pool (no evidence port) keeps its historical
auth-health-only behavior. INFRA-205's narrower first-seat rule
(`_durable_cap_refusal`) stays available as the public
`ProfilePool.durable_cap_refusal` for callers that must prove "this profile
is durably capped" (the reseat below).

When first seating refuses every candidate, `dispatch` returns
`waiting_for_profile` with a new `DispatchResult.detail` carrying that
`last_refusal` text, so the operator sees the exact evidence gap (the lane
CLI already serializes the result with `dataclasses.asdict`).

`ProfilePool.eligible_replacements(project_key, exclude_alias, *, lane_role)`
is a read-only survey of every alias `reserve_replacement` would accept right
now (eligible, not cooling down, unleased, fresh capacity), in registry
order, mutating nothing. The reseat uses it to refuse ambiguity instead of
silently taking the first free alias.

## 2. Failed-launch reseat (`failed_launch_reseat.py`)

A failed-launch reseat is the owner-scoped recovery for a CURRENT cell whose
first assignment was never acknowledged and which holds no work, seated on a
durably Fable-capped profile. It is deliberately not a handoff and issues no
first-turn permit: the handoff/permit machinery protects TRANSFERRED
implementation custody, and this seat never had any. Its durable authority is
one row in `failed_launch_reseats` (migration 0096): one live row per cell and
one per replacement profile (partial unique indexes), so two cells can never
stage against the same subscription. Every phase is replayable from that row.

Sol correction f43f4cad (reviewed commit 4f7cb16): every durable
authorization predicate below lives in exactly ONE place,
`FailedLaunchReseat._prove_authorized`. Fresh staging calls it to
DISCOVER and record the incumbent/assignment/claim/lease/replacement
identities; every retry of a resumed `staged` row calls it AGAIN, with
the row's own recorded identities as `expected`, immediately before
ever re-asking `seater.stage`; and the transfer transaction calls it a
THIRD time, first, before `cells.transfer_failed_launch_in` -- because
the seat-stage call is awaited (an arbitrary-length gap) and a
`staged` row can sit through an arbitrary retry window before reaching
transfer. Any live difference from what was recorded -- a started
child or reserved packet, a Candidate/Review, a drifted claim/lease/
generation, the replacement no longer eligible (leased elsewhere,
claimed by another live reseat, capacity gone), or an intervening
rotation -- refuses (`IDENTITY_DRIFT:<field>` or the predicate's own
reason code) with the incumbent's ownership and the staged
replacement's publication untouched; there is never a second,
diverging copy of this logic.

Phase ordering (operator correction 2026-09-13T18:41Z), each phase idempotent:

1. **Stage.** In one `BEGIN IMMEDIATE` transaction `_prove_authorized`
   re-proves, live and on that connection: the cell is the incumbent's (exact
   session, `starting`/`active`, development lane) with exactly one active
   worker binding; exactly one non-superseded first assignment exists for
   that cell/session and it is still `published` (an acknowledged packet, no
   packet, or several packets refuse); any replay hold on it is unreleased
   and names the same project/issue/session; the packet's work claim is the
   cell's active development claim and its worktree lease is the same
   project/issue lease (the identity predicates `assignment_supersede`
   uses); there is zero custody -- no started child, no reserved packet, no
   Candidate provenance, no Review for the issue; the incumbent profile is
   durably capped (`durable_cap_refusal`), recording `capped_until`; the
   replacement is the UNIQUE eligible unleased alias
   (`eligible_replacements` minus any alias holding a lease or named by
   another live reseat), with its fresh provider-confirmed `available`
   observation recorded as `replacement_observation_id`; and no rotation
   currently OWNS the live claim/recovery slot host-wide
   (`lead_rotation.live_rotation_owner_in` returns none), since a reseat
   never runs beside an owned rotation. A cell merely PARKED in
   `rotation_queue` -- including one durably retried at
   `waiting_for_capacity`/`waiting_for_reseat`, whose `waiting_since` is
   re-stamped forever but is never an executability signal -- never
   refuses by itself: it never appended an ownership event, and the
   rotation side's own admission path (`LeadRotation._enter_rotation_queue`
   / `_live_reseat_exists_in`) already defers any FRESH rotation claim
   while a reseat row is live, so no overlap is possible either way. Any
   failure refuses with a reason code before any write. The row is inserted `staged` with a freshly minted replacement
   session id, then the replacement's VISIBLE managed seat is staged through
   the ordinary `CmuxLeadSeater.stage` beside the still-active incumbent.
   `managed_launches.STAGED_REPLACEMENT_SQL` recognizes that residual seat as
   a staged replacement when a `staged` reseat row names exactly its cell,
   session, and profile (in addition to the handoff+permit clause), so the
   residual sweeps skip it and `lead_seat_for` resolves it. A resumed call
   on an already-`staged` row re-runs `_prove_authorized` against the row's
   own recorded identities before ever re-asking `seater.stage` again.
2. **Transfer.** Only once the staged seat is proven exactly (binding id and
   profile) does `_prove_authorized` run once more, first, inside the
   transfer transaction; then `ProjectCellService.transfer_failed_launch_in`
   promotes the staged seat and retires the incumbent's (`_swap_seats_in`),
   then runs the shared ownership body `_transfer_ownership_in` factored out
   of `_finalize_transfer` (delete ONLY the exact capped profile lease,
   insert the replacement lease for the same project/lane, update the cell,
   CAS-swap the worker binding on the incumbent's own session, bind the seat
   package at the replacement generation), journals
   `project_cell.retirement_pending`, and refreshes the project team's Fable
   identity. When the development lane is package-managed and no frozen
   replacement package exists or can be bound, that call raises
   `RotationBlocked`, caught and converted to `TRANSFER_REFUSED` so the
   whole transaction rolls back with the incumbent untouched; a package-
   managed transfer that returns no `replacement_package_hash` at all
   refuses `SUCCESSOR_INCOMPLETE` rather than silently downgrading to an
   unmanaged transfer. In the same transaction the never-acknowledged packet
   is CAS-superseded and its SUCCESSOR published with the same issue,
   instruction, claim, and lease and the replacement's own session, profile,
   generation, and package -- proven with `composed_packet_complete` against
   the supported intake ACK guard's rules before commit -- and the replay
   hold is released naming the successor. The row becomes `transferred`.
   After commit the successor replays through the ordinary channel route.
   The capped alias's durable `capped` observation is what keeps it out of
   every later selection (the strict rule above); its lease row is gone, so
   only the in-process pool cooldown is set, never a durable row.
3. **Confirm and retire.** The replacement's authenticated semantic ACK of
   the successor arrives through the ordinary intake, never from the
   transition. While the successor is still `published` the transition
   reports `awaiting_ack` and writes nothing. That ACK is also the liveness
   proof of the replacement's channel: the reseat does not wait on channel
   registration before the transfer the way a rotation's completion report
   does, because nothing is retired until the ACK arrives, and a replacement
   that never comes up leaves the cell recoverable through the ordinary
   restore path for its now-current session. Once acknowledged, the
   incumbent's retirement is attempted (runner retirement, then the
   incumbent's cmux workspace closed): authoritative proof the incumbent's
   lead cmux binding is already `closed` (or absent) short-circuits the
   close call entirely; otherwise `CmuxLeadSeater.close_retired`'s own
   boolean is honored exactly -- it catches `CmuxError` and returns `False`
   rather than raising -- so an unconfirmed close reports `retirement_pending`
   and leaves the row `transferred`, never journaling completion. Only a
   confirmed (or already-closed) retirement CASes the row to `completed`
   `WHERE state = 'transferred'`; that CAS is the single writer of
   `project_cell.incumbent_retired`, so a concurrent or replayed completion
   whose CAS affects zero rows reports `already_completed` and journals
   nothing more. A rerun on a `transferred` row repeats the idempotent
   runner-retire and close-confirmation calls before CASing.

Refusals are reason-coded (`SESSION_MISMATCH`, `ASSIGNMENT_ACKNOWLEDGED`,
`NO_FIRST_ASSIGNMENT`, `MULTIPLE_ASSIGNMENTS`, `CUSTODY_PRESENT:<what>`,
`IDENTITY_DRIFT:<field>`, `INCUMBENT_NOT_CAPPED`, `REPLACEMENT_INELIGIBLE`,
`REPLACEMENT_AMBIGUOUS`, `REPLACEMENT_MISMATCH`, `ROTATION_BUSY`,
`SEAT_NOT_PROVEN`, `CAS_DRIFT`, `SUCCESSOR_INCOMPLETE`,
`TRANSFER_REFUSED`) and never write. `run()` additionally reports
`retirement_pending` (Phase 3, an unconfirmed incumbent workspace
close -- the row stays `transferred`) alongside its other phase
outcomes (`staged`, `transferred`/`awaiting_ack`, `completed`,
`already_completed`).

Operator entry point: `hermes-orchestrator failed-launch-reseat --cell <id>
--session <incumbent session> [--replacement <alias>] [--json]`, run through
the stable launcher; it composes the same collaborators `rotate-lead` uses
and prints the phase reached or the refusal. Re-running it is how a crash
window between phases converges.

## 3. Sol correction f43f4cad: authority boundaries the reseat depends on

- **Reservation honored at the authoritative boundaries, not only at reseat
  selection.** `ProfilePool` takes a `reservations: ReservationPort`
  (`reserved_aliases()`), implemented by
  `cells.FailedLaunchReseatReservations` (aliases named by a live `staged`/
  `transferred` reseat row) and wired at both production pool construction
  sites (the CLI composer and `runtime.py`). `acquire`,
  `reserve_replacement`, and `eligible_replacements` skip a reserved alias and
  name it in `last_refusal`. Independently of any pool snapshot,
  `ProjectCellService._create_cell` re-checks on its own lease-insert
  transaction that the chosen alias is neither named by a live reseat nor
  already held in `profile_leases`; a conflict rolls the whole cell creation
  back, releases the in-memory pool lease, and reports `waiting_for_profile`
  with the reason -- so a stale allocator that selected the alias before the
  reseat committed still cannot commit a lease. Restoring an existing durable
  lease is not an allocation and is never blocked.
- **Exact launched package at transfer.** For a package-managed development
  cell, `transfer_failed_launch_in` reads the frozen replacement package the
  staged launch recorded for the replacement session, proves it is stored,
  and binds exactly that hash at the committed generation (carrying the
  staged provider-session receipt); no frozen row or an unstored one refuses
  before any write, and the reseat converts that refusal into a rolled-back
  `TRANSFER_REFUSED`. A development successor must carry that non-null
  package (`SUCCESSOR_INCOMPLETE` otherwise), so the supported semantic ACK
  guard (`acknowledge_target_in`) accepts it.
- **Real CLI composition.** `_open_rotation_collaborators` (used by
  `rotate-lead` and `failed-launch-reseat`) now supplies the same
  collaborators `runtime.py` does: `worktree_leases` and `issue_git` (so
  `_rotation_lease` resolves the cell's bound issue lane and a first-turn
  permit records its lease, issue, branch, and head), the role-package binder
  as `packages`, and the seater's `replacement_packages` preview (so a staged
  replacement launch freezes its package identity).
- **In-place permit lease correction (live evidence 2026-09-13).** A permit
  issued by the lease-less composition recorded no worktree lease while the
  cell's live assignment bound one, and the transfer refused on the mismatch.
  `prepare_takeover`'s already-acknowledged branch now runs
  `_correct_or_renew_permit` BEFORE the expiry renewal (the live permit was
  both evidence-less and, by activation time, expired; corrected first, it
  carries a fresh window and the renewal finds nothing to do, whereas
  renewal first would reject the lease mismatch, revoke the permit, and
  abandon the staged replacement into a fresh handoff request): when the
  live active
  permit for the exact acknowledged identities has a NULL lease and the cell's
  rotation lease now resolves to exactly the lease the live assignment binds
  (same lease id, issue, project; live, fable-written), the permit is
  reissued in place in one transaction -- old permit revoked with the reason
  `lease evidence missing at issuance; reissued from the durable lease`, a
  fresh permit with the same handoff, cell, incumbent, replacement session and
  profile, binding, package, claim and assignment, the corrected lease fields,
  a fresh window, and `handoff_permit.issued` journaled with `reissued_from`.
  Anything short of that exact proof refuses closed with nothing corrected. No
  second replacement is ever created; the already-staged seat is reused.
- **Rotation and reseat exclusion, both directions, transaction-owned.**
  Rotation admission inserts no queue row and reports `waiting_for_reseat`
  while a live reseat row exists, and a fresh head claim re-reads the reseat
  table inside its own claim transaction. The reseat refuses `ROTATION_BUSY`
  only when a rotation actually OWNS the slot
  (`lead_rotation.live_rotation_owner_in`: newest open ownership event,
  renewed within the liveness bound, not yielded); a rotation merely parked in
  the queue waiting for capacity does not block the reseat, which is exactly
  the capacity-starved case the reseat exists for, and cannot become
  executable while the reseat is live.

## Live acceptance (Sol/operator-owned read-back)

Ingest the current INFRA-323 shape: cell on capped `max-a`, assignment
published/held, `max-d` provider-confirmed available and unleased. Expected
read-back: `failed_launch_reseat.staged` -> visible `max-d` seat staged ->
`failed_launch_reseat.transferred` with the `max-a` lease gone, the `max-d`
lease held by the same project, PR2 `max-b` and Agent Orchestration `max-c`
untouched, the successor assignment delivered to the replacement -> the
replacement's ACK -> `project_cell.incumbent_retired`. No synthetic handoff,
duplicate logical Builder, terminal injection, or raw database mutation.
