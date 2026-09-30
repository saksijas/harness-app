# INFRA-280 — Duplicated-fact inventory

Scope: `admitted_issues`, `work_nodes`/`work_node_bindings`, `subagent_packets`,
`claims`/`bindings` (`work_claims`, `worker_bindings`, `worktree_leases`), and
review/delivery records (`reviews`, `submitted_verdicts`,
`verification_receipts`, `candidate_provenance(+attempts)`, `wake_deliveries`,
`lead_assignments`, `lead_terminal_wakes`, `operator_decisions`).

Method: schema facts are read from `src/hermes_orchestrator/migrations/*.sql`
("current shape = latest migration wins" — no table below has a later ALTER
than the migration cited). Writers/readers are found with
`grep -rn "UPDATE <table>\|INSERT INTO <table>"` / `grep -rn "FROM <table>"`
over `src/hermes_orchestrator` (`*.py`, excluding `migrations/`), then the
enclosing `def`/`class` is resolved for each hit. Every citation below is a
real `grep` hit — none are inferred. Reader lists are deduplicated to one
citation per enclosing function (a function that touches a column on several
lines is cited once, at its first hit); writer lists are exhaustive at the
statement level. `tests/` is not cited as a reader/writer — only `src/` is in
scope for this inventory, per instruction.

Work kind legend: **impl** = implementation (dev cell / subagent packet
work), **review** = Sol/QA review judgment, **verify** = verification
receipts / gates, **deliver** = external delivery (GitHub/CI/Linear
transport), **artifact** = durable graph/roadmap node, **transport** =
internal wake/assignment/channel delivery (not external).

---

## 1. Issue state / readiness

| table.column | schema (file:line) | owning field (proposed) | Work kind |
|---|---|---|---|
| `admitted_issues.state` | `migrations/0001_initial.sql:27` | `admitted_issues.state` (issue-level; unchanged) | impl |
| `work_nodes.state` | `migrations/0070_project_work_graph.sql:39-41` | derived, roadmap-only (unchanged — see §"Keep distinct") | artifact |
| `subagent_packets.state` | `migrations/0045_subagent_packets.sql:32-37` | derived, packet-only (unchanged — see §"Keep distinct") | impl |

`admitted_issues.state` is the only "issue is admitted/queued/in_development/
review/done" fact; `work_nodes.state` and `subagent_packets.state` are
lifecycle states of *different* Work objects (a roadmap node, a delegation
packet) that the graph builder folds into one derived node state — they are
not literal duplicates of `admitted_issues.state`, so this family is really
"one state column per Work kind, unified only at read time by
`project_work_graph.build_graph`" (`src/hermes_orchestrator/project_work_graph.py:975-1130`,
mapping via `_ISSUE_STATE_MAP` / `_PACKET_STATE_MAP`). Treat as **keep
distinct** (see below); listed here because the acceptance item names it
explicitly.

**Writers — `admitted_issues.state`:**
- `queue.admit_in` — INSERT, `src/hermes_orchestrator/queue.py:187`
- `queue.reactivate` — UPDATE, `src/hermes_orchestrator/queue.py:295`
- `queue.complete` — UPDATE, `src/hermes_orchestrator/queue.py:401`
- `queue._apply_transition` — UPDATE, `src/hermes_orchestrator/queue.py:571`
- `followup_unwind.unwind_harness_followup` — UPDATE, `src/hermes_orchestrator/followup_unwind.py:230`
- `issue_targeting.target_harness_followup` — UPDATE, `src/hermes_orchestrator/issue_targeting.py:707`
- `cells._activate_issue_body` — UPDATE, `src/hermes_orchestrator/cells.py:1347`

**Readers — `admitted_issues.state`** (50+ call sites; representative,
deduplicated by function): `queue.get/list_ranked` (`queue.py:735,748`),
`linear_reconcile._candidates/_reverse_candidates` (`linear_reconcile.py:321,560`),
`lead_rotation._issue_state_by_id/_inflight_issue` (`lead_rotation.py:1501,1512`),
`service._worker_states` (`service.py:476`), `reviews.reconcile_external_integration`
(`reviews.py:5445`), `residual_dispositions._apply_same_scope` (`residual_dispositions.py:519`),
`intent_revision.issue_intent` (`intent_revision.py:483`), `lane_intent._runnable_issue`
(`lane_intent.py:513`), `followup_unwind.unwind_harness_followup` (`followup_unwind.py:169`),
`terminal_ownership.projection_drift_issues/terminal_residue_issues`
(`terminal_ownership.py:739,831`), `project_driver._occupying_count/_ranked_runnable/batch_status`
(`project_driver.py:105,133,206`), `issue_targeting._prove_development_target/
target_harness_followup/acknowledge_target_in/compose_issue_target`
(`issue_targeting.py:383,595,853,1362`), `cli.exact_target/_active_cell_for_issue/
_issue_lane_for_decision/request_cleanup/_newer_human_input/continue_work/
_still_eligible/_submit_handoff/_headroom` (`cli.py:6511,6598,6691,7034,7501,7695,10966,13983,16748`),
`project_work_graph.issue_execution_active/build_graph` (`project_work_graph.py:194,942`),
`graph_lifecycle.bind_node_in/current_issue_binding_in` (`graph_lifecycle.py:481,740`),
`dashboard_sources.tasks/observed_at/lane_cells/idle_notes/_objective`
(`dashboard_sources.py:1037,1101,1286,1409,1995`), `cells.development_lane_saturated/
bind_admitted_issue_worktree/_activate_issue_body/_create_cell/guard/_resolve_owned_issue`
(`cells.py:629,734,1085,4981,5439,6164`), `reconcile._stage_linear/_project_pending_linear_effect`
(`reconcile.py:1234,1281`), `remote/photon_status._admitted_issue_rows/_blocked_issue_rows`
(`remote/photon_status.py:285,365`), `remote/serve.request_cleanup/exists`
(`remote/serve.py:264,296`), `work_context.work_context` (`work_context.py:525,636`).

