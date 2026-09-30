# INFRA-337: graph-driven work lifecycle — completion evidence

Umbrella closure for INFRA-338 (PR260, merge `d7a3ccea`), INFRA-339 (PR269,
merge `7506320b`) and INFRA-340 (PR273, merge `fc705e8`), all merged and
active since 2026-09-15. This document is the completion/bypass-audit
evidence `docs/roadmap/agent-orchestration.work-graph.json` cites for
`roadmap:graph-migration-complete`, `roadmap:graph-review-verification` and
`roadmap:graph-adoption-recovery`, all now marked `done`.

## a. Bypass audit

Every production entry point that schedules or admits work, checked by
reading the current code (not by re-deriving from the issue descriptions).
"Consults graph readiness/resource rules" means the call site reads
`project_work_graph`/`scheduler` state (readiness, dependency edges,
dispatch eligibility, execution identity) inside the same decision, not
merely that the module imports something graph-adjacent.

| Entry point | file:function | Consults graph? |
|---|---|---|
| Issue dispatch (idle-boundary) | `src/hermes_orchestrator/cli.py:17982` `_dispatch_idle_lead` | Yes — `scheduler.graph_snapshot` (cli.py:18078) produces `graph_eligible` via `selected_issue_ids`, and `project_work_graph.issue_dependency_readiness` (cli.py:18085) gates every ranked candidate before a target is composed. |
| Issue dispatch (explicit) | `src/hermes_orchestrator/cli.py:26765` `target-issue` handler → `src/hermes_orchestrator/issue_targeting.py:1241` `compose_issue_target` → `:389` `_prove_development_target` | Yes — `_prove_development_target` calls `project_work_graph.issue_dependency_readiness` (issue_targeting.py:493-498) and refuses `IssueTargetingRefused` when the issue is not dependency-ready. The idle path and the explicit CLI path share this one predicate. |
| Auto-admit (INFRA-540 `auto_admit_low_water`) | `src/hermes_orchestrator/graph_auto_admit.py:141` `GraphAutoAdmit.tick` → `:253` `_candidates` | Yes — `_candidates` only admits `WorkNode`s with `node.state == "ready"` (graph_auto_admit.py:260); a `blocked`/`planned` step is never a candidate. |
| Managed packet reservation (`create_packet`/`reserve`/`adopt`) | `src/hermes_orchestrator/cli.py:13310` `create_packet`; `src/hermes_orchestrator/subagent_packets.py:976` `SubagentPackets.reserve`; `src/hermes_orchestrator/packet_admission.py:494` `PacketAdmission.admit` (`_admit` at :546); `src/hermes_orchestrator/packet_admission.py:209` `reservation_guard_in` | Yes for the transition that matters (`planned`→`reserved`/adoption): `reservation_guard_in` composes `scheduler.graph_snapshot`/`select_dispatch` and requires the packet's own node `dispatch_eligible` (packet_admission.py:258-273), plus `project_work_graph.issue_execution_active` for the parent issue (packet_admission.py:321-327). `create_packet` itself (cli.py:13310) does **not** call the guard — by design: a packet is only `planned` at creation, and the graph/capacity gate runs at `reserve`/`adopt` time, the same guard for both the launch-time CLI path and the `adopt_packet` hermes-command path (cli.py:13391, `reservation_guard_in`). |
| Review offer/admission | `src/hermes_orchestrator/codex_merger.py:4206` `CodexMerger.register_wake` (readiness at :4488) and `:5697` `admit_wake` (readiness at :5840) | Yes — both re-check `project_work_graph.review_readiness` on the admitting connection; `admit_wake`'s CAS refuses with zero writes when the graph currently refuses the issue's review (codex_merger.py:5727-5732). `src/hermes_orchestrator/merger_turns.py:2348` `_release_one` runs the same `review_readiness` check first as a cheap advisory pre-check (merger_turns.py:2379-2390) before the authoritative one inside `admit_wake`. |
| INFRA-383 advance review | `src/hermes_orchestrator/merger_turns.py:5159` `MergerTurnService.advance_review` | No graph call directly — its own docstring states it "opens no pull request, discovers no pull request, reads no CI, and writes no settlement"; it only records `review.advance_evidence` or a `corrections_required` verdict via `ReviewService.record_verdict_in`. It shares `check_submission_gates` (merger_turns.py:4571) with `submit_review`, and neither of those gates reads the graph either. This is not a bypass: `advance_review` never makes an admission/scheduling decision — the actual admission for the SAME candidate still crosses `admit_wake`'s graph-gated CAS once it reaches the slot, unchanged. |
| Verification | `src/hermes_orchestrator/verifier.py:1402` `Verifier.run_verified` | Yes — in the same transaction that records the receipt, it calls `graph_lifecycle.reconcile_in` (verifier.py:1647-1655) to complete any roadmap `verification_receipt` binding naming that exact gate/tree hash, so successors release atomically with the receipt rather than waiting for a later repair tick. |
| Correction return (graph-discovered same-scope) | `src/hermes_orchestrator/graph_same_scope.py:218` `return_same_scope_in` | Yes — this function's own purpose is the graph-side return: it updates the graph node state and journals `work_graph.node_state` (graph_same_scope.py:674) in the same transaction as the assignment/claim restore. |
| CI repair routing | `src/hermes_orchestrator/ci_settlement.py:230` `CiSettlementTick` (`tick_project` at :287); `src/hermes_orchestrator/codex_merger.py:7622` `register_ci_repair`; `:8526` `deliver_ci_repair` | **No.** Grepped for `graph`/`readiness`/`work_graph` across `ci_settlement.py` and both `codex_merger.py` methods: zero hits. `CiSettlementTick` is explicitly decoupled from graph state by design (its own module docstring: "This module never imports `codex_merger` or `codex_queue`" — it talks to `CiWindow`/`ReviewService` and two narrow local ports instead) and it operates on **already-merged** candidates (post-merge CI custody, not new-work admission), so there is no graph node left un-terminal for it to gate against. **Named as a remaining separate scheduling decision**: whether/when a CI-repair wake is registered and delivered to Sol's reviewer thread is decided entirely from the `CiWindow` ledger and CI provider state, never from graph readiness or the shared worker-slot resource rules the other seven entry points above all consult. |

