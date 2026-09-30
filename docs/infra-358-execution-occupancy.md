# Builder execution occupancy (INFRA-358, first delivery)

This is the review-contract record for the one changed operation,
"acquire and release a Builder execution slot", and the observed
test-first evidence behind it. It covers only the first delivery of
INFRA-358 -- counting Builder execution rather than issue lifecycle.
The Builder-owned selection policy and blocked-operation routing
sections of that issue are separate, later slices and are not
implemented here.

## The defect

The six-slot bound was correct; the counted entity was wrong.
`cells._OCCUPYING_ISSUE_STATES` counted every `admitted_issues` row in
`in_development` or `review` and called that the project's development
lane. `cells.development_lane_saturated` reused it, and the same
interpretation was duplicated or consumed by `project_driver`
replenishment, `work_context` admission headroom, `project_work_graph`
eligibility, `scheduler` selection, `issue_targeting` dispatch
(coarse and commit-time), `cli` idle refill and the lead wake
calculation.

Live PR2 on 2026-09-16 reported `development lane saturated (6/6)` from
three reviewed/stacked aggregate members (1ALL-3033, 1ALL-3046,
1ALL-3148), one held review (1ALL-3032), one completed diagnostic
(1ALL-3316) and one genuinely executing correction (1ALL-2704). Durable
child evidence showed only 2704 executing. A ready, disjoint task could
not refill. Raising the cap would have hidden the defect.

## 1. The changed operation

**Entry point.** `issue_targeting.compose_issue_target` /
`compose_issue_target_in` -- the supported target and idle-refill
operation the Stop-boundary daemon composes (`cli._dispatch_idle_lead`)
-- and `cells._activate_issue_transaction` for a queued dispatch. Both
re-prove `cells.development_lane_saturated` on their own
`BEGIN IMMEDIATE` connection. The readers are
`project_work_graph.build_graph`, `scheduler.select_dispatch`,
`work_context.work_context`, `project_driver.batch_status` and
`cli.continue_work`.

**State change and side effects.** No new table, no migration, no
counter and no reservation ledger. The slot is DERIVED from the rows
whose transitions already are the acquire and the release:

| Fact | Table | Role |
| --- | --- | --- |
| development claim | `work_claims` (`role='development'`, `state='active'`) | the ANCHOR: written in the same transaction as the assignment packet and the `admitted_issues` CAS, so it is the reservation itself |
| assignment lineage | `lead_assignments` (`published`/`acknowledged` live; any row = lineage exists) | retires the attempt when every row is superseded |
| manifest correction binding | `CandidateManifest.correction_binding` (digest-sealed) | names the ONE correction a replacement candidate retires |
| lifecycle position | `admitted_issues.state` | release points only, never the acquire |
| returned correction | `lead_corrections` (`pending`/`acknowledged`) | reacquires a handed-off issue; ends at `resolved` |
| live implementation child | `subagent_packets` (`state='reserved'`) | reacquires a handed-off issue |

`lead_children.state` is deliberately NOT read: INFRA-359 owns the
known stale resumed-invocation history in that table.

**The predicate, exactly** (`execution_occupancy.occupying_issue_ids`,
one bounded query per project):

```
occupies(issue) :=
      active development work_claims row for (project_key, issue_id)
  AND NOT (an assignment lineage exists for the issue with no live row)
  AND admitted_issues.state NOT IN ('done', 'cancelled', 'post_merge_acceptance')
  AND admitted_issues.state NOT IN ('paused')
  AND (
          admitted_issues.state NOT IN ('review', 'qa')
       OR an unresolved lead_corrections row exists ('pending'/'acknowledged')
       OR a reserved subagent_packets row exists
      )
```

`cells.development_lane_saturated(reader, project_key, issue_id, limit)`
delegates to it with `issue_id` excluded from its own count, so a
resume or replay is never refused by the slot it itself holds. `limit`
defaults to `MAX_BUILDER_EXECUTION_SLOTS` (6) and is narrowed -- never
raised -- by `effective_slot_limit(ThroughputPolicy.max_slices)`.

**Acquisition and release transaction sites.** All pre-existing; they
become the slot transitions because occupancy is derived from them.