**Writers/readers — `admitted_issues.priority`:**
- Writers: `queue.admit_in` (`queue.py:187`), `queue.reactivate` (`queue.py:295`), `queue.reprioritize` (`queue.py:343`)
- Readers (representative): `service._worker_states` (`service.py:476`), `cli._still_eligible/_newer_human_input` (`cli.py:10966,7695`), `project_work_graph.build_graph` (`project_work_graph.py:942`), `dashboard_sources.tasks` (`dashboard_sources.py:1037`), `cells.guard` (`cells.py:5439`), `work_context.work_context` (`work_context.py:636`), ranking clauses in `queue.list_ranked` (`queue.py:751`) and `project_driver._ranked_runnable` (`project_driver.py:143`).

**Writers/readers — `admitted_issues.instruction_id`:**
- Writers: `queue.admit_in` (`queue.py:187`), `queue.reactivate` (`queue.py:295`)
- Readers: `queue.admit_in`/dedup check (`queue.py:167,251`), `intent_revision.issue_intent` (`intent_revision.py:483`), `cells._activate_issue_body` (`cells.py:1085`), `dashboard_sources._objective` (`dashboard_sources.py:1995,2002`)

**Writers/readers — `admitted_issues.dependency_ready`:**
- Writers: `queue.admit_in` (`queue.py:187`), `queue.reactivate` (`queue.py:295`), `queue.mark_dependency_ready` (`queue.py:629`), `queue.restore_readiness_after_requeue` (`queue.py:691`)
- Readers: `issue_targeting._prove_development_target/target_harness_followup` (`issue_targeting.py:383,595`), `cells._activate_issue_body` (`cells.py:1085`), `work_context.work_context` (`work_context.py:463`), `dashboard_sources` ranking (`dashboard_sources.py:1437`)

**Writers/readers — `admitted_issues.overlap_risk`:**
- Writers: `queue.admit_in` (`queue.py:187`), `queue.reactivate` (`queue.py:295`) — no dedicated setter exists
- Readers: tie-break ordering only — `queue.list_ranked` (`queue.py:751`), `project_driver._ranked_runnable` (`project_driver.py:143`), `cli._headroom` (`cli.py:16750`), `dashboard_sources` ranking (`dashboard_sources.py:1437`), `work_context.work_context` (`work_context.py:463`)

---

## 2. Priority / rank

Covered above under `admitted_issues.priority` (§1) — `priority` is the only
durable rank column; `overlap_risk` and `admitted_at` are read-only
tie-breakers layered on top by every ranking query (`queue.list_ranked`
`queue.py:747-751`; `project_driver._ranked_runnable`
`project_driver.py:125-143`; `cli._headroom` `cli.py:16747-16750`;
`dashboard_sources` `dashboard_sources.py:1433-1437`) — four independent
`ORDER BY priority ASC, ... , overlap_risk ASC, issue_id ASC` copies of the
same ranking rule.

---

## 3. Dependency / prerequisite

| table.column | schema (file:line) | Work kind |
|---|---|---|
| `admitted_issues.dependency_ready` | `migrations/0001_initial.sql:29` | impl |
| `subagent_packets.depends_on_json` | `migrations/0045_subagent_packets.sql:27` | impl |
| `work_edges` (`from_node`,`to_node`,`kind`) | `migrations/0070_project_work_graph.sql:51-58` | artifact |

Three independent representations of "X cannot run until Y is done":
- `admitted_issues.dependency_ready` is a boolean flag on the issue,
  flipped externally (writers below never compute it from any stored graph —
  they are told the answer).
- `subagent_packets.depends_on_json` is a packet's own prerequisite packet
  ids, resolved by application code at admission/release time.
- `work_edges` is the durable graph-level prerequisite table introduced by
  migration 0070 explicitly to hold "prerequisite edges between any two
  node identities... since issue-level prerequisites do not exist anywhere
  else in the schema" (`migrations/0070_project_work_graph.sql:9-11`).

