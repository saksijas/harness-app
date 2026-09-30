# INFRA-537 candidate notes: account-switch for Reviewer seats

`account-switch begin` refused every Reviewer seat
(`reviewer-seat:<project>`) with `identity_mismatch`, because the seat
proof started from a `project_cells` row, and a Reviewer seat has none.
That is by design: `reviewer_seats.py` and `review_seat_lane.py` explain
that a cell row would enroll the Reviewer in Builder intake, occupancy,
the response watchdog and lead rotation.

## Choice: a Reviewer-seat identity path, not a cell row

A cell row is the larger change, and a harmful one: every reader listed
above would start seeing the Reviewer. The switch needs only five
cell-shaped values (project, state, profile, session, lane). A Reviewer
seat already records all of them durably:

| Value | Durable source |
|---|---|
| `project_key` | the deterministic cell id `reviewer-seat:<project_key>` (`reviewer_seats.reviewer_seat_cell_id`) |
| `session_id`, `profile_alias` | the seat's ACTIVE `worker_bindings` row (written by `ReviewerSeatRegistry.register_in`, the one owner) |
| `state` | `active` while that row is active; a Reviewer seat has no `handoff_required` |
| `lane_role` | `review` (`cells.REVIEW_LANE`) |

The rest of the linkage is read exactly as for a Builder:

- the worker binding id and generation from `worker_bindings`;
- the active `role='lead'` `cmux_surface_bindings` row for the seat cell,
  which the managed review lane writes with `lane_role='review'`;
- the `profile_leases` row of the seat's alias, which is `review`-lane
  and holds the seat's project.

The change is in `src/hermes_orchestrator/account_switch.py`,
`_read_seat_rows`. It is the one reader behind both `_prove_seat` (at
`begin`) and `prove_seat_linkage_in` (inside every later write
transaction). When no cell row exists and the id starts with
`reviewer-seat:`, it builds the cell view from the active worker binding
(`_reviewer_seat_cell_view`). Any other id with no cell row refuses as
before. The prefix is copied, not imported, because `account_switch` is a
leaf module. A test pins it equal to
`reviewer_seats.REVIEWER_SEAT_CELL_PREFIX`.

Session, profile alias, running process and credential store resolve the
same way as for a Builder (INFRA-535): the session comes from the
requested/frozen `session_id`, the store from `ProfileRegistry` by
`source_alias`, and the running-process proof from that alias's config
directory and the frozen session's transcript. None of those paths reads
`project_cells`.

The automatic rotation stays Builder-only. The response watchdog and lead
rotation enroll seats from `project_cells`, so they still never see a
Reviewer (INFRA-406: no automatic switch for Reviewers). A Reviewer is
moved only by an explicit `account-switch begin`.

## Operations (Reviewer seat)

### begin

- **Entry point.** `hermes-orchestrator account-switch begin …` →
  `account_switch.main` → `AccountSwitch.execute` → `_prove_seat`, then
  `_begin`.
- **State change.** Unchanged from a Builder. One `BEGIN IMMEDIATE`
  writes `account_switch.begun`, whose `linkage` payload carries
  `cell_id=reviewer-seat:<project>`, `lane_role=review`, the worker
  binding id and generation, the cmux binding and surface, and the lease
  fields. The later phases run as for a Builder: `destination_verified`,
  preservation, `store_adopted`, `adopted`, `bound`, `completed`. The only
  external effect is the credential-store write into the seat alias's own
  store. No `project_cells`, `worker_bindings`, `reviewer_channels` or
  lease row is written, and the channel generation does not change, so
  review delivery is not interrupted.
- **Identity checks.** Before any write, and again inside the `begun`
  transaction, all of these must match:
  - the requested `session_id` and `source_alias` against the active
    worker binding (the cell view is that same row);
  - the requested `worker_generation` against that binding's generation;
  - the lead pane binding's session and alias;
  - the lease's project against the project in the cell id.

  The full `SeatLinkage` is frozen on `begun`.