| Transition | Site |
| --- | --- |
| acquire (queued dispatch) | `cells._activate_issue_transaction`: `WorkClaims.open_in` + `LeadAssignments.publish_in` + the `admitted_issues` CAS, one connection |
| acquire (target / refill) | `issue_targeting.compose_issue_target_in`: the same claim, the worktree lease, the package-bearing assignment, one `BEGIN IMMEDIATE` |
| release on submission / handoff to review | `queue.QueueService.transition` writing `review` |
| release on approved / held review wait | the same `review` row; a hold is recorded on its own axis and never reacquires |
| release on completed diagnostic / park / reassignment | `WorkClaims.close_in` / `close_for_issue_in` |
| release on cancellation and terminal settlement | the `done` transition (which closes every claim in that transaction) and `LeadAssignments.retire_terminal_in` |
| reacquire on a returned correction | `LeadCorrectionOutbox.deliver_in`, inside the reviewer's settlement transaction, before work starts |
| release on corrected-candidate handoff | `lead_outbox.retire_correction_in`, called by `CodexMerger._retire_bound_correction` in the same transaction as the replacement candidate's `wake_deliveries` insert |

**Identity and revision checks.** The exact `(project_key, issue_id)`
durable attempt rows -- never a timestamp, never "the newest row". The
candidate is always excluded from its own count. The commit-time
re-proof runs on the activation transaction's own connection.

**Retry and recovery.** A replayed compose returns the existing
reservation (`ComposedTarget.idempotent`) and writes nothing; the claim
open is idempotent. The correction-completion half of the release is
covered in section 5, and the single configured limit both the precheck
and the commit guard resolve in section 6. A crash between the durable write and delivery is
recovered by the existing derived replay responsibility in the channel
hub. Rotation retires a `worker_bindings` generation and leaves the
claim and the assignment untouched, so occupancy is reconstructed from
durable facts without inventing or dropping an attempt.

**Refusal behavior.** `IssueTargetingRefused` (targeting) or
`DispatchResult(status="project_busy")` (dispatch) with zero writes.

## 2. Applicable cases and where each is covered

All in `tests/test_execution_occupancy.py` unless noted.

| Case | Test |
| --- | --- |
| Normal success | `TestLivePR2Fixture::test_one_occupied_slot_selects_d4_and_starts_real_source_action` |
| Duplicate / replay | `TestReservationIsRaceSafe::test_duplicate_dispatch_returns_the_existing_reservation` |
| Stale input | `TestReleaseAndReacquisition::test_terminal_settlement_releases_even_with_a_stale_correction` |
| Interrupted external action | `TestReservationIsRaceSafe::test_rotation_neither_invents_nor_drops_an_attempt` |
| Competing mutation | `TestReservationIsRaceSafe::test_two_simultaneous_refills_for_the_last_slot`, `::test_commit_time_reproof_sees_a_competing_writer`, `tests/test_cells.py::test_daemon_and_idle_racing_activate_at_most_the_bound` |
| Follow-on lifecycle transition | `TestReleaseAndReacquisition` (review to correction, correction to review, pause/off, reserved child) |

Composed-path coverage outside this module:

* `tests/test_cli.py::test_intake_poll_idle_dispatch_refills_behind_six_non_executing_issues`
  -- the live PR2 shape through the real Stop-boundary poll: six
  `in_development`/`review` issues with no current attempt, the queued
  issue composed and then activated on ACK.
* `tests/test_cli.py::test_intake_poll_idle_dispatch_refuses_a_seventh_lane`
  -- six genuine attempts still refuse the seventh.
* `tests/test_lead_wakes.py::test_work_ready_wake_lists_every_runnable_issue_up_to_headroom`
  -- the lead wake's headroom, via `project_driver.replenishment_targets`.
* `tests/test_graph_claims_capacity.py` -- the graph gate and the
  canonical predicate still agree exactly, and a returned correction
  pulls a reviewed issue back into execution.

Guards proven unchanged: dependency block, conflicting writer claim,
resource ceiling, pause/off, throughput narrowing
(`TestUnchangedGuards`), plus review WIP, held-review custody, retained
worktrees, aggregate membership and claim retention
(`TestLivePR2Fixture::test_every_review_hold_claim_and_resource_guard_survives_the_refill`
and `tests/test_graph_claims_capacity.py::TestReviewOccupiesClaimsButNotExecution`).

## 3. Observed red run

The regression was written first and run against the deployed
lifecycle predicate. To reproduce that exactly,
`execution_occupancy.occupying_issue_ids` was temporarily replaced with
the pre-fix rule:

```sql
SELECT issue_id FROM admitted_issues
 WHERE project_key = ? AND state IN ('in_development', 'review')
```