`project_work_graph.build_graph` already merges the second and third into one
edge set at read time: `packet_prereq_edges` (derived from `depends_on_json`,
`project_work_graph.py:1008,1026`) is unioned with rows read from
`work_edges` (`project_work_graph.py:1128-1132`) — see the comment at
`project_work_graph.py:1123` ("edges: packet depends_on plus durable
work_edges"). This is the exact duplication INFRA-280's first vertical
(packet `depends_on_json` → `work_edges`) removes; a sibling agent is
migrating this in this same worktree concurrently — see §Consolidation
order.

**Writers/readers — `subagent_packets.depends_on_json`:**
- Writers: `subagent_packets.create` — INSERT, `src/hermes_orchestrator/subagent_packets.py:273` (column set at `subagent_packets.py:276`)
- Readers: `subagent_packets.reserve` (`subagent_packets.py:402,429`), `subagent_packets._released_in_cell` (`subagent_packets.py:785`), `subagent_packets._record` (`subagent_packets.py:936`), `work_context._planned_packets/_released_packets` (`work_context.py:228,247`), `project_work_graph.build_graph` (`project_work_graph.py:1008,1026`)

**Writers/readers — `work_edges`:**
- Writers: `project_work_graph.upsert_edge_in` — INSERT, `src/hermes_orchestrator/project_work_graph.py:604`; `project_work_graph.remove_edge` — DELETE, `src/hermes_orchestrator/project_work_graph.py:685`
- Readers: `work_graph_cli.import_roadmap` (`work_graph_cli.py:309`), `project_work_graph.upsert_edge_in/remove_edge` (self-read for CAS, `project_work_graph.py:591,685`), `project_work_graph.build_graph` (`project_work_graph.py:1130`)

**Writers/readers — `admitted_issues.dependency_ready`:** see §1 (same
column, cited once).

---

## 4. Resource claims

| table.column | schema (file:line) | Work kind |
|---|---|---|
| `work_nodes.claims_json` | `migrations/0070_project_work_graph.sql:43` | artifact (roadmap only) |
| `work_node_bindings.claims_json` | `migrations/0104_graph_repair_watermark.sql:18` | artifact (execution snapshot) |
| `subagent_packets.allowed_files_json` | `migrations/0045_subagent_packets.sql:25` | impl |
| `subagent_packets.worktree` | `migrations/0045_subagent_packets.sql:26` | impl |
| `work_edges`/graph-level `claims` (derived, not stored) | `project_work_graph.py:1000,1057-1059` | artifact (derived only) |

`project_work_graph.build_graph` normalizes all of these into one claim
vocabulary (`file:`/`worktree:` strings) at read time — see the Sol
correction comment at `project_work_graph.py:1046-1054`: "a packet's PUBLIC
claims use the SAME `file:`/`worktree:` vocabulary a roadmap or issue node's
claims already use... `allowed_files` is retained separately for
packet-boundary measurement." So there are, today, three *independent*
durable claim stores (`work_nodes.claims_json` for roadmap nodes,
`subagent_packets.allowed_files_json`+`worktree` for packets, and
`work_node_bindings.claims_json` — the bind-time snapshot union, per the
Sol correction at `migrations/0104_graph_repair_watermark.sql:12-17`, that
must never be recomputed from the live node once a binding exists) plus a
fourth *synthetic* claim (`worktree:{issue_id}` for an issue node,
constructed on every read from `worktree_leases`, `project_work_graph.py:983`
— issue nodes have no durable claims column of their own).

**Writers/readers — `work_nodes.claims_json`:**
- Writers: `project_work_graph.upsert_node_in` — INSERT, `src/hermes_orchestrator/project_work_graph.py:452`; `project_work_graph.set_state` does NOT touch claims (only `state`/`parked_reason`, `project_work_graph.py:532`) — claims are set only at node creation
- Readers: `project_work_graph.upsert_node_in` (self-read, `project_work_graph.py:439`), `project_work_graph.build_graph` (`project_work_graph.py:1096`), `graph_lifecycle.bind_node_in` (`graph_lifecycle.py:472,524`, unions with binding claims — see below)

**Writers/readers — `work_node_bindings.claims_json`:**
- Writers: `graph_lifecycle.bind_node_in` — INSERT (upsert), `src/hermes_orchestrator/graph_lifecycle.py:533` (union logic at `graph_lifecycle.py:524-530`: `current_claims = set(json.loads(node["claims_json"]))`, then unioned with the *existing* binding's claims so a renewal never drops a resource the running execution still holds)
- Readers: `project_work_graph.issue_execution_active/build_graph` (`project_work_graph.py:206,1217`), `graph_lifecycle.bind_node_in` (self-read, `graph_lifecycle.py:504,567`), `graph_lifecycle.drift_report` (`graph_lifecycle.py:953`)

**Writers/readers — `subagent_packets.allowed_files_json`/`worktree`:**
- Writers: `subagent_packets.create` (`subagent_packets.py:273`, sets `allowed_files_json`+`worktree`), `subagent_packets.reserve` (`subagent_packets.py:451`), `subagent_packets.settle` (`subagent_packets.py:575`), `subagent_packets.accept` (`subagent_packets.py:705`)
- Readers: `residual_completion._observe_packets` (`residual_completion.py:394,416`), `subagent_packets.reserve/settle/accept/_record` (`subagent_packets.py:403,438,522,529,650,656,934`), `project_work_graph.build_graph` (`project_work_graph.py:1008,1025`)

**Synthetic issue-node claim (`worktree:{issue_id}`):** produced only in
`project_work_graph.build_graph`, `project_work_graph.py:920-983`, from
`worktree_leases` (`project_work_graph.py:951-953`, `SELECT DISTINCT
issue_id FROM worktree_leases WHERE ... state != 'reclaimed'`) — never
stored.

---

## 5. Execution binding

| table.column | schema (file:line) | Work kind |
|---|---|---|
| `work_node_bindings.execution_node` | `migrations/0103_graph_lifecycle.sql:4` | artifact |
| `work_node_bindings.revision` | `migrations/0103_graph_lifecycle.sql:6` | artifact |
| `work_node_bindings.scope_hash` | `migrations/0103_graph_lifecycle.sql:8` | artifact |
| `work_claims` (`cell_id`,`role`,`child_lane`,`state`) | `migrations/0062_work_claims_worker_bindings.sql:29-41` | impl |
| `worker_bindings` (`cell_id`,`generation`,`session_id`,`profile_alias`) | `migrations/0062_work_claims_worker_bindings.sql:50-62` | impl |

`work_node_bindings` binds a graph node (issue/packet/roadmap) to an
"executor" identity string (`execution_node`, e.g. `issue:INFRA-280`) with a
monotonic `revision` and a `scope_hash` fencing token
(`graph_lifecycle.py:625-643`, `scope_hash()`). `work_claims` +
`worker_bindings` bind a *cell* to an issue/role and a *worker* (session,
profile, cmux surface) to a cell, independently, per migration 0062's own
stated purpose: "work_claims is cell OWNERSHIP... worker_bindings is CELL
IDENTITY" (`migrations/0062_work_claims_worker_bindings.sql:12-27`). These
are two different execution-binding layers (graph-node-to-executor vs.
cell-to-worker) that were *already* separated deliberately in 0062 and
should stay that way (see §Keep distinct) — they are listed together here
only because both answer "who/what is currently executing this work."

**Writers/readers — `work_node_bindings.execution_node/revision/scope_hash`:**
- Writers: `graph_lifecycle.bind_node_in` — INSERT/UPSERT, `src/hermes_orchestrator/graph_lifecycle.py:533`
- Readers: `graph_lifecycle.bind_node_in` (self-read, CAS guard, `graph_lifecycle.py:504-510`), `graph_lifecycle.current_issue_binding_in` (`graph_lifecycle.py:710`, ambiguity/staleness proof at `graph_lifecycle.py:680-736`), `graph_lifecycle.drift_report` (`graph_lifecycle.py:953`), `graph_lifecycle.tick` (`graph_lifecycle.py:1214,1222,1238`), `project_work_graph.issue_execution_active/build_graph` (`project_work_graph.py:206,1217`)

**Writers/readers — `work_claims`:**
- Writers: `work_claims.open_in` — INSERT, `src/hermes_orchestrator/work_claims.py:158`; `work_claims.close_in` — UPDATE, `src/hermes_orchestrator/work_claims.py:235`
- Readers: 30+ call sites; representative: `work_claims.active_for_cell/current_for_cell/active_for_issue/get/close_for_issue_in` (`work_claims.py:282,290,305,319,326,335,344`), `terminal_ownership._active_claim/settle_issue_ownership_in` (`terminal_ownership.py:529,610`), `cells._activate_issue_body/_pick_issue/_is_failed_launch_blocked` (`cells.py:1248,6594,6699`), `issue_targeting._same_scope_return_needs_repair/acknowledge_target_in/compose_issue_target` (`issue_targeting.py:327,932,1439`), `handoff_permits._current_bindings/_prove_assignment/issue` (`handoff_permits.py:301,324,366,1187`), `dashboard_sources._issue_leads_from_claims/lane_cells` (`dashboard_sources.py:1193,1253`), `assignment_supersede.supersede_with_corrected_instruction` (`assignment_supersede.py:837`), `builder_seats.count` (`builder_seats.py:515,528`)

---

## 6. Attempt identity

| table.column | schema (file:line) | Work kind |
|---|---|---|
| `subagent_packets.tool_use_id` | `migrations/0045_subagent_packets.sql:39` | impl |
| `lead_child_invocations` (`child_id`,`tool_use_id`,`source`) | `migrations/0097_lead_child_invocations.sql:27-34` | impl |
| `candidate_provenance` (PK `project_key,issue_id,candidate_sha`) | `migrations/0068_candidate_provenance.sql:50-68` | impl (candidate emission) |
| `candidate_provenance_attempts` (PK `...,event_id`) | `migrations/0107_candidate_provenance_attempts.sql:26-42` | impl (candidate emission) |

Three independent "which concrete attempt was this" identities: the
PreToolUse invocation (`subagent_packets.tool_use_id`), the SubagentStart/
Stop lifecycle agent id (`lead_child_invocations.child_id`, explicitly *not*
the same namespace as `tool_use_id` — see the migration's own correction,
`migrations/0097_lead_child_invocations.sql:1-9`), and the candidate-emission
attempt (`candidate_provenance_attempts.event_id`, one row per retry of the
same `candidate_sha`, per `migrations/0107_candidate_provenance_attempts.sql:3-16`).
These name three different Work kinds' attempts (packet reservation, child
process lifecycle, candidate delivery) and should stay distinct — see
§Keep distinct.

**Writers/readers — `subagent_packets.tool_use_id`:**
- Writers: `subagent_packets.create` (`subagent_packets.py:273`), `subagent_packets.reserve` (`subagent_packets.py:451`), `subagent_packets.settle` (`subagent_packets.py:575`), `subagent_packets.expire_orphans` (`subagent_packets.py:845`)
- Readers: `subagent_packets.reserve/settle/expire_orphans` (self, `subagent_packets.py:350,452,455,471,481,484,524,525,826,828,829,836,840,841`)

**Writers/readers — `lead_child_invocations`:**
- Writers: `lead_children.bind_invocations` — INSERT, `src/hermes_orchestrator/lead_children.py:876`
- Readers: `lead_children._ambiguous_children/invocation_binding` (`lead_children.py:910,919,930,951,960`), `residual_completion._child_invocation_binding` (`residual_completion.py:488,499`), `terminal_ownership._child_invocation_binding` (`terminal_ownership.py:420,431`), `baseline_scorecard._child_tool_use_ids/_child_is_bound/attributed_descendants` (`baseline_scorecard.py:1178,1196,1230`)

**Writers/readers — `candidate_provenance`:**
- Writers: `merger_turns._append_successor_provenance_in` — UPDATE-adjacent (records a fresh capture path), `src/hermes_orchestrator/merger_turns.py:610`; `role_packages.record_provenance_in` — INSERT, `src/hermes_orchestrator/role_packages.py:1006`
- Readers: `duo_check._candidate_checks` (`duo_check.py:263`), `failed_launch_reseat._prove_authorized` (`failed_launch_reseat.py:747`), `failed_launch_residue._custody_reason` (`failed_launch_residue.py:326`), `merger_turns._append_successor_provenance_in` (`merger_turns.py:586,603`), `role_packages.provenance/record_attribution/implementer_provenance_blocker_in` (`role_packages.py:1218,1303,482`), `sol_task_reconcile.count` (`sol_task_reconcile.py:741`)

**Writers/readers — `candidate_provenance_attempts`:**
- Writers: `role_packages._record_attempt_in` — INSERT, `src/hermes_orchestrator/role_packages.py:1101`
- Readers: `role_packages._record_attempt_in/attempts` (`role_packages.py:1093,1138`)

---

## 7. Candidate / review result

| table.column | schema (file:line) | Work kind |
|---|---|---|
| `reviews.state` / `reviews.merge_sha` / `reviews.reason` | `migrations/0008_qa_routing_reviews.sql:29-31` | review |
| `submitted_verdicts` (`verdict_json`,`state`,`result_json`) | `migrations/0052_submitted_verdicts.sql:22-24` | review |
| `verification_receipts` (`exit_code`,`test_counts`,`candidate_sha`) | `migrations/0046_verification_receipts.sql:28-31`; `candidate_sha` added `migrations/0106_verification_receipt_candidate.sql:20` | verify |

`submitted_verdicts` is Sol's explicit verdict submission, persisted once
per wake event before settlement runs (`migrations/0052_submitted_verdicts.sql:2-14`);
`reviews` is the durable settled outcome derived from it. `verification_receipts`
is a distinct, content-addressed, HMAC-signed attestation of a *command run*
(never a judgment) — see §Keep distinct: judgment (`reviews`/
`submitted_verdicts`) and CI/verification evidence (`verification_receipts`)
must not be collapsed into one fact family; they are listed together here
because acceptance criteria + delivery outcome both currently gate off all
three independently in several call sites (e.g. `graph_lifecycle.observe_binding`,
`graph_lifecycle.py:796-834`, reads both `reviews` and
`verification_receipts` to decide one completion policy).

**Writers — `reviews`:**
`graph_same_scope.return_same_scope_in` (`graph_same_scope.py:468`),
`reviews.attest_administrative_condition` (`reviews.py:1342`),
`reviews.rework_approved_unmerged_in` (`reviews.py:1939`),
`reviews.record_verdict_in` (`reviews.py:2168,2190`),
`reviews.reconcile_external_merge` (`reviews.py:4962`),
`reviews.reconcile_external_integration` (`reviews.py:5502`),
`reviews.reject_from_qa` (`reviews.py:5770`),
`reviews.escalate_ci_failure_in` (`reviews.py:5962`),
`reviews._transition` (`reviews.py:6245`)

**Readers — `reviews`:** 50+ sites; representative:
`baseline_scorecard._build_delivery` (`baseline_scorecard.py:1485`),
`candidate_withdrawal.withdraw_stale_submission` (`candidate_withdrawal.py:720`),
`ci_window._forward_successor_using` (`ci_window.py:754`),
`cli.satisfy_acceptance/_derived_pull_request` (`cli.py:7127,13732`),
`codex_merger.thread_references/_completed_administrative_review` (`codex_merger.py:2488,3120`),
`dashboard_sources._latest_reviews` (`dashboard_sources.py:1359`),
`graph_lifecycle.validate_completion_policy_in/observe_binding` (`graph_lifecycle.py:326,796`),
`merger_turns._obsolete_wake_reason/_reconcile_superseded_wake/
_maybe_rework_approved_unmerged/_reconcile_settled_wake` (`merger_turns.py:1070,1152,4311,986`),
`post_merge._record_merge_activated_in/_advance_verified_successor/
_discover_unadvanced_merges/_project_for_merge` (`post_merge.py:1058,353,447,952`),
`reviews.reconcile_merged_leases/reconcile_rework_lease/current_review/
issue_for_candidate` (`reviews.py:1067,1142,6105,6146`),
`terminal_ownership._resolve_terminal_review/_nonterminal_review/
projection_drift_issues/contradictory_settlements` (`terminal_ownership.py:331,385,746,793`).

**Writers — `submitted_verdicts`:**
`merger_turns._record_rework_settled_in` (`merger_turns.py:4606`),
`merger_turns._persist_submission` (`merger_turns.py:4699`),
`merger_turns._supersede_submission` (`merger_turns.py:4767`),
`merger_turns._record_settled_in` (`merger_turns.py:4846`),
`reviews.recover_skewed_correction_verdict` (`reviews.py:1698`)

**Readers — `submitted_verdicts`:**
`candidate_withdrawal.withdraw_stale_submission` (`candidate_withdrawal.py:727`),
`cli._candidate_submit_recover_descendant` (`cli.py:6238`),
`merger_turns._obsolete_wake_reason/reconcile_orphaned_submissions/
_has_submitted_verdict/_require_current_rework_identity_in/_read_submission/
_pending_submission` (`merger_turns.py:1063,1275,1365,4569,4658,4669`),
`reviews.reconcile_rework_lease/recover_skewed_correction_verdict`
(`reviews.py:1163,1487`), `terminal_turn_reconcile._completion_is_proven/refuse`
(`terminal_turn_reconcile.py:606,706`)

**Writers — `verification_receipts`:**
`verifier.run_verified` — `INSERT OR IGNORE`, `src/hermes_orchestrator/verifier.py:410`
(the only writer; content-addressed, HMAC-signed, never updated —
`migrations/0046_verification_receipts.sql:1-18`)

**Readers — `verification_receipts`:**
`baseline_scorecard._build_verification` (`baseline_scorecard.py:2100`),
`graph_lifecycle._evidence_event/observe_binding` (`graph_lifecycle.py:1010,834`),
`verifier._attested_binding/find_fresh/receipt_ids_for_gate/get`
(`verifier.py:508,614,692,700`)

---

## 8. Delivery state

| table.column | schema (file:line) | Work kind |
|---|---|---|
| `wake_deliveries.state` | `migrations/0004_wake_deliveries.sql:18` | deliver (external, GitHub/Codex transport) |
| `lead_assignments.state` | `migrations/0039_lead_assignments.sql:22-24` | transport (internal packet-delivery envelope) |
| `lead_terminal_wakes.state` | `migrations/0023_lead_terminal_wakes.sql:21` | transport (internal outbox) |
| `subagent_packets.state` (reservation lifecycle) | `migrations/0045_subagent_packets.sql:32-37` | impl (see §1) |

Three separate outbox/envelope state machines exist for three separate
transports (external candidate delivery to Sol via `wake_deliveries`,
internal lead-assignment packet publish/ack via `lead_assignments`, internal
terminal-wake outbox via `lead_terminal_wakes`), plus `subagent_packets.state`
which is an attempt/execution lifecycle, not a delivery envelope (listed
again here only because it uses the same word "state" and readers sometimes
conflate the two — see `dashboard_sources` and `residual_completion` which
read several of these `state` columns side by side to build one picture).
Each is a genuine separate delivery leg and should stay distinct per
§Keep distinct — none is a literal duplicate of another's identity, but the
underlying "has this unit of work been delivered to its next owner"
*question* is asked and answered independently by all three.

**Writers — `wake_deliveries`:**
`candidate_withdrawal._terminalize_wake` (`candidate_withdrawal.py:1070`),
`cli._candidate_submit_recover_descendant` (`cli.py:6248`),
`codex_merger.claim/payload_conflicts/_requeue_expired_claims/
record_wake_delivery_success/record_pending_wake_admission/
record_wake_attempt_failed/record_wake_dispatch/clear_wake_dispatch/
admit_wake/release_delivered_wake/complete_admitted_wake_in/
complete_delivered_wake_in` (`codex_merger.py:3421,3503,377,3801,4005,4121,4171,4249,4336,4395,4420,4464`),
`completed_turn_stall._stall` (`completed_turn_stall.py:1236`),
`legacy_wake_requeue._cutover` (`legacy_wake_requeue.py:407`),
`merger_turns._reconcile_settled_wake/_reconcile_superseded_wake/
_mark_wake_stalled/_requeue_stalled_wake/_retain_start_failure/
_advance_wake_to_reviewer_fix_successor/_complete_wake_in`
(`merger_turns.py:1003,1194,2112,2230,2487,3728,4648`),
`review_holds.hold/resume` (`review_holds.py:217,272`),
`reviews.recover_skewed_correction_verdict` (`reviews.py:1734`)

**Readers — `wake_deliveries`:** 40+ sites; representative:
`codex_merger._manifest_binding_holds/_other_custody_exists/
_admission_binds_to_row/admit_wake/next_releasable_candidate/
releasable_exact_candidate/pending_heartbeat_wakes/resolve_uncertain_channel`
(`codex_merger.py:1172,1295,1321,4349,4501,4547,4603,5745`),
`merger_turns.outstanding_wake/stalled_wakes/redeliver_pending_wakes_for_issue/
recover_exact_wake_delivery/redeliver_pending_wake_event/submit_review/
_persist_submission` (`merger_turns.py:946,2174,2613,2747,2836,3865,4707`),
`terminal_turn_reconcile._finish/refuse/_select_next_pending_id`
(`terminal_turn_reconcile.py:473,721,821`), `review_holds.hold/_slot_free/resume`
(`review_holds.py:173,96,253`).

**Writers — `lead_assignments.state`:**
`channel_hub._acknowledge_in_transaction` (`channel_hub.py:3447`),
`followup_unwind.unwind_harness_followup` (`followup_unwind.py:194`),
`lead_assignments.publish_in/rebind_cell_in/acknowledge_in/
supersede_published_in/supersede_acknowledged_in/retire_terminal_in`
(`lead_assignments.py:221,249,272,422,486,541,593,654`),
`lead_intake.acknowledge` (`lead_intake.py:830`),
`project_decommission._retire_assignment` (`project_decommission.py:1127`)

**Readers — `lead_assignments`:** 50+ sites; representative:
`assignment_supersede.hold/supersede_with_corrected_instruction`
(`assignment_supersede.py:274,686`), `channel_hub.publish_pending`
(`channel_hub.py:1292,1313,1400`), `issue_targeting.assignment_needs_activation/
_same_scope_return_needs_repair/target_harness_followup/acknowledge_target_in/
_confirmation_is_exact` (`issue_targeting.py:1681,320,670,827,987`),
`intent_revision.issue_intent/seat_intent/admit_continuation`
(`intent_revision.py:493,603,859`), `lead_intake.tick/next_offer`
(`lead_intake.py:1238,1286,641`), `terminal_ownership.settle_issue_ownership_in/
terminal_residue_issues` (`terminal_ownership.py:623,833`).

**Writers — `lead_terminal_wakes`:**
`channel_hub._acknowledge_in_transaction` (`channel_hub.py:3468`),
`intent_revision.admit_continuation` (`intent_revision.py:964`),
`lead_intake._settle_wake_and_channel` (`lead_intake.py:912`),
`lead_wakes._commit_reporting_insert/commit_coordinator_action_in/
mark_signaled/mark_delivered` (`lead_wakes.py:503,608,734,829`)

**Readers — `lead_terminal_wakes`:**
`channel_hub.publish_pending/_issue_id` (`channel_hub.py:1269,1380,3818`),
`decision_inbox._existing_wake` (`decision_inbox.py:341`),
`intent_revision.admit_continuation` (`intent_revision.py:899`),
`lead_intake.tick/next_offer/reconcile_split_deliveries`
(`lead_intake.py:1235,1267,632,956`), `lead_wakes._exists/_in_states/
awaiting_ack/get/find` (`lead_wakes.py:1555,690,697,798,848,875`)

---

## 9. Parked / blocked reason

| table.column | schema (file:line) | Work kind |
|---|---|---|
| `work_nodes.parked_reason` | `migrations/0070_project_work_graph.sql:44` | artifact |
| derived `obsolete_reason`/`unknown_reason` (packet/issue nodes, not stored) | `project_work_graph.py:1040-1046,975-979` | impl (derived only) |

Only `work_nodes` has a durable parked-reason column. Packet and issue
nodes get an equivalent *derived* reason computed fresh on every
`build_graph` call (never persisted) — `obsolete_reason` for packets whose
parent issue is terminal/unadmitted (`project_work_graph.py:1040-1046`) and
`unknown_reason` for any node with an unrecognized/malformed state
(`project_work_graph.py:975-979,1017-1022,995-999`). This is not literal
duplication (no second durable column) but is a duplicated *computation* —
the same "why is this blocked" judgment is expressed once as a stored
column (roadmap) and twice more as inline derivation logic (packet, issue).

**Writers/readers — `work_nodes.parked_reason`:**
- Writers: `project_work_graph.upsert_node_in` (`project_work_graph.py:452`), `project_work_graph.set_state` (`project_work_graph.py:532`), `graph_same_scope.return_same_scope_in` — cleared to NULL alongside `state='blocked'` (`graph_same_scope.py:651`), `graph_lifecycle.reconcile_in` — cleared to NULL on `state='done'` (`graph_lifecycle.py:1110`)
- Readers: `project_work_graph.build_graph` (`project_work_graph.py:1096`, field `stored_parked_reason` at `project_work_graph.py:1013`)

---

## 10. Ownership / writer

| table.column | schema (file:line) | Work kind |
|---|---|---|
| `worktree_leases.writer_role` / `writer_generation` / `writer_ref` | `migrations/0063_worktree_lease_writer.sql:18-20` | impl (worktree write exclusivity) |
| `worktree_leases.submitted_candidate_sha` | `migrations/0063_worktree_lease_writer.sql:21` | impl→review handoff marker |
| `work_claims.cell_id`/`role` | `migrations/0062_work_claims_worker_bindings.sql:29-41` | impl (see §5) |
| `operator_decisions.category` = `'coordinator_action'` | `migrations/0061_operator_decision_inbox.sql:23` | impl/review (authority routing) |

`worktree_leases.writer_role` is a two-valued exclusive-writer token
('fable'/'sol') for one physical worktree directory, transferred
atomically alongside `submitted_candidate_sha` (the exact SHA that
triggered the transfer — migration comment at
`migrations/0063_worktree_lease_writer.sql:3-17`). `work_claims` is cell-level
ownership of an issue (see §5). `operator_decisions.category='coordinator_action'`
is a third ownership concept — which *role* (not cell, not writer) currently
owns responding to a raised question. These three answer different
"who owns this right now" questions for three different resources
(a directory, a cell/issue pair, a decision) and are **keep distinct**
candidates, not consolidation targets, despite all three superficially being
"ownership."

**Writers — `worktree_leases.writer_role`/`submitted_candidate_sha`:**
`candidate_withdrawal._transfer_lease_to_fable` (`candidate_withdrawal.py:1101`),
`cli._candidate_submit_recover_descendant` (`cli.py:6254`),
`worktrees.register_in` (`worktrees.py:550`),
`worktrees.transfer_writer_in` (`worktrees.py:1305,1376`),
`worktrees.advance_submitted_candidate_in` (`worktrees.py:1536,1584`)
(plus `record_checkpoint`/`record_checkpoint_claimed`/`record_remote_verified`/
`claim_cleanup`/`claim_cleanup_set_in`/`release_cleanup`/`claim_checkpoint`/
`release_checkpoint`/`recover_cleanup`/`record_reclaimed`, which write other
`worktree_leases` columns but not `writer_role` — `worktrees.py:690,814,872,918,968,1001,1057,1115,1151,1180`)

**Readers (functions touching `writer_role` or `submitted_candidate_sha`,
deduplicated):**
`lead_rehome.former_assignment_workspace` (`lead_rehome.py:82`),
`merge_flow.sol_owned_lane_cwd` (`merge_flow.py:382`),
`completed_turn_stall._guard_owed/_check_row` (`completed_turn_stall.py:471,989`),
`reviews.transfer_writer_in/advance_submitted_candidate_in/
_reconcile_stranded_lease_in/_return_writer_to_fable_in/
_return_merged_writer_to_fable_in/reconcile_merged_leases/
reconcile_rework_lease/recover_skewed_correction_verdict/
_ci_settlement_still_owed_in/_lease_disposition/
_reviewer_fix_lease_mapping_proven_in`
(`reviews.py:343,358,830,886,933,1062,1186,1561,4433,4722,672`),
`residual_dispositions._verify_writer_returned_or_absent` (`residual_dispositions.py:668`),
`merger_turns.reconcile_uncertain_channel/_queue_lease_conflict/
_advance_coupled_lease_for_reviewer_fix_in` (`merger_turns.py:1410,1478,3490`),
`candidate_withdrawal.as_dict/withdraw_stale_submission/_replay_outcome/
_transfer_lease_to_fable` (`candidate_withdrawal.py:474,747,1023,1101`),
`pending_wake_admission._bind` (`pending_wake_admission.py:393`),
`legacy_wake_requeue._check` (`legacy_wake_requeue.py:298`),
`failed_launch_reseat._prove_authorized` (`failed_launch_reseat.py:1025`),
`issue_targeting._same_scope_return_needs_repair` (`issue_targeting.py:302`),
`cli._candidate_submit_recover_descendant/_capped_lane_checkpoint/
checkpoint/_headroom` (`cli.py:6212,13496,13538,17221`),
`graph_same_scope.return_same_scope_in` (`graph_same_scope.py:405`),
`channel_reconnect.durable_lead_cwds` (`channel_reconnect.py:565`),
`assignment_supersede.supersede_with_corrected_instruction` (`assignment_supersede.py:861`),
`codex_merger.wake_input_digest/_lease_binding_holds/resolve_uncertain_channel`
(`codex_merger.py:1106,1141,5729`), `cells.rotation_cwd/_rotation_lease`
(`cells.py:1886,1909`), `handoff_permits._prove_lease` (`handoff_permits.py:424`),
`worktrees.bind_issue_worktree/writer_of/transfer_writer/checkpoint/
_checkpoint_claim_refusal/_row_to_lease` (`worktrees.py:430,1204,1422,1994,2457,2517`),
`emission.exists/transfer_writer/_hand_over_to_sol` (`emission.py:228,255,772`),
`builder_seats.count` (`builder_seats.py:532`),
`channel_recovery._work_fingerprint` (`channel_recovery.py:475`),
`intent_revision.stale_continuations` (`intent_revision.py:1494`)

**Writers — `operator_decisions.category='coordinator_action'`:**
`coordinator_actions._build_decision_request` (sets `category="coordinator_action"`,
`src/hermes_orchestrator/coordinator_actions.py:437`), consumed by
`operator_decisions.record_pending`/`raise_request_in`
(`operator_decisions.py:178,342`)

**Readers — `operator_decisions.category`:**
`coordinator_actions.pending_coordinator_action_in/pending_coordinator_action`
(`coordinator_actions.py:319,355`), `decision_inbox.resolve/reconcile`
(`decision_inbox.py:174,301`)

---

## Consolidation order

Proposed vertical migration order, each removing one duplicated writer and
switching its readers to the new single owning field. Ordered so each
vertical's readers are stable before the next vertical starts (no vertical
reads a field a later vertical is about to delete).

