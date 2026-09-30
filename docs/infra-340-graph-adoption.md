# INFRA-340: graph adoption audit, recovery proof, and roadmap alignment

Scope: this document is the audit artifact for Linear INFRA-340, item 1 (enumerate
every issue/packet/review/verification admission, continuation and result entry
point and cite the exact readiness/resource predicate each calls) and item 2
(reconcile the checked-in roadmap against the repo-derivable node list). Item 3
(restart/replay proof) is delivered as three new test modules; see
[Recovery proof](#5-recovery-proof-item-3) below for a pointer and summary, and
each test module's own docstrings for the detailed narrative.

Method: every row below was produced by reading the cited source at the cited
line, not by inference from names or commit messages. Where a caller composes
more than one predicate, every predicate in the composition is listed in call
order. No live database or Linear query was used (this worktree may not touch
either); "still consulted" / "retired" verdicts come from `grep -rn` across
`src/` and `tests/` for the named symbol, read in context.

## 1. Entry-point table

| Area | Entry point (kind) | File:line | Predicate(s) called, in order |
|---|---|---|---|
| Issue admission | `cli.py` `queue-add` (CLI action) | `src/hermes_orchestrator/cli.py:16545-16576` | Without `--roadmap-node`: `QueueService.admit` (`src/hermes_orchestrator/queue.py:133`) -> `admit_in` (`queue.py:139`) -> `_validate_admission`, `project_is_decommissioned` (`queue.py:158`). With `--roadmap-node`: `graph_lifecycle.admit_bound_in` (`src/hermes_orchestrator/graph_lifecycle.py:513`), which calls `queue.admit_in` then `bind_node_in` (`graph_lifecycle.py:~470`) in the SAME transaction. |
| Issue admission (graph-bound write) | `graph_lifecycle.admit_bound_in` (action) | `graph_lifecycle.py:513-552` | `QueueService.admit_in` (`queue.py:139`); node/project match checks inline; `bind_node_in` (`graph_lifecycle.py` just above, computes `scope_hash`). |
| Issue activation | `cli.py` `target-issue` -> `issue_targeting.target_issue` (CLI action, coarse pre-check) | `src/hermes_orchestrator/issue_targeting.py:595-613` (also the read-only preview path at `issue_targeting.py:400-420`) | `issue_row["dependency_ready"]` hard gate (`issue_targeting.py:410` and `:605`); `cells.development_lane_saturated` (`issue_targeting.py:414` and `:608`, defined `src/hermes_orchestrator/cells.py:594`). Does **not** call `scheduler.graph_snapshot`/`_graph_selected_issue` itself — see Finding 2. |
| Issue activation (commit) | `issue_targeting.acknowledge_target_in` -> `cells.activate_admitted_issue_in` (action, transactional re-proof) | `issue_targeting.py:957-966` calling `cells.py:1471` | `activate_admitted_issue_in` (`cells.py:1471`) wraps `_activate_issue_body` (`cells.py:1012`, body read at `cells.py:1060-1180`) with `harness=False`. Inside, for a fresh (non-replay) activation: `execution_allowed` (system wind-down), `prior_state in _RUNNABLE_ISSUE_STATES`, `issue_row["dependency_ready"]` (`cells.py:1117`), `development_lane_saturated` (`cells.py:1130`), `_graph_selected_issue` (`cells.py:1151`, defined `cells.py:639`) which itself calls `scheduler.graph_snapshot`/`selected_issue_ids` (`cells.py:686`), then a pending-`operator_decisions` check (`cells.py:1161-1166`). A REPLAY of an already-`in_development` issue is exempt from all of the above except the guard/hold checks (`cells.py:1090-1091`). |
| Issue activation (idle-boundary auto-dispatch) | `cli._dispatch_idle_lead` (action + implicit view: it recomputes the same graph selection the dashboard shows) | `src/hermes_orchestrator/cli.py:10727-10829` | `execution_allowed` (`cli.py:10756`); `project_is_paused` (`cli.py:10768`); `unreconciled_inputs` (`cli.py:10772`); `_idle_admission_priority`/resource-freshness ceiling (`cli.py:10784`); `development_lane_saturated` (`cli.py:10805`); `scheduler.graph_snapshot`/`selected_issue_ids` (`cli.py:10812-10813`); iterates `queue.list_ranked` (`cli.py:10815`, `queue.py:742`) filtering on `issue.dependency_ready`, `linear_priority > max_priority`, `decisions.pending_for_issue`, and membership in `graph_eligible` (`cli.py:10820-10824`) before picking the first surviving candidate. |
| Issue activation (dev-seat recovery) | `cells.DevSeatRecovery._pick_issue` clause (c) (action) | `cells.py:6640-6690` | `queue.list_ranked` (`cells.py:6646`/`6671`) for candidate order, `_graph_selected_issue` (`cells.py:6675`) as the eligibility gate. |
| Packet admission | `PacketAdmission.admit` (action) | `src/hermes_orchestrator/packet_admission.py:188-330` | Cell lookup; freeze-marker check; packet/cell/session match; tier/effort match; `issue_execution_active` fail-fast read (`packet_admission.py:290`); `self._headroom()`; `SubagentPackets.reserve(..., guard=self._guard, after=self._close_window_in)`. |
| Packet admission (in-transaction guard) | `PacketAdmission._guard` (action, transactional re-proof) | `packet_admission.py:337-420` | In order: `pending_coordinator_action_in` (`packet_admission.py:391`, defined `coordinator_actions.py:315`); `issue_execution_active` re-proof; `system_winddown.execution_allowed` + `project_pauses`; `scheduler.graph_snapshot` for the packet's own node's `dispatch_eligible` (`packet_admission.py:378` docstring, call itself a few lines below). This call **replaces** the removed `_overlap_conflict` pre-transaction read — see [Retired paths](#2-legacy--retired-decision-path-status). |
| Review admission (claim) | `CodexMerger.register_wake` (action) | `src/hermes_orchestrator/codex_merger.py:3002-3095`, predicate composition documented `codex_merger.py:3055-3070` | System-hold check (`release_or_queue`'s connection-local read); `project_pauses` row check; `project_work_graph.review_readiness` (`codex_merger.py:3095`, defined `project_work_graph.py:1601`) for the wake's issue; then the exclusive delivery-claim CAS. |
| Review admission (adopt/settle-time re-proof) | `CodexMerger.admit_wake` (action) | `codex_merger.py:4030-4090` | Same `review_readiness` consultation (`codex_merger.py:4062-4067`) re-run at the settlement boundary so a regression between delivery and settlement still refuses with zero writes (feeds `merger_turns._settle_wake`'s `"admission_race"` outcome). |
| Review admission predicate | `project_work_graph.review_readiness` | `project_work_graph.py:1601-1585` (dataclass) / body `1660-1690` | `issue_execution_active` (refuses only on `ISSUE_TERMINAL`/`NODE_TERMINAL`); `build_graph` called directly, inspecting every roadmap node bound to the issue's execution node plus the issue node itself for a `parked_reason` matching `REVIEW_READINESS_BLOCKING_PREFIXES`. |
| Verification (result recording) | `Verifier.run_verified` (action) | `src/hermes_orchestrator/verifier.py:290-345` | `AUTHORIZED_GATES` exact-command match; `_refuse_narrowed_collection`; on receipt insert, `graph_lifecycle.reconcile_in` (`verifier.py` docstring `:317-323`, defined `graph_lifecycle.py:853`) in the SAME transaction, using this same `Verifier` instance's `validate_attested` as the `receipt_validator`. |
| Verification/completion (per-binding reconciliation) | `graph_lifecycle.observe_binding` (predicate, called from `reconcile_in` and `tick`) | `graph_lifecycle.py:585-680` | Reads the binding's `completion_json` policy; for `review_merged`, matches an exact `reviews` row (`review_id`, `state='merged'`, `merge_sha`, `project_key`/`issue_id`/`reviewed_sha` match); for `verification_receipt`, matches the WHOLE attested tuple (`gate_id`, `command`, `tree_hash`, `candidate_sha`, `dirty_patch_hash`, `dependency_hash`, `runner_fingerprint`, `exit_code=0`) then `receipt_validator`. |
| Completion (bounded repair sweep) | `graph_lifecycle.tick` (view-adjacent maintenance action) | `graph_lifecycle.py:961-1040+` | Watermark-driven staleness (`checked_sequence < event_watermark`) plus a durable 60s `sweep_cursor` walk; calls `reconcile_in` (`graph_lifecycle.py:853`) per stale/swept binding, which calls `observe_binding` and, on success, releases successors and appends `work_graph.reconciled`. |
| Coordinator action request | `coordinator_actions.request_coordinator_action_in` / `request_coordinator_action` / `request_merger_coordinator_action` (action) | `src/hermes_orchestrator/coordinator_actions.py:448-518` (`_in` form), `518-563`, `563-652` | `_validate` (`coordinator_actions.py:401`); `OperatorDecisions.raise_request_in` (idempotent create-or-return); on creation, `LeadTerminalWakes.commit_coordinator_action_in`; `EventStore.append` of `coordinator_action.requested`. Refusal predicates that decide WHETHER to call this at all: `actionable_builder_blocker` (`:209`), `actionable_candidate_intake_blocker` (`:230`), `actionable_merger_blocker` (`:292`), and the caller-side `pending_coordinator_action`/`pending_coordinator_action_in` (`:315`, `:351`) to avoid a duplicate request. |
| Coordinator action resolution | `DecisionInbox.resolve` (action) | `src/hermes_orchestrator/decision_inbox.py:158-230` | `OperatorDecisions.resolve` (the exact-once CAS gate; raises `DecisionRefused` on a duplicate/unknown/non-pending id); for `category == "coordinator_action"` and `requesting_role == "merger"`, journals `coordinator_action.resolved` and best-effort calls the wired `_continue_merger_event` (production: `merge_flow.merger_event_continuation` -> `MergerTurnService.recover_outstanding`) for the exact `(project_key, event_id)`. |
| Continuation admission | `intent_revision.admit_continuation` (action) | `src/hermes_orchestrator/intent_revision.py:717-800+` | `project_is_paused`; `system_winddown.system_hold`; per `kind`: `CORRECTION_READY` always delivers; `WORK_READY` compares `work_ready_revision` to the wake's stamp (CAS-supersede on mismatch); `CONTROL_READY`/`children.*` compares `result_json["intent_revision"]` to `seat_intent` (re-mint on mismatch); `ASSIGNMENT_READY` checks `lead_assignments.state == 'published'`. |
| Result/settlement | `MergerTurnService._settle_wake` (action, the single settlement entry for direct submission AND every recovery path) | `src/hermes_orchestrator/merger_turns.py:2986-3060+` | `self._pending_coordinator_action` (held with zero writes if set); live `ReviewerChannel` re-read and thread/generation match against the persisted `submitted_verdicts` row (else `stale_submission`); admission gates (remote head/base policy/intake) run only for an approval verdict, not for `corrections_required`/idle report. |
| Result/settlement (release) | `MergerTurnService.release_next_candidate` (action, wrapped by `merger_session.py:530`) | `merger_turns.py` (definition referenced `merger_session.py:427-461`) | Selects the next queued candidate for the project and re-runs `register_wake`/`admit_wake`'s own gates via the ordinary delivery path; no separate readiness rule of its own. |
| Result/settlement (restart recovery) | `MergerTurnService.recover_outstanding` (action, startup/explicit-boundary only, never a timer) | `merger_turns.py:1572-1633` | Per project: `reconcile_orphaned_submissions`; if no outstanding wake, `release_next_candidate` (never advances past a still-current candidate); else exactly one `handle_turn` (which resumes settlement only if a `submitted` verdict row already exists); finally `resume_graph_blocked_settlements` (`merger_turns.py:1634+`) for every project, to catch a `review_readiness` regression that produced the non-settling `"admission_race"` outcome. |
| View: dashboard graph panel | `dashboard_sources.py` project-graph fact (view) | `src/hermes_orchestrator/dashboard_sources.py:693-700` | `scheduler.graph_snapshot` (`dashboard_sources.py:698`) — the identical function every dispatch owner above composes, so the panel and the scheduling decision are the same durable snapshot by construction. |
| View: work context | `work_context.work_context` (view) | `src/hermes_orchestrator/work_context.py:274-330`, body `540-645` | `ready_backlog` is built from `project_driver.replenishment_targets` (`work_context.py:556-559`, defined `project_driver.py:148`, itself `_ranked_runnable` `project_driver.py:116-145`: `dependency_ready = 1`, no pending `operator_decisions`, priority ceiling, lane headroom, excludes already-leased issues) — **this never consults `scheduler.graph_snapshot`/`selected_issue_ids`.** Separately, `dispatch`/`wait_reason` DOES call `scheduler.graph_snapshot` (`work_context.py:604-606`), but only as a last-resort reason string once `ready_backlog`, `released_packets` and `pending_corrections` are ALL already empty. See Finding 2. |
| View: idle dispatch (dual-purpose) | `cli._dispatch_idle_lead` | (same as the "Issue activation (idle-boundary auto-dispatch)" row above) | Listed once; it is both a view of "what would dispatch next" and the action that dispatches it, and it DOES filter by `graph_eligible` (`cli.py:10824`). |

## 2. Legacy / retired decision-path status

Grepped across `src/` and `tests/`; verdict is "still consulted" unless the
symbol is provably dead.

| Symbol | Status | Evidence |
|---|---|---|
| `_OCCUPYING_ISSUE_RAW_STATES` | **Still consulted.** Internal to `project_work_graph.py`'s own graph-derivation bookkeeping (which raw issue states still occupy a development lane while the graph is built), not a separate decision path from the graph itself. | `project_work_graph.py:115` (definition), `:1264`, `:1304-1305`, `:1329`, `:1419`. |
| "queue rank" (`QueueService.list_ranked`) | **Partially retired.** Still used everywhere as the candidate ORDER for iteration (`cells.py:6646`/`:6671`, `scheduler.py:194`, `cli.py:10815`/`:16594`/`:17677`, `hermes_tools.py:538`, `service.py:366`). But it is explicitly **no longer an admission/eligibility authority on its own**: `scheduler.py:238-243` — "a graph FAILURE refuses automatic dispatch for this project outright -- it never falls back to queue rank" (reinforced by `tests/test_graph_dispatch_authority.py`'s docstring: "no caller ... turned a queued issue into a live lead through raw queue rank, bypassing [the graph]", and `tests/test_cli.py:12095` "atomic admission+binding path, never queue rank alone"). Every fresh-dispatch caller pairs `list_ranked`'s ordering with a hard `_graph_selected_issue`/`graph_snapshot` gate before activating. | `scheduler.py:194-243`; `tests/test_graph_dispatch_authority.py:3-8,386`; `tests/test_cli.py:12095`. |
| `dependency_ready` | **Still consulted as a live hard gate**, not retired. Hard `if not int(issue_row["dependency_ready"])` refusals in `issue_targeting.py:410` and `:605`, and in the transactional activation body `cells.py:1117`; an explicit filter in `cli._dispatch_idle_lead` (`cli.py:10822`, `"not issue.dependency_ready"`). Also still written/ordered in `queue.py:189-215`/`:296-327`/`:750`, and driven by `QueueService.mark_dependency_ready` (`queue.py:602`) called from `post_merge.py:318` on dependency release. | See citations above. |
| `overlap_risk` | **Retained but demoted to ordering only** — no boolean/gating consultation was found anywhere; every occurrence is either the stored column, an `ORDER BY ... overlap_risk ASC ...` tiebreak (`queue.py:751`, `project_driver.py:143`, `dashboard_sources.py:1437`, `cli.py:16605`), or display (`cli.py:7938/7977`, `work_context.py:500`). It no longer decides admission or eligibility by itself. | `queue.py:189-799`; `project_driver.py:143`; `dashboard_sources.py:1437`; `cli.py:7938,7977,16605`. |
| `development_lane_saturated` | **Still consulted; this IS the one canonical capacity predicate**, not replaced. Every fresh-dispatch owner shares it: `cells.py:1129` (transactional re-proof), `cells.py:2086` (coarse pre-check), `cells.py:1130`(?)/`:2118`, `issue_targeting.py:414,608`, `project_work_graph.py:1420` (the graph's own saturation gate calls the SAME function per its comment at `:1323`), `cli.py:7707,10805`. | `cells.py:594` (def), and the citations above. |

Additional retired path found while reading `PacketAdmission._guard`'s docstring
(not one of the five grepped symbols, but directly responsive to "remove
replaced decisions" in the issue title): **`packet_admission._overlap_conflict`
is fully removed.** Its only remaining traces are the explanatory comment in
`packet_admission.py:38` ("(`_overlap_conflict`, removed)") and the docstring at
`packet_admission.py:378` explaining that `scheduler.graph_snapshot`'s
`dispatch_eligible` for the packet's own node now IS the overlap rule; the sole
test reference (`tests/test_packet_admission_graph.py:125`) also calls it
"the old, now-removed `_overlap_conflict` pre-check."

`review_intake.py:82`'s `admit_wake` is a `Protocol` method stub on an
`AdmissionStore` interface `codex_merger.CodexMerger` structurally
implements — not a second, competing implementation, and not a duplicate
path. The real, actively-used class in that module is `CandidateAdmission`
(`admit` at `review_intake.py:333`), imported and used throughout
`merger_turns.py`, `reviews.py`, `merge_flow.py`, `merge.py`, `emission.py`,
`ci_window.py`, `impact_testing.py`, and `review_drift.py` — production
code gating a genuinely different admission boundary (candidate/PR/branch
identity admission) from `CodexMerger.admit_wake` (review-wake claim/
delivery admission). Both are live and neither replaces the other.

## 3. Findings (view/action and predicate disagreements)

**Finding 1 (informational, not a bug): two-tier pre-check + transactional
re-proof is consistent, not a disagreement.** `issue_targeting.py`'s own
pre-check (`:400-420`, `:595-613`) checks only `dependency_ready` and
`development_lane_saturated`; it does not call `_graph_selected_issue`. Reading
further, the actual write — `cells.activate_admitted_issue_in` /
`_activate_issue_body` (`cells.py:1012-1180`) — DOES call `_graph_selected_issue`
at commit time for a fresh (non-replay, non-harness) activation
(`cells.py:1151`). This is the same deliberate "coarse pre-check, full
transactional re-proof" pattern already used for `development_lane_saturated`
itself, so it is not a genuine view/action disagreement — recorded here only
because it was the first candidate investigated and ruled out.

**Finding 2 (genuine disagreement): `work_context`'s `ready_backlog` can list
an issue the actual dispatch action would refuse.** `work_context.work_context`
(`src/hermes_orchestrator/work_context.py:556-575`) builds its `ready_backlog`
field — the seat-facing "here is runnable work" view — entirely from
`project_driver.replenishment_targets` (`project_driver.py:148`, via
`_ranked_runnable` `project_driver.py:116-145`): `dependency_ready = 1`, no
pending `operator_decisions`, an optional priority ceiling, lane headroom, and
exclusion of already-leased issues. **It never intersects this list with
`scheduler.graph_snapshot`/`selected_issue_ids`.** The actual dispatch action
for the same seat, `cli._dispatch_idle_lead` (`cli.py:10812-10824`), computes
`graph_eligible = selected_issue_ids(graph, selection)` and explicitly skips
any ranked candidate not in `graph_eligible` (`cli.py:10824`) — i.e. an issue
parked by the graph for an unresolved roadmap prerequisite, a claim conflict,
a missing execution binding, or a cycle. `work_context.py:604-611` DOES call
`graph_snapshot` separately (`dispatch = selection.as_dict()`), but only uses
it to synthesize a `wait_reason` string, and only when `ready_backlog`,
`released_packets` and `pending_corrections` are ALL already empty
(`work_context.py:613-628`). Consequence: a seat can be shown a non-empty
`ready_backlog` containing an issue that the idle-dispatch action will
immediately skip over as graph-ineligible, with no `wait_reason` surfaced
(since `ready_backlog` is non-empty, the `wait_reason` branch is never
reached) — the view and the action disagree about whether that issue is
actually ready. This is reported as a finding per the issue's own instruction;
no `src/` file was touched to fix it (out of scope for this worktree — the
lead assigns the fix, per this task's constraints).

No other view/action pairs checked in the table above were found to disagree:
the dashboard graph panel (`dashboard_sources.py:698`), `cli._dispatch_idle_lead`
(`cli.py:10812-10813`), and every fresh-activation caller in `cells.py` all
resolve dispatch eligibility through the identical `scheduler.graph_snapshot`
call, which is a pure read over durable rows (`build_graph`'s own docstring,
`project_work_graph.py:930`), so they cannot diverge from each other by
construction.

## 4. Roadmap alignment (item 2)

Compared `docs/roadmap/agent-orchestration.work-graph.json` (25 authored
`issue_id`s as of this audit: INFRA-241, 253, 275, 280, 281, 282, 284, 288,
296, 298, 304, 308, 313, 326, 332, 333, 335, 336, 337, 338, 339, 340, 341,
342, 343) against every `INFRA-NNN` reference this repo's `src/`/`docs/`
mention (161 distinct numbers). The great majority of the numbers NOT in the
roadmap are historical implementation-comment citations for already-merged
work (e.g. INFRA-192, 201, 211, 219, 294, 330, 345, 346 — all referenced only
as "this predicate was introduced/corrected by ..." in docstrings), consistent
with the roadmap's own stated scope note (`agent-orchestration.work-graph.json:3`:
"Older ordinary delivery canaries ... remain tracked in Linear ...; their
stale planning nodes are deliberately not revived here").

Required checks:

- **INFRA-280** (work/attempt storage consolidation): present as
  `roadmap:ao-280`, `state: "planned"`, `authorized: true`
  (`agent-orchestration.work-graph.json:32-40`). Visible.
- **INFRA-298** (cleanup / unify managed artifact ownership): present as
  `roadmap:ao-298`, `state: "planned"`, `authorized: true`
  (`agent-orchestration.work-graph.json:86-94`). Visible.
- **roadmap:graph-migration-complete** (INFRA-337): present,
  `state: "planned"` (`:182-190`) — **not** marked done, as required (closing
  it needs activation evidence the lead supplies).
- **The 340 node** (`roadmap:graph-adoption-recovery`, INFRA-340 itself):
  present, `state: "planned"` (`:164-172`) — **not** marked done.

No node was missing and no edge looked obviously wrong (the DAG's
`graph-adoption-recovery -> graph-migration-complete` and
`graph-review-verification -> graph-adoption-recovery` edges correctly gate
337/340 completion on the review/verification and packet-admission work
finishing first). **No edits were made to the roadmap JSON** — item 2's own
instruction is to edit only to add a missing node or fix an obviously wrong
edge, and neither condition was found.

Caveat/observation for the lead (not an edit, since it does not concern
280/298/337/340): this worktree's own branch history already contains merged
commits for INFRA-341 (`fc677d6`), INFRA-345 (`bf11e42`) and INFRA-346
(`210cb2d`) per `git log --oneline`, yet `roadmap:browser-startup` (INFRA-341,
`agent-orchestration.work-graph.json:150-163`) is still `state: "planned"`.
INFRA-345/346 have no roadmap node at all (consistent with being small,
fully-merged corrections rather than tracked milestones). This audit did not
change INFRA-341's state — the task's edit authorization is scoped to adding
missing nodes/fixing edges, not to marking existing nodes done, which item 2
reserves for the lead.

**Live Linear / live graph comparison:** this session has no Linear API
access and was instructed not to touch the live database from this worktree.
The "current Linear, live graph and checked-in roadmap agree" comparison in
the issue's item 2 could therefore only be performed one-third of the way
(checked-in roadmap vs. repo-derivable state, above); the lead should confirm
the same 4 required facts against live Linear and the live graph directly.

## 5. Recovery proof (item 3)

Delivered as three new test modules (all under `tests/`, none touch `src/`):

- `tests/test_graph_recovery_admission.py` — admission boundary: commit
  `admit_bound_in` and `issue_targeting.compose_issue_target` (the real
  claim/lease/assignment composition), never notify any channel, reopen the
  `Database`, run the existing recovery path (`LeadIntakePoll.next_offer` /
  `.acknowledge`, which itself runs `intent_revision.admit_continuation` on
  the same connection), and assert exactly one assignment/wake reaches the
  seat with no duplicate across a second restart and recovery pass.
- `tests/test_graph_recovery_launch_result.py` — launch/result boundary:
  (i) a dispatch-receipt-before-invoke interruption (the durable
  `wake_deliveries` row moves to `'claimed'` before the external `codex
  queue` CLI runs) and restart proving one delivery, using the same idiom as
  `tests/test_codex_queue.py::test_crash_after_cli_success_leaves_a_recoverable_wake`;
  (ii) a verdict settlement (`ReviewService.complete_review`) committed with
  its `review.settled` receipt lost, restarted, and completed exactly once
  via `ReviewService.reconcile_missing_outcomes` (the actual missing-outcome
  recovery function; `reconcile_post_merge_projections` named in the issue
  text does not exist in this codebase).
- `tests/test_graph_recovery_completion.py` — completion boundary: a
  verification receipt recorded with the graph tick interrupted before the
  successor signal, restarted, and proven to complete/wake exactly once via
  `graph_lifecycle.tick`; and a `review_merged` completion policy proven
  merged with the binding tick lost, restarted, and completed once.

Each module reopens the `Database` between phases and asserts row/event
counts before and after, per the issue's instruction. Any defect these tests
proved (rather than merely exercised) is filed as `xfail(strict=True, ...)`
with the defect stated in the test's own docstring/reason string, and is
summarized in this worktree's final report to the lead — see the top-level
task return, not this document, for the exact xfail list and command output
(this document is the audit artifact; the pytest/ruff evidence lives in the
task's own return message so it stays next to the exact commands run).

## 6. Caveats

- This audit's coverage of "every" entry point is bounded by the issue's own
  enumeration (item 1's parenthetical list); it does not claim to have found
  every admission/continuation/result path in a ~150-module codebase, only to
  have cited the exact predicate for each of the named ones plus the two
  additional views/dual-purpose entries the issue names (`work-context`,
  `cli._dispatch_idle_lead`).
- No live Linear or live-graph query was performed (worktree constraint); the
  roadmap-alignment section above is checked-in-roadmap-vs-repo only.

## Live observation on the activated revisions (2026-09-15, lead session 9d5b58de)

Observed through durable state only (control operations, wakes, graph
nodes, review rows), never through pane text or Helper relays.

- **Dependency release → execution.** INFRA-340 was admitted behind
  `roadmap:graph-review-verification` (INFRA-339). While parked, the
  `HERMES_WORK_READY` wake for INFRA-340 re-emitted roughly every
  10–20 minutes with reason "1 admitted issue(s) runnable now" (the
  generation-58 mismatch this issue names; fixed above by sharing graph
  eligibility and fingerprint suppression with the wake producer). The
  INFRA-339 node carried a `manual` completion policy, so the merge and
  activation of 7506320 (generation 67) did not release it; the
  coordinator completed the node and the next wake produced assignment
  1449d446, which activated on channel ACK. Finding: a node bound with
  `{"kind":"manual"}` for an issue that ships through review never
  releases its successors on merge; such bindings should use
  `review_merged` unless a human sign-off is genuinely required.
- **Builder → candidate → Merger → correction → Builder continuation.**
  Observed without manual relays on INFRA-339 (three correction rounds),
  INFRA-341, INFRA-345, INFRA-346, INFRA-347 and INFRA-348: each
  `candidate submit` produced a wake, Sol's verdicts arrived as durable
  `lead_corrections` or `review.settled`/`merge.activated` control
  operations, and each rework was resubmitted on the same lease.
- **Coordinator request route (INFRA-339 lifecycle) in production.**
  On the INFRA-345 same-scope resubmission (37a2e0a) review admission was
  refused `graph_blocked` ("scope changed; explicit binding renewal
  required") because the same-scope return unlinked the node from the
  stored binding. The activated Merger hook filed operator decision
  9983149d (category `coordinator_action`, role merger, work_ref = the
  exact wake event) and the Builder received the `coordinator_action`
  wake 794a7c9f. Resolution (binding renewal + decision resolve) is the
  coordinator's; not yet observed at the time of writing.
- **Unavailable observations.** A merger-side actionable intake failure
  other than `graph_blocked`, and a verification-receipt completion on the
  activated revision, did not occur during the window; both are covered
  by disposable proofs in this candidate.
- **Regression still open at activation (INFRA-345).** Generated child
  notifications kept minting `lead_input.received` after generation 66/67
  because the runtime's transcript row is not readable when the
  UserPromptSubmit hook runs; the same-scope candidate 37a2e0a adds
  eventual reconciliation at the next hook boundary. Until it activates,
  each such hold is reconciled by the lead with `no_change` after
  verifying the digest against the transcript.

## Sol correction e64b01cc (2026-09-15): completed-administrative-review
recovery at the CodexMerger owner/review boundary

Live INFRA-347 evidence: wake `fable_ready-infra-347-42722c586891-20260915T104524`
for candidate `42722c58…` sat in `wake_deliveries.state = 'completed'` with its
`reviews` row in `corrections_required`, over an administrative
missing-pull-request condition (the reviewed candidate had no discovered pull
request yet). `CodexMerger.register_wake`'s owner-conflict branch
(`codex_merger.py`, the `except sqlite3.IntegrityError` handler keyed on
`(project_key, status, candidate_sha)`) only ever adopted a fresh same-sha
event onto a `deferred` owner row; a `completed` owner fell straight through
to `outcome(state)` — terminal, no matter WHY it completed. A diagnostic
registering a distinct fresh event for the same candidate identity confirmed
`register_wake` returned `completed` rather than a pending claim, and
`tests/test_same_sha_retry.py` (INFRA-340's own regression module) stopped at
`CandidateEmitter`/`FakeDeliverer`, so it never exercised
`CodexMerger`/`register_wake`/review settlement at all — the same gap this
correction closes.

Fix, scoped to the files this correction owns (`codex_merger.py`,
`verdicts.py`, and the `corrections_required` recording only in
`reviews.py`; `merge.py` read-only for `GitHubIntakeGate` reuse):

- `verdicts.ReviewVerdict` gained an optional typed
  `administrative_condition: Literal["missing_pull_request"] | None` field.
  `parse_verdict` accepts it as the ONE optional envelope key (`_ENVELOPE_KEYS`
  plus `_OPTIONAL_ENVELOPE_KEYS`), only on a `corrections_required` verdict,
  only from the closed `ADMINISTRATIVE_CONDITIONS` vocabulary — never inferred
  from free text. `administrative_condition_reason`/
  `parse_administrative_condition_reason` are the one pair of functions that
  ever encode/decode it as a `reviews.reason` value
  (`administrative_condition:missing_pull_request`), by exact match only.
- `reviews.ReviewService.record_verdict_in`'s fresh-insert branch records that
  reason on the `corrections_required` row when the verdict carries the typed
  field; absent (every substantive correction, and every existing caller)
  leaves `reason` `NULL`, byte-for-byte as before.
- `codex_merger.CodexMerger.register_wake`'s `completed`-owner branch now
  reads the issue's newest review for the candidate
  (`_completed_administrative_review`); when it is `corrections_required` with
  a decoded administrative condition, an injected `administrative_reproof`
  port (constructor parameter, default `None` — every existing caller/test is
  byte-compatible) re-proves the repaired condition live. The one production
  shape wired so far is `github_administrative_reproof` (also in
  `codex_merger.py`), which reuses `merge.GitHubIntakeGate.validate` — the
  SAME read-only proof the ordinary intake boundary trusts — plus an explicit
  "exactly one open pull request" check first, since `GitHubIntakeGate.validate`
  alone succeeds vacuously on zero pulls (the ordinary intake shape), which is
  exactly what this repair must NOT accept. On success the fresh event is
  adopted onto the owner row exactly like the existing `deferred` branch
  (pending, new event id, thread/generation cleared) and a typed
  `wake.fresh_attempt_adopted` event is journaled with the prior review id and
  condition; on failure, an unwired port, an unknown condition, or any
  exception the port raises, the row stays exactly as `outcome("completed")` —
  terminal, zero writes. A substantive `corrections_required` review (no
  administrative marker) never reaches the reproof port at all.
- Migration `0107_candidate_provenance_attempts.sql` gained an
  `INSERT OR IGNORE ... SELECT ... FROM candidate_provenance` backfill so an
  upgraded (not freshly bootstrapped) database recovers each existing
  canonical row as `candidate_provenance_attempts`' attempt one, with its
  original `captured_at` as `recorded_at` — `RolePackageStore.attempts`'
  `ORDER BY recorded_at ASC, rowid ASC` then keeps that backfilled row first
  even when a later attempt's `recorded_at` ties it exactly.

Tests: `tests/test_same_sha_retry.py` gained three end-to-end cases composing
the real `CodexMerger` + `ReviewService` (via
`tests.integration.test_codex_merge_acceptance.Acceptance`, the same full
local merge-flow harness `tests/test_reviews.py` already reuses) —
reproducing the live INFRA-347 shape through claim/deliver/approve/settle
with the original review/correction history intact, proving a substantive
completed review never reopens, and proving the fresh-attempt transition
survives interrupt-and-replay before and after delivery/submission with
exactly one adoption/merge effect. `tests/test_codex_merger.py` gained
focused `register_wake`/`github_administrative_reproof` unit coverage
(unwired port, failed reproof, raising port, substantive review, exact/
mismatched/absent pull requests). `tests/test_verdicts.py` covers the typed
field's parsing/round-trip and the free-text-never-inferred guarantee.
`tests/test_db.py` and `tests/test_role_packages.py` cover the migration
0107 backfill and the `attempts()` ordering invariant under a
`recorded_at` tie.

## Sol correction 84e37f30 (packet 1): production wiring + the
## administrative attestation transition

The port above (`github_administrative_reproof`) existed only as a
composition seam — `codex_merger.CodexMerger.__init__` accepted it, but
the ONE production caller, `merge_flow.build_merge_flow`, never passed
it, so the live daemon's `CodexMerger` was always built with
`administrative_reproof=None` and could never adopt a fresh attempt no
matter how the repaired condition was proven. And there was no
supported route to set the typed `reviews.reason` marker on a review
recorded BEFORE the typed field existed at all — the exact shape of the
live production row `review:agent-orchestration:fable_ready-infra-347-
42722c586891-20260915T104524` (`corrections_required`, `reason` legacy
`NULL`).

Fix:

- `merge_flow.build_merge_flow` now imports `github_administrative_reproof`
  from `codex_merger` and passes
  `administrative_reproof=github_administrative_reproof(projects=settings.projects, github=github)`
  into the SAME `CodexMerger` constructor call it already builds the
  production merger with — `github` is the existing deferred, credential-
  at-first-use `DeferredCollaborator` this function already composes for
  GitHub, so wiring the port costs no new credential read and no new
  collaborator.
- `reviews.ReviewService.attest_administrative_condition(*, project_key,
  issue_id, review_id, reviewed_sha, condition, reason)` is the one narrow,
  explicit, operator-authorized bootstrap/attestation transition for an
  EXISTING `corrections_required` review whose `reason` predates the typed
  encoding. One transaction: the review row must exist with exactly that
  project/issue/review_id/reviewed_sha, state `corrections_required`, and
  `reason` `NULL` or already the identical typed marker (idempotent
  replay); on success it sets ONLY `reviews.reason` to
  `administrative_condition:<condition>` (via the same
  `verdicts.administrative_condition_reason` encoder the ordinary verdict
  path uses) and appends `review.administrative_attested` (review_id,
  issue_id, reviewed_sha, condition, the operator's own `reason` text,
  actor `"operator"`), with a deterministic `event_id` keyed on
  `review_id` so a replay journals nothing twice. It refuses — zero
  writes — for any identity mismatch, any other state, a `reason` that is
  already a genuine substantive correction, or an unknown `condition`;
  it never infers the condition from correction prose and never
  blanket-classifies every legacy `NULL` reason. This method alone never
  adopts a fresh attempt — the live re-proof still happens only later,
  at the next fresh-event `register_wake`, through the port wired above.
- CLI: `review-attest-administrative --project --issue --review-id
  --candidate --condition missing_pull_request --reason TEXT [--json]`
  (`--candidate` is the review's exact `reviewed_sha`; `--condition` is
  restricted to the closed `verdicts.ADMINISTRATIVE_CONDITIONS`
  vocabulary by the parser itself). Dispatches to
  `flow.reviews.attest_administrative_condition` through the same
  `_open_merge_flow` composition every other review-repair subcommand
  (`verdict-skew-recover`, `rework-lease-reconcile`) already uses; a
  `ValueError` refusal prints `review-attest-administrative refused:
  <reason>` to stderr and exits 1 with zero writes.

The exact PR2/INFRA-347 recovery sequence this correction was written
for:

1. Sol opens the exact-head pull request for INFRA-347 (the
   administrative condition — "no pull request existed yet" — is now
   repaired live).
2. The operator runs:

   ```
   review-attest-administrative --project agent-orchestration \
     --issue INFRA-347 \
     --review-id review:agent-orchestration:fable_ready-infra-347-42722c586891-20260915T104524 \
     --candidate 42722c586891c20f7f0ff7b192f2eedd63247a83 \
     --condition missing_pull_request \
     --reason "PR2 recovery: exact PR now proven live"
   ```

   This sets the typed `administrative_condition:missing_pull_request`
   marker on the existing review row — nothing else about it changes,
   and no fresh attempt is adopted yet.
3. `candidate submit INFRA-347` emits a fresh same-SHA event. The next
   `register_wake` for that event finds the completed owner row, decodes
   the now-typed condition, re-proves it live through the injected
   `github_administrative_reproof` port (an exact open pull request at
   the candidate head, base the integration branch, cleanly mergeable),
   and — only on that live proof — adopts the fresh event: normal
   claim/delivery/review/settlement, exactly once, with the original
   review's prior history preserved (only superseded, never rewritten).

Tests: `tests/test_merge_flow.py` gained
`test_build_merge_flow_wires_administrative_reproof_into_the_merger`,
which spies on `CodexMerger.__init__` to prove the exact constructor
call `build_merge_flow` makes carries the `administrative_reproof`
kwarg (failing if that kwarg is ever dropped from the call site, not
merely re-checking the resulting attribute), then drives the SAME
composed `flow.merger` through a seeded completed typed administrative
owner and a fresh same-sha event — over a fake GitHub returning the
exact open pull request — to `pending` (with a claim token) and then
`delivered`. `tests/test_same_sha_retry.py` gained
`test_attested_administrative_condition_recovers_the_exact_legacy_shape`,
composing the real `Acceptance` harness (`CodexMerger` + `ReviewService`)
starting from the exact legacy shape (`corrections_required`, `reason`
`NULL`): a fresh same-sha event stays terminal with zero writes and the
reproof port never consulted; the review is attested; a second fresh
`CodexMerger` (a simulated restart) composed with
`github_administrative_reproof` over the harness's own `FakeGitHub`
re-proves the exact PR and reaches normal claim → delivery → approval →
settlement exactly once, with the original review's state/reason
(superseded, marker preserved) and delivered-correction count both
unchanged, and a replay of the same fresh event afterward staying
idempotent. `tests/test_reviews.py` gained direct
`ReviewService.attest_administrative_condition` coverage: the happy
path off the real `submit(..., defect=True)` legacy shape, idempotent
replay (the first call's operator reason wins), and refusals for a
mismatched identity, a non-`corrections_required` state, a substantive
reason already present, and an unknown condition — each proving zero
writes and no duplicate/incorrect event. `tests/test_cli.py` gained
`review-attest-administrative` coverage mirroring the existing
`verdict-skew-recover` seeding style: success, idempotent replay,
refused identity/state/substantive-reason mismatches (each with an
unchanged row and stderr's `review-attest-administrative refused:`
prefix), and an unknown `--condition` refused by the parser itself
(exit 2) before the command ever dispatches.