Command: `.venv/bin/python -m pytest tests/test_execution_occupancy.py
-q -p no:cacheprovider -rf`

```
FFFFF..FFF.......                                                        [100%]

E       AssertionError: assert frozenset({'1... '1ALL-3316'}) == frozenset({'1ALL-2704'})
E         Extra items in the left set:
E         '1ALL-3148'
E         '1ALL-3046'
E         '1ALL-3316'
E         '1ALL-3032'
E         '1ALL-3033'

E       hermes_orchestrator.issue_targeting.IssueTargetingRefused: project 'demo''s development lane already holds 6 other occupying issues

E       AssertionError: assert True is False
E        +  where True = development_lane_saturated(<sqlite3.Connection ...>, project_key='demo', issue_id='1ALL-3400')

=========================== short test summary info ============================
FAILED tests/test_execution_occupancy.py::TestLivePR2Fixture::test_one_occupied_slot_selects_d4_and_starts_real_source_action
FAILED tests/test_execution_occupancy.py::TestLivePR2Fixture::test_every_review_hold_claim_and_resource_guard_survives_the_refill
FAILED tests/test_execution_occupancy.py::TestLivePR2Fixture::test_replenishment_and_targeting_read_the_same_one_slot
FAILED tests/test_execution_occupancy.py::TestReleaseAndReacquisition::test_correction_to_review_releases_the_slot
FAILED tests/test_execution_occupancy.py::TestReleaseAndReacquisition::test_review_to_correction_reacquires_atomically
FAILED tests/test_execution_occupancy.py::TestReleaseAndReacquisition::test_reserved_implementation_child_holds_a_handed_off_issue
FAILED tests/test_execution_occupancy.py::TestReservationIsRaceSafe::test_duplicate_dispatch_returns_the_existing_reservation
FAILED tests/test_execution_occupancy.py::TestReservationIsRaceSafe::test_two_simultaneous_refills_for_the_last_slot
8 failed, 9 passed in 1.50s
```

The same PR2 fixture read through the composed graph, scheduler and
work-context paths, still on the pre-fix predicate:

```
D4 parked_reason: development lane saturated (6/6)
D4 dispatch_eligible: False
selected: ()
capacity: {'work_slices': {'cap': 6, 'active': 6, 'available': 0},
           'workstreams': {'active': 6, 'admission_headroom': 0}}
```

After the fix, the identical fixture and the identical composed reads:

```
D4 parked_reason: None
D4 dispatch_eligible: True
selected: ('issue:1ALL-3400',)
capacity: {'work_slices': {'cap': 6, 'active': 1, 'available': 5},
           'workstreams': {'active': 1, 'admission_headroom': 5}}
```

```
.................                                                        [100%]
17 passed in 1.38s
```

## 4. What is deliberately unchanged

Claim retention, worktree retention, review WIP, held-review custody,
aggregate membership, dependency readiness, graph authorization,
file/resource claims, writer leases, pause/off intent and the host
resource guards all keep their own, wider axes.
`graph_lifecycle.OCCUPYING_ISSUE_STATES` and
`project_work_graph._OCCUPYING_ISSUE_RAW_STATES` remain the
lifecycle-wide claim-retention vocabulary and are now documented as
such; `cells._LIFECYCLE_ACTIVE_ISSUE_STATES` survives only to define
`_LANE_BINDABLE_ISSUE_STATES`. No configured cap is raised: the bound
stays six and `ThroughputPolicy.max_slices` can only narrow it.

## 5. Correction b17f2a24 P1 — the correction-completion lifecycle

`lead_corrections` had no production transition out of `acknowledged`:
`deliver`/`deliver_in` writes `pending` and
`LeadCorrectionOutbox.acknowledge` moves it to `acknowledged`, and
nothing ever ended it. Because Builder execution occupancy counts an
unresolved correction, every corrected issue kept one implementation
slot until terminal settlement — recreating the starvation this change
exists to remove. The first delivery's release test papered over it by
inventing `state='resolved'` with raw SQL that no entry point wrote.

**The retirement site.** `CodexMerger.register_wake`, immediately after
the `INSERT INTO wake_deliveries` that registers the replacement
candidate's reviewer wake, inside that same transaction
(`_retire_superseded_corrections`). There is no state in which the
replacement wake is durable and the correction it completes is not; a
crash before that transaction simply leaves the correction active and a
replay completes it.

**The binding.** `lead_outbox.retire_correction_in` is identity-bound
and refuses anything it cannot prove:

| Input | Must equal |
| --- | --- |
| `correction_id` | an existing `lead_corrections` row |
| `project_key`, `issue_id`, `branch`, `reviewed_sha` | that row's own stored columns |
| `replacement_candidate_sha` | a sha *different from* `reviewed_sha` |

It compare-and-sets `state` out of `('pending','acknowledged')` into
`lead_outbox.RESOLVED_CORRECTION_STATE` and journals one
`lead_correction.resolved` event carrying correction id, issue, branch,
reviewed sha, replacement candidate sha, replacement event id and the
predecessor state. No migration: `lead_corrections.state` carries no
CHECK constraint (migration 0009), and the journal event supplies the
`resolved_event` / `resolved_candidate` linkage.

**Which correction.** The lead names it:
`candidate submit ISSUE --correction <id>` (also `candidate-ready
--correction <id>`). Nothing is inferred from issue, branch or wake
history — the previous shape selected every unresolved correction on
the same project/issue/branch whose `reviewed_sha` had any historical
wake, so one resubmission retired two outstanding corrections at once
(INFRA-358 correction 362ca8b2 P1). `superseded_correction_ids_in` and
that inference are deleted.

`lead_outbox.prove_correction_binding` runs at the submission boundary,
before any manifest exists, and returns the binding sealed into the
manifest digest:

| Binding field | Proven against |
| --- | --- |
| `correctionId` | an existing `lead_corrections` row |
| `projectKey`, `issueId`, `branch` | that row's own columns equal this submission's |
| `reviewedSha` | that row's column; differs from the candidate sha AND is a strict ancestor of it (`git merge-base --is-ancestor`, via `git.Git.is_ancestor`) |
| `payloadSha256` | `payload_digest` of the row's durable `packets_json` — the digest the lead acked |
| `replacementCandidateSha` | the frozen candidate sha |

Typed zero-write refusal codes (`lead_outbox.CorrectionBindingRefused`,
`.code`):

| Code | When |
| --- | --- |
| `correction_binding_required` | unresolved corrections exist for this project/issue/branch and none was named; the detail lists their ids |
| `correction_binding_absent` | the named correction id does not exist |
| `correction_binding_foreign` | it names a different project, issue or branch |
| `correction_not_active` | it is already `resolved` (or otherwise not `pending`/`acknowledged`) |
| `correction_binding_stale` | its `reviewed_sha` equals the candidate sha, or is not a strict ancestor of it |

With no unresolved correction and no `--correction`, submission proceeds
with no binding and retires nothing. With two unresolved corrections and
one named, only the named one is retired; the other stays active and
keeps its Builder execution slot.

**Cases.** Duplicate handoff — the wake row already exists and the
correction is already resolved; replay is decided from the journaled
event naming this exact replacement, so nothing is written and nothing
is journaled. Stale/foreign correction id, issue, branch, reviewed sha,
project or a replacement equal to its own reviewed sha —
`CorrectionRetirementRefused` with zero writes, the correction still
active. Competing new correction — the old one is retired and the new
one (returned against the replacement) stays `pending`, so occupancy
reflects the winner and the issue keeps its slot. Terminal settlement is
no longer held by a retired correction
(`terminal_ownership._pending_correction` is now spelled positively as
`state = 'pending'`; under its old `!= 'acknowledged'` spelling a
resolved row would have held settlement forever).

## 6. Correction b17f2a24 P2 — one authoritative effective limit

`effective_slot_limit(...)` was resolved only for the idle read-only
precheck. `compose_issue_target`/`compose_issue_target_in` exposed no
limit and `cells._activate_issue_transaction` called
`development_lane_saturated` without one, so every commit-time re-proof
silently used six and a configured narrower bound was advertised but
never enforced.

**Precedence, defined once** in
`execution_occupancy.resolve_slot_limit`:

```
limit = min(MAX_BUILDER_EXECUTION_SLOTS,
            ThroughputPolicy.max_slices        if set,
            implementer role binding max_slices if set)
```

Narrowing only, and it composes: a role binding narrows the global
policy and can never widen it, the global policy can never widen the
contract bound, `None` on either side does not narrow, and the result is
at least 1. `execution_occupancy.configured_slot_limit(settings,
project_key)` is the single production entry point that turns a resolved
`Settings` into that integer; a settings object without the expected
shape contributes no narrowing.

**Threaded through**, precheck and commit guard alike:

Every `slot_limit`/`limit` parameter is now **required and
keyword-only** (INFRA-358 correction 362ca8b2 P2): an optional one meant
an un-threaded production caller silently enforced six while the
precheck advertised something narrower. The only surviving default six
is inside `resolve_slot_limit`, when configuration supplies nothing
narrower (`slot_limit_for(None, project)` routes an unwired composer
through exactly that).

| Path | Where the limit enters |
| --- | --- |
| idle Stop-boundary refill | `cli._dispatch_idle_lead` resolves once, then passes `slot_limit` to `graph_snapshot`, to the `_still_eligible` graph re-proof and to `compose_issue_target` |
| explicit development target | `cli` target-issue → `compose_issue_target(slot_limit=configured_slot_limit(settings, project))` |
| harness follow-up target | `cli` target-issue → `target_harness_followup(slot_limit=…)` |
| daemon dispatch | `ProjectCellService(slot_limits=…)` → `_dispatch_locked` pre-check, `_graph_selected_issue`, and `_activate_issue_transaction` → `_activate_issue_body` → `development_lane_saturated(limit=…)` |
| ACK activation | `acknowledge_target(_in)(slot_limit=…)` from `ChannelHub(slot_limits=…)`, `LeadIntakePoll(slot_limits=…)` and the `target-issue-ack` CLI |
| residual same-scope continuation | `ResidualDispositionStore(slot_limits=…)` → `compose_issue_target_in(slot_limit=…)` |
| seat recovery | `DevSeatRecovery._pick_issue` → `_graph_selected_issue(slot_limit=…)` |
| continuation | `cli.continue_work` |
| graph / scheduler | `build_graph(slot_limit=…)` (required) carries `WorkGraph.execution_slot_limit` (a required field); `select_dispatch` bounds issue picks on it; `graph_snapshot` forwards it; `Scheduler(slot_limits=…)` planning |
| dashboards / remote / orientation | `DashboardSources`, `remote.PhotonProjectStatus` and `orientation(slot_limits=…)` all resolve from their own `Settings` |
| wake graph narrowing | `intent_revision.work_ready_graph_eligibility(slot_limit=…)` |
| replenishment / wake | `project_driver._lane_headroom`, `replenishment_targets`, `batch_status`, `LeadTerminalWakes.commit_work_ready` |
| work-context reporting | `work_context(slot_limits=…)` (required) — one integer for `work_slices.cap`, `workstreams.admission_headroom`, the `ready_backlog` it offers and the graph snapshot it renders |
| dependency-only readers | `issue_dependency_readiness` / `review_readiness` / `packet_admission` build under `resolve_slot_limit()` and say why: the capacity gate cannot change a dependency or child-slot answer |

The compositions that own configuration (`cli`, `runtime`) pass
`configured_slot_limit` bound to their resolved `Settings`, so the
coarse pre-check and the `BEGIN IMMEDIATE` re-proof can never disagree.
Replay exemption is unchanged and applies only to the candidate's own
already-held slot.

### Tests for the correction round

| Requirement | Test |
| --- | --- |
| pending and acknowledged occupy; the exact handoff releases without terminally completing the issue | `TestCorrectionCompletionLifecycle::test_pending_then_acknowledged_work_occupies_then_handoff_releases` |
| replay writes and journals nothing | `::test_replay_of_the_same_handoff_writes_and_journals_nothing` |
| stale/foreign correction id, issue, branch, reviewed sha, project, replacement candidate | `::test_stale_or_foreign_identity_refuses_with_zero_writes` (parametrized) |
| competing new correction, two connections, both orders | `::test_two_connections_race_the_handoff_and_a_new_correction` |
| a correction on another reviewed sha / branch stays active | `::test_a_correction_on_another_reviewed_sha_stays_active`, `::test_a_foreign_branch_correction_is_never_retired` |
| interrupted submission | `::test_a_crash_before_the_handoff_leaves_the_correction_active` |
| no raw-SQL shortcut left | `TestReleaseAndReacquisition::test_correction_to_review_releases_the_slot` now drives `LeadCorrectionOutbox.acknowledge` and `CodexMerger.register_wake` |
| `max_slices=1` through the real Stop-boundary idle dispatch | `tests/test_cli.py::test_intake_poll_idle_dispatch_honours_a_narrowed_configured_cap` (and `::…_still_refills_the_last_narrowed_slot`) |
| two connections + barrier race the last configured slot | `TestOneAuthoritativeEffectiveLimit::test_two_connections_race_the_last_configured_slot` |
| explicit target under a narrower limit | `::test_compose_commit_guard_enforces_the_narrow_limit` |
| armed daemon activation under a narrower limit | `tests/test_cells.py::test_daemon_dispatch_enforces_a_narrowed_configured_slot_limit` |
| continuation under a narrower limit | `tests/test_cli.py::test_continue_work_honours_a_narrowed_configured_slot_limit` |
| graph, scheduler, replenishment/wake and work-context agree | `::test_every_reader_agrees_with_the_commit_guard` |
| six-success / seventh-refusal default plus own-slot replay | `::test_default_policy_keeps_six_success_and_a_seventh_refusal`, `::test_own_slot_replay_is_never_refused_by_its_own_limit` |
| the precedence rule itself | `::test_precedence_is_documented_and_narrowing_only` |