1. **Packet `depends_on_json` → `work_edges`** (already in progress,
   concurrent agent in this worktree). Writer to remove:
   `subagent_packets.create` writing `depends_on_json`
   (`subagent_packets.py:273-276`). Readers to switch: `subagent_packets.reserve`
   (`subagent_packets.py:402,429`), `subagent_packets._released_in_cell`
   (`subagent_packets.py:785`), `subagent_packets._record`
   (`subagent_packets.py:936`), `work_context._planned_packets/
   _released_packets` (`work_context.py:228,247`), and
   `project_work_graph.build_graph`'s `packet_prereq_edges` merge
   (`project_work_graph.py:1008,1026,1123-1132`) — once packets only ever
   read prerequisite state from `work_edges`, `build_graph`'s
   `edge_pairs = set(packet_prereq_edges); edge_pairs.update(work_edges rows)`
   union (`project_work_graph.py:1128-1132`) collapses to a single
   `SELECT ... FROM work_edges` with no packet-side union.

2. **`work_nodes.claims_json` / `subagent_packets.allowed_files_json`+
   `worktree` → one claims representation, `work_node_bindings.claims_json`
   as the execution-time source of truth.** Depends on (1) because
   `build_graph` cannot present one claim vocabulary for packets and
   roadmap nodes until packet nodes stop deriving prerequisite state from
   two sources. Writer to remove: the packet-node synthetic claim assembly
   in `project_work_graph.build_graph` (`project_work_graph.py:1046-1059`,
   `claims = tuple(f"file:{p}" ...) + (worktree...)`), replaced by reading
   the committed snapshot already held in `work_node_bindings.claims_json`
   once a packet is bound. Readers to switch: `graph_lifecycle.drift_report`
   (`graph_lifecycle.py:953`), `project_work_graph.issue_execution_active`
   (`project_work_graph.py:206`) — both already read
   `work_node_bindings.claims_json` for bound roadmap nodes and would gain
   packets for free.

