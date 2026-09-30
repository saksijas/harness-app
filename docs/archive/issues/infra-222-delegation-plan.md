# INFRA-222 delegation plan: separate cell work claims from delivery state

Lead-owned plan (Fable, cell 83b52ed1, session 72789518). Packets are bounded,
disjoint-file subagent units recorded in the `subagent_packets` ledger.

## Shape

The redesign is additive. `lead_assignments` keeps its role as the packet
*delivery* ledger (published / acknowledged / superseded). Two new durable
tables carry what the delivery rows were being misused for:

- `work_claims` — durable issue ownership by cell, child lane and role
  (`development`, `harness`, `review`). Role-scoped, never globally exclusive
  by issue. Closed only by explicit issue completion.
- `worker_bindings` — the replaceable worker generation (session, profile,
  cmux surface) serving a stable `project_cells` row. Rotation retires one
  generation and binds the next in one CAS; the cell and its claims survive.

The worktree lease (`worktree_leases`) gains an exclusive-writer identity
(`writer_role`, `writer_ref`, `writer_generation`, `submitted_candidate_sha`)
so the Fable -> Sol -> Fable hand-over is a single CAS on the existing lease
row rather than a second candidate-copy protocol.

Migrations: 0062 (claims + bindings, with backfill), 0063 (lease writer).
0061 is reserved by the sibling INFRA-224 branch; the gap is harmless to
`db.py` (it applies any file not yet in `schema_migrations`). Sol may renumber
at integration if the branches land in the other order.

## Packets

| # | Scope | Files | Depends |
|---|-------|-------|---------|
| P1 | `work_claims` / `worker_bindings` schema, repositories, backfill | migrations/0062, work_claims.py, tests/test_work_claims.py | — |
| P2 | lease writer identity + atomic transfer CAS | migrations/0063, worktrees.py, tests/test_worktree_writer_transfer.py | — |
| P3 | claims opened at activation / targeting; supersession scoped to the exact target; claims closed on completion | cells.py, lead_assignments.py, issue_targeting.py, reviews.py (completion), their tests | P1 |
| P4 | read sites move from `lead_assignments` to claims: `_seat_lane`, `continue_work`, `_release_issue_lease`, `_pick_issue`, capped-seat handoff | cli.py, cmux_surfaces.py, tests | P1, P3 |
| P5 | rotation: `_finalize_transfer` swaps the worker binding; replacement launches in the leased issue worktree; handoff branch/HEAD refreshed from the lease at transfer, stale handoff refused | cells.py (rotation region), lead_rotation.py, handoffs.py, tests | P1, P3 |
| P6 | candidate submit hands the lease writer to Sol with the candidate SHA; REWORK_REQUIRED returns it unchanged; ACCEPT paths keep Sol as sole writer until merge-settle releases for cleanup | emission.py, merger_turns.py, tests | P2 |
| P7 | dashboard: project -> cells -> claims -> worker bindings, delivery states not shown as workflow | dashboard_sources.py, dashboard_render.py, tests | P1 |

Lead-direct: `tests/test_db.py` schema literal (60 -> 63), this document.

## Evidence

Focused regressions per packet plus the existing suites they touch. No
red-first ceremony; a diagnostic red run only where behaviour is uncertain.

## 2026-09-06 reopen: rework never returned the lease writer (PR2 OLD-2663)

Observed: candidate 36328406 handed the OLD-2663 worktree lease to Sol
(generation 2). Sol settled `corrections_required` at 16:39:28Z; the
review, correction packets, and lead wake were all journaled, but no
`worktree.writer_transferred` and no `worktree_lease.writer_return_refused`
event followed, and the lease still records `writer=sol`. Fable's
resubmission of 4d316345 is therefore refused by the fable -> sol CAS.

The only writer return today lives in `MergerTurnService._settle_and_release`
as a best-effort step AFTER settlement, guarded by an optional port. Every
verdict, from every entry point, passes through
`ReviewService.record_verdict`; that is where the return belongs.

Fix (transactional, per Sol's scope update): `ReviewService` takes the
lease-transfer port. For `corrections_required`, ONE transaction persists
the review row, journals the complete correction packet, and transfers the
exact unchanged issue-worktree lease sol -> fable (`transfer_writer_in`);
the Fable correction notification is delivered only after that commit.
Any refusal raises and rolls the whole rework settlement back: no review
row, no correction event, no lead delivery, the submitted verdict stays
`submitted` and retryable, and no correction wake is emitted.
`MergerTurnService._return_writer_to_fable` becomes a no-op when the lease
already names fable. Regression: emit -> hand over to sol ->
corrections_required -> lease writer is fable with the candidate sha
unchanged -> a fresh fable -> sol hand-over for the corrected sha succeeds;
plus a refused return leaves everything unsettled and retryable.

Reconcile (second packet): `ReviewService.reconcile_rework_lease` derives
the newest `corrections_required` review and its unchanged reviewed sha,
returns the still-sol-owned lease exactly once, and is a no-op afterwards;
`hermes-orchestrator rework-lease-reconcile --project P --issue I` wires it
so OLD-2663 can resubmit 4d316345 without a new state or protocol.

Live repair for OLD-2663 itself (lease 5b0a9d5b, still `sol`, gen 2) is an
operator action after activation, not part of this candidate.