Downstream delivery mechanisms that are not themselves admission decisions
(`src/hermes_orchestrator/lead_intake.py:657` `LeadIntakePoll.next_offer`)
were checked and excluded from the table above: they deliver work that an
earlier, graph-gated step already admitted (corrections, wakes,
assignments), and read no independent scheduling predicate of their own.

**Conclusion for the completion gate**: every entry point that admits or
schedules *new* work (issue dispatch — both idle and explicit —, auto-admit,
packet reservation/adoption, and review admission) consults graph
readiness/resource rules inside the same transaction as the decision.
Verification and correction-return both write the graph directly as part of
their own transaction. The one exception is CI repair routing
(`CiSettlementTick`), which is a **remaining separate scheduling decision**:
it schedules reviewer-repair wakes for already-merged work from CI/window
state alone. This is consistent with INFRA-337's completion text ("no
required issue/packet/review/verification path bypasses graph readiness/
resource rules") because CI repair is post-merge custody of a already-Done
graph node, not a competing admission path for open work — but it is named
here rather than silently folded into "done," per the issue's own
instruction.

## b. Recovery/replay proof

Each boundary maps to an existing regression test, run this session:

| Boundary | Test | File |
|---|---|---|
| Admission | `test_lost_notification_is_recovered_exactly_once_after_restart` | `tests/test_graph_recovery_admission.py:202` |
| Launch | `test_delivery_interrupted_after_dispatch_receipt_recovers_once_on_restart` | `tests/test_graph_recovery_launch_result.py:77` |
| Result | `test_settlement_receipt_lost_before_restart_is_recovered_exactly_once` | `tests/test_graph_recovery_launch_result.py:296` |
| Completion | `test_verification_completion_interrupted_before_successor_recovers_once` | `tests/test_graph_recovery_completion.py:147` |
| Completion | `test_review_merged_completion_interrupted_before_binding_tick_recovers_once` | `tests/test_graph_recovery_completion.py:234` |