3. **`admitted_issues.dependency_ready` → derived from `work_edges` at
   read time**, dropping the externally-flipped boolean. Depends on (1)
   because until packet-level prerequisites are all in `work_edges`, an
   issue's readiness cannot be computed purely from the graph. Writers to
   remove: `queue.mark_dependency_ready` (`queue.py:629`),
   `queue.restore_readiness_after_requeue` (`queue.py:691`). Readers to
   switch: `issue_targeting._prove_development_target/
   target_harness_followup` (`issue_targeting.py:383,595`),
   `cells._activate_issue_body` (`cells.py:1085`), `work_context.work_context`
   (`work_context.py:463`) — all would call a `project_work_graph`
   readiness query instead of selecting the stored flag.

4. **Delivery-state trio (`wake_deliveries.state`,
   `lead_assignments.state`, `lead_terminal_wakes.state`) → kept as three
   tables but with one shared `TransportState` enum/module** (not a single
   table — they gate genuinely different transports; see §Keep distinct).
   This is a naming/enum consolidation, not a schema merge: today each
   table's `state` CHECK constraint and each writer's string literals are
   defined independently (`migrations/0004_wake_deliveries.sql:18`,
   `migrations/0039_lead_assignments.sql:22-24`,
   `migrations/0023_lead_terminal_wakes.sql:21`), so a state name typo in
   one writer can silently diverge from the other two. Do this last since
   it touches the highest-fanout writers (`codex_merger.py`,
   `merger_turns.py`, `lead_assignments.py`) and should only start once the
   graph-facing verticals (1-3) are stable and no longer changing those
   same files' surrounding code.