- **Retry and recovery.** A second `begin` while the switch is open
  refuses `switch_in_progress`, names the open switch id and writes
  nothing. Recovery is `resume --switch-id ID`.
- **Refusal.** `identity_mismatch` covers:
  - no active worker binding ("reviewer seat … has no active worker
    binding");
  - a session or alias that does not match;
  - no active lead pane binding (for example a hand-registered seat that
    was never launched by the review lane);
  - no lease for the seat's project.

  A generation drift refuses `stale_generation`. All of these are zero
  writes. Every destination refusal is unchanged (`same_alias`,
  `destination_capped`, `store_in_use` and so on).

### resume

- **Entry point.** `account-switch resume --switch-id ID` →
  `AccountSwitch.resume`.
- **State change.** Continues from the last durable phase, exactly as for
  a Builder. At `bind` the cell check reads `active`, so the
  `handoff_required` → `active` `project_cells` update is skipped. It
  could never match a row anyway. The rotation-queue clear is a no-op,
  because a Reviewer has no queue row.
- **Identity checks.** `prove_seat_linkage_in` runs in every phase
  transaction and compares against the frozen linkage: the active worker
  binding (session, alias, generation), the lead pane binding and the
  review lease. A mismatch refuses `identity_mismatch`,
  `stale_generation` or `stale_identity`.
- **Retry and recovery.** A `resume` of a completed switch is a replay
  with zero writes (`_settled_outcome`). A crash after `begun` converges
  through one `resume`, which completes once.
- **Refusal.** The refusals above, with zero writes and no store write.
  `abandon` re-proves the same linkage (`_abandon_open`), so a seat that
  moved under an open switch could close by neither command. The fix is
  to stop the seat from moving, not to relax the proof: every supported
  writer of the frozen rows refuses while the switch is open (next
  section). The clearing command for all of them is to close the switch
  first, with `account-switch resume --switch-id ID` or `account-switch
  abandon --switch-id ID --by … --reason …`.

### Seat writers during an open switch (the fence)

The frozen linkage names three Reviewer rows. Each supported writer now
refuses while `open_switch_for_cell` names the seat, as Builders already
do (`cells.py` activation and `lead_rotation.py` claim):

- **`worker_bindings`: `ReviewerSeatRegistry.register_in`**, the single
  writer, behind `reviewer-seat register` and the lane's install. It
  refuses `ReviewerSeatRefused("account_switch_in_progress")` inside its
  own transaction, after the identical-replay return and before any
  write. The detail names the switch and both clearing commands.
- **Lead pane binding and lease: `ReviewSeatRecovery._relaunch`.** Before
  the checkout check, the lease and the launch it returns the status
  `account_switch_in_progress`. That is a wait with zero writes: nothing
  is launched, the daemon retries every tick, and `start-lane --lane
  review` exits 1. If a switch begins after that check but during the
  launch, the install's `register_in` refusal is caught and returned as
  the same status. The launched pane is then the lane's own
  unregistered session, adopted on the first tick after the switch
  closes (the existing orphan path), so no third workspace is created.
- **Lease: `ReviewSeatRecovery.release_lease`** (`start-lane --lane
  review --release`) returns `account_switch_in_progress` with zero
  writes and exits 1.

A live Reviewer is never relaunched (it is `seat_alive`), so the fence
only delays recovery of a dead Reviewer until the switch is closed.
`reviewer-seat rotate` moves only the channel, which is not in the
linkage.

### complete / rollback (abandon)

Both run unchanged. They reuse the same linkage proof, so the only
Reviewer-specific behaviour is the one described under `resume`: no cell
row is ever written. The INFRA-535 login settle also works unchanged for a
Reviewer seat: a `/login` to the destination completes the switch, and a
`/login` to any other account supersedes it.

## Section 2 cases

| Case | Chosen? | Test (`tests/test_account_switch_reviewer_seat.py`) |
|---|---|---|
| Normal success | yes | `test_cli_begin_moves_a_reviewer_seat_to_completed`: the CLI `begin` reaches `completed`, the seat store holds the destination, the linkage is `review`, and cells, bindings and leases are byte-identical |
| Duplicate or replay | yes | the same test (`resume` after completion is a zero-write replay); `test_a_replayed_reviewer_begin_and_resume_converge` (a second `begin` refuses `switch_in_progress` with zero writes, `resume` completes once, and a further `resume` writes nothing) |
| Stale input | yes | `test_a_mismatched_reviewer_identity_refuses_with_zero_writes` (wrong session, wrong alias, stale generation); `test_a_reviewer_seat_with_no_active_binding_refuses` |
| Competing writer during an open switch | yes | `test_a_reviewer_register_refuses_while_a_switch_is_open` (register refuses with zero writes, `abandon` closes, the same register then succeeds); `test_a_reviewer_switch_can_be_abandoned`; in `tests/test_review_seat_lane.py`: `test_a_dead_reviewer_waits_while_its_account_switch_is_open`, `test_a_switch_begun_during_the_launch_defers_the_install`, `test_release_refuses_while_the_seat_has_an_open_account_switch` |
| Interrupted external action | yes | `test_a_replayed_reviewer_begin_and_resume_converge` (crash after `begun`, before any store write). The later phases' crash windows use the Builder's code unchanged and are covered in `tests/test_account_switch.py`. |
| Competing mutation | yes | The linkage proof and the revision CAS are unchanged, and the Builder suite covers them. The Reviewer-specific competing writers are covered in the next row. |
| Follow-on lifecycle | yes | `bind` finds `active` and writes no cell row (normal-success test). The Reviewer channel and its generation are untouched, so delivery continues. |

Builder regression: `test_builder_switch_is_unchanged_beside_a_reviewer_seat`
(`development` linkage, cell `handoff_required` → `active`, Reviewer
binding untouched) and `test_a_builder_cell_without_its_row_still_refuses`
(`no project cell`, zero writes). The whole existing account-switch suite
also runs unchanged.

## Mechanism search (section 5)

- I searched for Reviewer-seat identity in `reviewer_seats.py`,
  `review_seat_lane.py`, `reviewer_channel_store.py` and
  `seat_matches_channel`. Every existing path keys a Reviewer seat on
  `reviewer_seat_cell_id` plus its active `worker_bindings` row. This
  change uses the same key. It adds no table, no state and no event type.
- I searched `account_switch.py` for other `project_cells` reads. The only
  ones are `_read_seat_rows` and the two guarded `handoff_required`
  updates in `_bind` and `_complete_by_login`. A Reviewer seat never
  reaches those updates.

## Credential renewal

`credential_renewal._bound_seats` filters seats by project through
`project_cells`, so a project-scoped renewal tick dropped a switched
Reviewer seat. It now also selects a seat whose cell id is
`reviewer_seat_cell_id(project)`. The host-wide tick (no project) was
already correct. Test:
`tests/test_credential_renewal.py::test_project_filter_selects_the_projects_reviewer_seat`.

## Caveats

- **Out-of-band edits still strand a switch.** The fence covers every
  supported writer. A direct database edit of the frozen rows would
  still leave a switch that neither `resume` nor `abandon` can close. The
  same is true for Builders.
- **`test_reviewer_seat_flip.py::test_candidate_ready_exits_one_for_a_real_seat_handoff_failure`
  fails on this branch, on its merge base `a9ce6771` and on
  `origin/main` `537c86a9`.** It predates this change.

- **Account separation is the lead's choice.** The switch does not check
  that the destination account differs from the project's Builder
  account. Alias names do not identify accounts after a mirror, so the
  existing `builder_profile_shared` rule cannot express it. Pick a
  destination that is not the project's Builder account.
- **Managed seats only.** A hand-registered seat with no lead pane binding
  refuses `identity_mismatch`. The PR2 and AO Reviewers must have been
  launched by the review lane (`start-lane --lane review`).
- **No dispatch fence.** The open-switch fence only gates Builder
  dispatch. Reviews keep flowing while the switch runs, which is the
  point: the running process picks up the mirrored credential in place.