Command and result (foreground, guarded):

```
uv run pytest tests/test_graph_recovery_admission.py \
  tests/test_graph_recovery_launch_result.py \
  tests/test_graph_recovery_completion.py -q -p no:cacheprovider
.....
5 passed in 1.16s
```

The two `test_graph_recovery_completion.py` tests initially failed with
`TypeError: build_graph() missing 1 required keyword-only argument:
'slot_limit'` — a pre-existing signature drift (`build_graph` gained a
required `slot_limit` kwarg under INFRA-358, after this test file was
written) unrelated to this closure's scope. Fixed the one local helper,
`_successor_selected` (`tests/test_graph_recovery_completion.py:138`), to
pass `slot_limit=6`, matching the same literal every other passing caller
of `build_graph` in this suite uses (e.g. `tests/test_execution_occupancy.py`,
`tests/test_graph_claims_capacity.py`). See caveats below: this same drift
is present, unfixed, in four other test modules outside this closure's
scope.

## c. End-to-end evidence on the activated revision

Given by the lead from live state (not independently re-derived by this
worktree, which has no live-database or Linear access):

- **2026-09-24/25 autonomous Builder → Merger → correction → Builder loop,
  no manual relay:** INFRA-383 candidate `28b9c9eb` received Merger
  correction `eaa5d634`; the Builder resubmitted `9756f3ba` with
  `--correction`; it merged as PR #510 (merge `e8e19ae9`).
- **INFRA-525** was corrected via `9eccf648` and activated as generation
  253.
- **INFRA-540 graph auto-admit** (`GraphAutoAdmit.tick`, section a above)
  admitted INFRA-332 and INFRA-337 itself to this Builder directly from the
  graph.

These are recorded as given; this worktree did not independently query live
state to reproduce them.

## d. Unmet / caveats

- **CI repair routing is a real, intentional bypass** of graph readiness —
  see section a. It is post-merge custody, not new-work admission, so it
  does not violate the "no required path bypasses graph readiness" gate,
  but it is not graph-driven either and should stay named rather than
  implied closed.
- **Pre-existing, out-of-scope test drift**: `build_graph()`'s required
  `slot_limit` kwarg (INFRA-358) left 13 tests across four modules broken
  before this session started — `tests/test_queue_add_bound.py` (3),
  `tests/test_work_graph_cli.py` (4), `tests/test_graph_verification_evidence.py`
  (3), and `tests/test_task_completion_successors.py` (3). Confirmed by
  running them; none were touched by this closure's roadmap/doc change, and
  fixing all of them is outside this task's one-commit scope. Only the two
  recovery-boundary tests cited in section b, which this document relies on
  as proof, were fixed.
- **No live Linear or live-graph query** was performed from this worktree
  (constraint of the environment, not of the task): the roadmap-alignment
  claim in `roadmap:graph-adoption-recovery`/`roadmap:graph-migration-complete`
  rests on the git evidence (PR numbers, merge shas) plus the lead-supplied
  live evidence in section c, not on an independent live-state read.
- INFRA-280 (Work/Attempt/Dependency storage consolidation), INFRA-298
  (managed-artifact cleanup) and INFRA-304 (outcome measurement/
  simplification) remain explicitly out of scope, per INFRA-337's own
  "Delivered"/"Remaining implementation" text — this closure does not
  declare them complete and the roadmap keeps their nodes `planned`.