## 7. Correction 34ca2cd4 P1 — the durable reservation

The binding from section 5 was proven only as a pure read at the
submission boundary; the durable compare-and-set did not run until wake
registration. Two replacement candidates could therefore both PROVE the
same active correction and both go on to write an immutable manifest,
capture provenance and hand the worktree's writer lease to Sol before
the loser was refused — stranding custody on the loser and leaving an
orphan manifest.

**The protocol.** `lead_outbox.reserve_correction_binding_in` runs in
one `BEGIN IMMEDIATE` transaction, called by `CandidateEmitter.emit`
**after** the pure proof and **before** the manifest write, the
provenance capture and the writer-lease transfer
(`merge_flow._reserve_correction_binding` wires it). It re-proves the
row (active state, every identity field, the payload digest) and
journals `lead_correction.reserved` under a **deterministic** event id:

```
uuid5(_RESERVATION_NAMESPACE,
      "lead-correction-reservation:<project>:<correction_id>[:<epoch>]")
```

`events.event_id` is the primary key, so that id **is** the
compare-and-set. The payload names the replacement candidate sha,
branch, issue, reviewed sha, payload digest and replacement event id.

| Case | Outcome |
| --- | --- |
| first candidate | INSERT wins; it alone may publish |
| different candidate, pre-check inside the transaction | `correction_binding_competing`, zero handoff writes |
| different candidate, losing the INSERT | `sqlite3.IntegrityError` race guard → same typed refusal |
| same candidate replaying | finds its own reservation, writes nothing, and **reuses the replacement event id it reserved**, so the retry converges on one manifest and one wake |

**Transaction boundaries.** Reservation: its own `BEGIN IMMEDIATE`,
before any irreversible side effect. Registration: `retire_correction_in`
additionally requires the active reservation to name exactly this
candidate **and** this replacement event before the state CAS, in the
same transaction as the `wake_deliveries` insert. Release:
`release_correction_reservation_in`, inside the candidate-withdrawal
transaction (`CandidateWithdrawal._release_correction_reservations`),
alongside the lease return and the wake withdrawal.

**Epochs and release.** A release journals
`lead_correction.reservation_released` and thereby advances the epoch,
so the current epoch's deterministic id has no event yet and the
correction reads as free — while the compare-and-set still decides every
race within the new epoch. The release refuses `correction_not_active`
when the correction has already been retired (the reserved candidate
won), which is the CAS against a concurrent registration; that refusal
unwinds the whole withdrawal.

**Replay and interruption.** A crash after the reservation but before
the manifest or the registration is recovered by replaying the same
candidate's submit. Because the correction is resolved only by its own
reserved candidate, `prove_correction_binding` treats "already resolved
and reserved by this very candidate" as an idempotent replay rather than
`correction_not_active`; any other candidate still refuses.

## 8. Correction 34ca2cd4 P2 — two broken compositions

1. **Child-completion hook** (`cli`): the documented default-six
   fallback for an unreadable repo config passed `slot_limit=None` into
   `commit_work_ready`, which requires an int; the exception was
   swallowed by `suppress(Exception)` and no work-ready wake was
   emitted. It now passes `resolve_slot_limit()` — an integer, the
   authoritative contract bound.
2. **Photon reporting** (`remote/photon_status`): `_graph_snapshot`
   called `graph_snapshot(graph, now=moment)` — the wrong signature — so
   every report caught the `TypeError` and rendered "work graph:
   unavailable (not deployed)" while the implementation was present. It
   now calls `scheduler.graph_snapshot(database, project_key, now=…,
   slot_limit=configured_slot_limit(settings, project_key))` and reports
   cap, occupancy, headroom and eligibility. The detail line gained
   `slots=<occupied>/<cap> headroom=<n>`.