---

## Keep distinct

- **Transport admission** (`wake_deliveries`, `lead_assignments`,
  `lead_terminal_wakes`, `lead_intake_deliveries`) — each is a durable
  outbox for a different physical transport (external Codex/GitHub wake
  delivery, internal lead-assignment packet publish/ack, internal
  terminal-wake outbox, cmux intake delivery). Collapsing them loses the
  distinct idempotency keys each was designed around (see
  `migrations/0004_wake_deliveries.sql`, `migrations/0039_lead_assignments.sql`,
  `migrations/0023_lead_terminal_wakes.sql`).
- **Execution result** (`work_claims`/`worker_bindings` cell ownership vs.
  `work_node_bindings` graph-node binding) — migration 0062 already split
  cell ownership from worker identity on purpose
  (`migrations/0062_work_claims_worker_bindings.sql:2-27`); `work_node_bindings`
  (migration 0103) is a third, graph-level binding of a *node* (which may be
  an issue, a packet, or a roadmap item) to an executor string, not a cell —
  these three answer different questions ("does this cell own this issue",
  "which worker session is live", "which executor is bound to this graph
  node") and should not be merged.
- **Review judgment** (`reviews`, `submitted_verdicts`) vs. **CI/
  verification evidence** (`verification_receipts`, `candidate_attributions`,
  `candidate_provenance`) — a verdict is a human/Sol judgment call; a
  verification receipt is a signed, content-addressed measurement a model
  can never forge (`migrations/0046_verification_receipts.sql:1-18`).
  Provenance (`candidate_provenance`) is prospective attribution capture,
  never a judgment. Keep all three as separate write paths with separate
  trust models.
- **External delivery** (GitHub PR state inside `reviews.merge_sha`/
  `reason`, `wake_deliveries` dispatch/admission columns) is bound to
  outside-world state (a PR, a Codex task) that this codebase does not
  control and cannot make internally consistent with graph state by
  fiat — keep it as an explicitly reconciled external fact, not folded into
  `work_nodes`/`work_node_bindings`.
- **Artifact lifetime** (`work_nodes`/`work_node_bindings`, pinned to
  `kind='roadmap'` durable storage plus live-derived issue/packet nodes,
  `migrations/0070_project_work_graph.sql:13-17`) is deliberately NOT meant
  to durably store issue or packet identity — the 0070 migration comment is
  explicit that "issue and packet nodes are always derived live from their
  own tables ... so there is exactly one durable representation of each
  kind of work." Do not add issue/packet rows to `work_nodes`; keep deriving
  them.

---

## Deleted/compatibility placeholder

To be filled in by the lead as each vertical above ships (one row per
migration/removal, not per PR):

| Vertical | Migration(s) | Writer removed | Readers switched | Compatibility shim (if any) | Removed on | Verified by |
|---|---|---|---|---|---|---|
| _(packet depends_on_json → work_edges)_ | | | | | | |
| _(claims unification)_ | | | | | | |
| _(dependency_ready derivation)_ | | | | | | |
| _(delivery-state enum unification)_ | | | | | | |
