<!-- generated: python -m hermes_orchestrator.reference_docs --write -->
# Event reference

Every event type, from a static AST scan of `src/hermes_orchestrator/*.py` for `EventInput(event_type=...)`. A type ending `*` is an f-string's static prefix (the suffix is chosen at runtime); meaning is filled in only from a small hand-maintained dictionary in the generator and left blank otherwise -- never invented. Regenerate with `uv run python -m hermes_orchestrator.reference_docs --write`; `--check` fails when this file is stale.

| event_type | emitter module(s) | meaning |
| --- | --- | --- |
| `acceptance.required` | `hermes_orchestrator.acceptance` | an issue now has an active acceptance gate |
| `acceptance.satisfied` | `hermes_orchestrator.acceptance` | an issue's acceptance gate predicates all hold |
| `account_alias.bound` | `hermes_orchestrator.account_switch` |  |
| `account_credential.enrolled` | `hermes_orchestrator.account_credentials` |  |
| `account_grant.recorded` | `hermes_orchestrator.account_credentials` |  |
| `account_preservation.retired` | `hermes_orchestrator.account_switch` |  |
| `account_stores.config_finding` | `hermes_orchestrator.cli` |  |
| `account_switch.abandoned` | `hermes_orchestrator.account_switch` |  |
| `account_switch.adopted` | `hermes_orchestrator.account_switch` |  |
| `account_switch.adoption_uncertain` | `hermes_orchestrator.account_switch` |  |
| `account_switch.begun` | `hermes_orchestrator.account_switch` |  |
| `account_switch.bound` | `hermes_orchestrator.account_switch` |  |
| `account_switch.completed` | `hermes_orchestrator.account_switch` |  |
| `account_switch.credential_write_outcome_unknown` | `hermes_orchestrator.account_switch` |  |
| `account_switch.destination_verified` | `hermes_orchestrator.account_switch` |  |
| `account_switch.handed_back` | `hermes_orchestrator.account_switch` |  |
| `account_switch.mirror_refresh_intended` | `hermes_orchestrator.account_switch` |  |
| `account_switch.mirror_refreshed` | `hermes_orchestrator.account_switch` |  |
| `account_switch.mirror_restored` | `hermes_orchestrator.account_switch` |  |
| `account_switch.rollback_intended` | `hermes_orchestrator.account_switch` |  |
| `account_switch.rollback_restore_advanced` | `hermes_orchestrator.account_switch` |  |
| `account_switch.rollback_restore_failed` | `hermes_orchestrator.account_switch` |  |
| `account_switch.rolled_back` | `hermes_orchestrator.account_switch` |  |
| `account_switch.store_adopt_intended` | `hermes_orchestrator.account_switch` |  |
| `account_switch.store_adopted` | `hermes_orchestrator.account_switch` |  |
| `account_switch.superseded_by_login` | `hermes_orchestrator.account_switch` |  |
| `activation.*` | `hermes_orchestrator.activation`, `hermes_orchestrator.post_merge` |  |
| `activation.applier_claimed` | `hermes_orchestrator.post_merge` |  |
| `activation.applier_spawn_failed` | `hermes_orchestrator.post_merge` |  |
| `activation.applier_spawned` | `hermes_orchestrator.post_merge` |  |
| `activation.intended` | `hermes_orchestrator.post_merge` |  |
| `activation.kickstarted` | `hermes_orchestrator.activation` | an activation apply is about to restart the fleet; payload `generation` and `rollback`. Startup timing starts here (INFRA-613) |
| `activation.verified` | `hermes_orchestrator.activation_notice` |  |
| `advance_review.evidence_consumed` | `hermes_orchestrator.merger_turns` |  |
| `advance_review.evidence_ignored` | `hermes_orchestrator.merger_turns` |  |
| `advance_review.offer_skipped` | `hermes_orchestrator.merger_turns` |  |
| `aggregate.merge_receipt` | `hermes_orchestrator.merge` |  |
| `aggregate.postmerge_verified` | `hermes_orchestrator.merge` |  |
| `aggregate_pr.refounded` | `hermes_orchestrator.merge` |  |
| `aggregate_pr.reopened` | `hermes_orchestrator.merge` |  |
| `assignment.acknowledged` | `hermes_orchestrator.lead_assignments` |  |
| `assignment.published` | `hermes_orchestrator.lead_assignments` |  |
| `assignment.rebound` | `hermes_orchestrator.lead_assignments` |  |
| `assignment.replay_held` | `hermes_orchestrator.assignment_supersede` |  |
| `assignment.residual_linked` | `hermes_orchestrator.lead_assignments` |  |
| `assignment.retired_terminal` | `hermes_orchestrator.lead_assignments`, `hermes_orchestrator.project_decommission` |  |
| `assignment.superseded` | `hermes_orchestrator.followup_unwind`, `hermes_orchestrator.lead_assignments` |  |
| `assignment.superseded_by_reseat` | `hermes_orchestrator.failed_launch_reseat` |  |
| `assignment.superseded_with_correction` | `hermes_orchestrator.assignment_supersede` |  |
| `assignments.frozen` | `hermes_orchestrator.cells` |  |
| `builder_seat.retire_refused` | `hermes_orchestrator.builder_seats` |  |
| `builder_seat.retired` | `hermes_orchestrator.builder_seats` |  |
| `candidate.superseded_by_descendant` | `hermes_orchestrator.cli` |  |
| `candidate_attribution.incomplete` | `hermes_orchestrator.reviews` |  |
| `candidate_reservation.manifest_cleaned` | `hermes_orchestrator.candidate_withdrawal` |  |
| `candidate_reservation.withdrawn` | `hermes_orchestrator.candidate_withdrawal` |  |
| `channel.assignment_held` | `hermes_orchestrator.channel_hub` |  |
| `channel.closed` | `hermes_orchestrator.channel_hub`, `hermes_orchestrator.project_decommission` |  |
| `channel.ownership_unproven` | `hermes_orchestrator.channel_hub` |  |
| `channel.retention_swept` | `hermes_orchestrator.channel_retention` |  |
| `channel.send_refused` | `hermes_orchestrator.channel_hub` |  |
| `channel_event.fallback_claimed` | `hermes_orchestrator.channel_hub` |  |
| `channel_restore.anchor_recaptured` | `hermes_orchestrator.channel_restore` |  |
| `channel_restore.config_regenerated` | `hermes_orchestrator.channel_restore` |  |
| `channel_restore.refused` | `hermes_orchestrator.channel_restore`, `hermes_orchestrator.cli` |  |
| `channel_restore.trust_confirm_failed` | `hermes_orchestrator.channel_restore` |  |
| `channel_restore.trust_watch_refused` | `hermes_orchestrator.channel_restore` |  |
| `channel_trust_anchor.adopted` | `hermes_orchestrator.channel_trust` |  |
| `channel_trust_anchor.captured` | `hermes_orchestrator.channel_trust` |  |
| `channel_trust_anchor.prompt_completed` | `hermes_orchestrator.channel_trust` |  |
| `channel_trust_anchor.rebound` | `hermes_orchestrator.channel_trust` |  |
| `channel_trust_anchor.retired` | `hermes_orchestrator.channel_trust` |  |
| `checkpoint_request.*` | `hermes_orchestrator.checkpoints` |  |
| `checkpoint_request.delivered` | `hermes_orchestrator.checkpoints` |  |
| `checkpoint_request.pending` | `hermes_orchestrator.checkpoints` |  |
| `checkpoint_safety.invalidated` | `hermes_orchestrator.checkpoints` |  |
| `checkpoint_safety.safe` | `hermes_orchestrator.checkpoints` |  |
| `ci_failure_groups.covered_by_red_base` | `hermes_orchestrator.ci_window` |  |
| `ci_failure_groups.hold_refused` | `hermes_orchestrator.coordinator_actions` |  |
| `ci_failure_groups.late_failure_reconciled` | `hermes_orchestrator.ci_window` |  |
| `ci_failure_groups.regrouped` | `hermes_orchestrator.ci_window` |  |
| `ci_merge_ledger.failure_reopened` | `hermes_orchestrator.ci_window` |  |
| `ci_repair.attempt_failed` | `hermes_orchestrator.codex_merger` |  |
| `ci_repair.binding_retired` | `hermes_orchestrator.codex_merger` |  |
| `ci_repair.delivered` | `hermes_orchestrator.codex_merger` |  |
| `ci_repair.delivery_claimed` | `hermes_orchestrator.codex_merger` |  |
| `ci_repair.dispatch_attempted` | `hermes_orchestrator.codex_merger` |  |
| `ci_repair.dispatch_cleared` | `hermes_orchestrator.codex_merger` |  |
| `ci_repair.escalated` | `hermes_orchestrator.codex_merger` |  |
| `ci_repair.rearmed` | `hermes_orchestrator.codex_merger` |  |
| `ci_repair.registered` | `hermes_orchestrator.codex_merger` |  |
| `ci_repair.repaired` | `hermes_orchestrator.codex_merger` |  |
| `ci_repair.retired` | `hermes_orchestrator.codex_merger` |  |
| `ci_repair_custody.abandoned` | `hermes_orchestrator.ci_repair_custody` |  |
| `ci_repair_custody.bound` | `hermes_orchestrator.ci_repair_custody` |  |
| `ci_repair_custody.consumed` | `hermes_orchestrator.ci_repair_custody` |  |
| `ci_window.integration_head_rechecked` | `hermes_orchestrator.ci_window` |  |
| `ci_window.lookup_continuation` | `hermes_orchestrator.ci_window` |  |
| `ci_window.observation_failed` | `hermes_orchestrator.ci_window` |  |
| `ci_window.origin_failure_recorded` | `hermes_orchestrator.ci_window` |  |
| `ci_window.post_merge_ab_attempts_exhausted` | `hermes_orchestrator.post_merge_ab` |  |
| `ci_window.post_merge_ab_retry_granted` | `hermes_orchestrator.post_merge_ab` |  |
| `ci_window.post_merge_ab_spawned` | `hermes_orchestrator.post_merge_ab` |  |
| `ci_window.post_merge_ab_started` | `hermes_orchestrator.post_merge_ab` |  |
| `ci_window.stopped_failure_reclassified` | `hermes_orchestrator.ci_window` |  |
| `cmux.hibernation` | `hermes_orchestrator.cmux_surfaces` |  |
| `cmux.seat_failed` | `hermes_orchestrator.cells` |  |
| `cmux_binding.*` | `hermes_orchestrator.cmux_surfaces` |  |
| `cmux_binding.closed` | `hermes_orchestrator.project_decommission` |  |
| `cmux_binding.readopted` | `hermes_orchestrator.cmux_surfaces` |  |
| `cmux_binding.relinked` | `hermes_orchestrator.cmux_surfaces` |  |
| `cmux_binding.residual` | `hermes_orchestrator.cmux_surfaces`, `hermes_orchestrator.project_decommission` |  |
| `cmux_binding.surface_attributed` | `hermes_orchestrator.cmux_surfaces` |  |
| `cmux_binding.surface_followed` | `hermes_orchestrator.cmux_surfaces` |  |
| `cmux_binding.surface_rebound` | `hermes_orchestrator.cmux_surfaces` |  |
| `cmux_binding.surface_unattributed` | `hermes_orchestrator.cmux_surfaces` |  |
| `cmux_intent.*` | `hermes_orchestrator.cmux_surfaces` |  |
| `cmux_intent.recorded` | `hermes_orchestrator.cmux_surfaces` |  |
| `completion.scope_required` | `hermes_orchestrator.completion_barrier` |  |
| `config_adoption.*` | `hermes_orchestrator.config_adoption` |  |
| `config_adoption.claim_recovered` | `hermes_orchestrator.config_adoption` |  |
| `config_adoption.refused` | `hermes_orchestrator.config_adoption` |  |
| `context.*` | `hermes_orchestrator.context` | a seat's context pressure moved to a new state |
| `context.measurement_uncertain` | `hermes_orchestrator.context` |  |
| `context.reset` | `hermes_orchestrator.context` |  |
| `continuation.held_paused` | `hermes_orchestrator.intent_revision` |  |
| `continuation.held_system` | `hermes_orchestrator.intent_revision` |  |
| `continuation.held_unreconciled` | `hermes_orchestrator.intent_revision` |  |
| `continuation.stale_superseded` | `hermes_orchestrator.intent_revision` |  |
| `control_operation.acknowledged` | `hermes_orchestrator.control_operations`, `hermes_orchestrator.native_intent` |  |
| `control_operation.consumed` | `hermes_orchestrator.control_operations` |  |
| `control_operation.published` | `hermes_orchestrator.control_operations` |  |
| `control_operation.readdressed` | `hermes_orchestrator.control_operations` |  |
| `coordinator.restart_requested` | `hermes_orchestrator.coordinator_restart` |  |
| `coordinator_action.merger_hold` | `hermes_orchestrator.merger_turns` |  |
| `coordinator_action.request_failed` | `hermes_orchestrator.coordinator_actions` |  |
| `coordinator_action.requested` | `hermes_orchestrator.coordinator_actions` |  |
| `coordinator_action.resolved` | `hermes_orchestrator.coordinator_actions`, `hermes_orchestrator.decision_inbox` |  |
| `credential_identity_change_notice.resolved` | `hermes_orchestrator.stored_login_drift` |  |
| `credential_identity_notice.resolved` | `hermes_orchestrator.identity_notice` |  |
| `credential_renewal.claimed` | `hermes_orchestrator.credential_renewal` |  |
| `credential_renewal.completed` | `hermes_orchestrator.credential_renewal` |  |
| `credential_renewal.predecessor_evidence_malformed_diagnosed` | `hermes_orchestrator.credential_renewal` |  |
| `credential_renewal.released` | `hermes_orchestrator.credential_renewal` |  |
| `credential_renewal.renewed` | `hermes_orchestrator.credential_renewal` |  |
| `credential_renewal.takeover` | `hermes_orchestrator.credential_renewal` |  |
| `credential_renewal.trigger_abandoned` | `hermes_orchestrator.credential_renewal` |  |
| `credential_renewal.trigger_effect_discarded` | `hermes_orchestrator.credential_renewal` |  |
| `credential_renewal.trigger_intended` | `hermes_orchestrator.credential_renewal` |  |
| `credential_renewal.trigger_started` | `hermes_orchestrator.credential_renewal` |  |
| `decision_request.comment_posted` | `hermes_orchestrator.task_linear_sync` |  |
| `decision_request.requested` | `hermes_orchestrator.decision_requests` |  |
| `disk.reclaim_pass` | `hermes_orchestrator.cli` |  |
| `dispatch_window.closed` | `hermes_orchestrator.dispatch_metrics` |  |
| `dispatch_window.opened` | `hermes_orchestrator.dispatch_metrics` |  |
| `failed_launch_reseat.staged` | `hermes_orchestrator.failed_launch_reseat` |  |
| `failed_launch_reseat.transferred` | `hermes_orchestrator.failed_launch_reseat` |  |
| `failed_launch_residue.reconciled` | `hermes_orchestrator.failed_launch_residue` |  |
| `fakechat_port.issued` | `hermes_orchestrator.fakechat_signal` |  |
| `fakechat_port.retired` | `hermes_orchestrator.fakechat_signal` |  |
| `handoff_permit.action_admitted` | `hermes_orchestrator.handoff_permits` |  |
| `handoff_permit.consumed` | `hermes_orchestrator.handoff_permits` |  |
| `handoff_permit.head_rebound` | `hermes_orchestrator.handoff_permits` |  |
| `handoff_permit.issued` | `hermes_orchestrator.cells`, `hermes_orchestrator.handoff_permits` |  |
| `handoff_permit.revoked` | `hermes_orchestrator.handoff_permits`, `hermes_orchestrator.project_decommission` |  |
| `issue.admitted` | `hermes_orchestrator.queue` | an issue was admitted into the private queue |
| `issue.completed` | `hermes_orchestrator.queue` |  |
| `issue.failed_launch_recovery_pending` | `hermes_orchestrator.cells` |  |
| `issue.followup_unwound` | `hermes_orchestrator.followup_unwind` |  |
| `issue.linear_projection_not_applied` | `hermes_orchestrator.linear_reconcile`, `hermes_orchestrator.reviews` |  |
| `issue.linear_restored_done` | `hermes_orchestrator.linear_reconcile` |  |
| `issue.linear_unavailable` | `hermes_orchestrator.linear_reconcile` |  |
| `issue.parked` | `hermes_orchestrator.work_park` |  |
| `issue.reactivated` | `hermes_orchestrator.queue` |  |
| `issue.reconciled_from_linear` | `hermes_orchestrator.linear_reconcile` |  |
| `issue.released` | `hermes_orchestrator.issue_release` |  |
| `issue.reprioritized` | `hermes_orchestrator.queue` |  |
| `issue.started` | `hermes_orchestrator.cells` |  |
| `issue.targeted` | `hermes_orchestrator.issue_targeting` |  |
| `issue.transitioned` | `hermes_orchestrator.queue` |  |
| `issue.unparked` | `hermes_orchestrator.work_park` |  |
| `issue_target.composed` | `hermes_orchestrator.issue_targeting` |  |
| `issue_target.expired` | `hermes_orchestrator.target_expiry` |  |
| `issue_targeting.instruction` | `hermes_orchestrator.issue_targeting` |  |
| `issue_targeting.same_scope_repair` | `hermes_orchestrator.issue_targeting` |  |
| `lead_child.completed` | `hermes_orchestrator.lead_children` |  |
| `lead_child.execution_superseded` | `hermes_orchestrator.lead_children` |  |
| `lead_child.invocation_ambiguous` | `hermes_orchestrator.lead_children` |  |
| `lead_child.nested_fence_resolved` | `hermes_orchestrator.lead_children` |  |
| `lead_child.notification_unbound` | `hermes_orchestrator.lead_children` |  |
| `lead_child.packet_settlement_deferred` | `hermes_orchestrator.lead_children` |  |
| `lead_child.packet_settlement_refused` | `hermes_orchestrator.lead_children` |  |
| `lead_child.reconciled` | `hermes_orchestrator.lead_children` |  |
| `lead_child.report_gap_surfaced` | `hermes_orchestrator.child_report` | the lead's Stop surfaced (or retired) one returned-without-report mark |
| `lead_child.resume_reserved` | `hermes_orchestrator.resume_gate` |  |
| `lead_child.resume_unreserved` | `hermes_orchestrator.resume_gate` |  |
| `lead_child.returned_without_report` | `hermes_orchestrator.child_report` | a child's stop carried no report (INFRA-606); surfaced once at the lead's next Stop |
| `lead_child.start_refused` | `hermes_orchestrator.lead_children` |  |
| `lead_child.start_replayed` | `hermes_orchestrator.lead_children` |  |
| `lead_child.started` | `hermes_orchestrator.lead_children` |  |
| `lead_child.stop_absorbed` | `hermes_orchestrator.lead_children` |  |
| `lead_child.stop_ignored` | `hermes_orchestrator.lead_children` |  |
| `lead_children.accounting` | `hermes_orchestrator.cli` |  |
| `lead_correction.acknowledged` | `hermes_orchestrator.lead_outbox` |  |
| `lead_correction.finding_appended` | `hermes_orchestrator.lead_outbox` |  |
| `lead_correction.queued` | `hermes_orchestrator.lead_outbox` |  |
| `lead_correction.reinstated` | `hermes_orchestrator.lead_outbox` |  |
| `lead_correction.reservation_released` | `hermes_orchestrator.lead_outbox` |  |
| `lead_correction.reserved` | `hermes_orchestrator.lead_outbox` |  |
| `lead_correction.resolved` | `hermes_orchestrator.lead_outbox` |  |
| `lead_correction.rework_group_refused` | `hermes_orchestrator.lead_outbox` |  |
| `lead_correction.rework_planned` | `hermes_orchestrator.lead_outbox` |  |
| `lead_hook.unbound` | `hermes_orchestrator.cli` |  |
| `lead_input.reconciled` | `hermes_orchestrator.cli`, `hermes_orchestrator.native_intent` |  |
| `lead_intake.nudge_claimed` | `hermes_orchestrator.lead_intake` |  |
| `lead_prompt.child_notification` | `hermes_orchestrator.native_intent` |  |
| `lead_restart.claim_acquired` | `hermes_orchestrator.lead_restart` |  |
| `lead_restart.claim_recovered` | `hermes_orchestrator.lead_children` |  |
| `lead_restart.claim_released` | `hermes_orchestrator.lead_restart` |  |
| `lead_restart.claim_renewed` | `hermes_orchestrator.lead_restart` |  |
| `lead_restart.refused` | `hermes_orchestrator.lead_restart` |  |
| `lead_restart.respawned` | `hermes_orchestrator.lead_restart` |  |
| `lead_restart.unverified` | `hermes_orchestrator.lead_restart` |  |
| `lead_restart.verified` | `hermes_orchestrator.lead_restart` |  |
| `lead_restart.verified_hooks_not_adopted` | `hermes_orchestrator.lead_restart` |  |
| `lead_rotation.abandoned` | `hermes_orchestrator.lead_rotation` |  |
| `lead_rotation.attempt` | `hermes_orchestrator.lead_rotation` |  |
| `lead_rotation.awaiting_handoff` | `hermes_orchestrator.lead_rotation` |  |
| `lead_rotation.awaiting_resumed` | `hermes_orchestrator.lead_rotation` |  |
| `lead_rotation.capped_lane_checkpointed` | `hermes_orchestrator.lead_rotation` |  |
| `lead_rotation.completed` | `hermes_orchestrator.lead_rotation` |  |
| `lead_rotation.pending` | `hermes_orchestrator.lead_rotation` |  |
| `lead_rotation.renewed` | `hermes_orchestrator.lead_rotation` |  |
| `lead_rotation.replacement_abandoned` | `hermes_orchestrator.lead_rotation` |  |
| `lead_rotation.retired_handoff_recovered` | `hermes_orchestrator.handoff_recovery` |  |
| `lead_rotation.takeover` | `hermes_orchestrator.lead_rotation` |  |
| `lead_rotation.yielded` | `hermes_orchestrator.lead_rotation` |  |
| `lead_seat.worker_shortfall` | `hermes_orchestrator.worker_shortfall` | a lead seat flipped between short and not short of its worker target (INFRA-606) |
| `lead_turn.stopped` | `hermes_orchestrator.cli` |  |
| `lead_wake.coalesced` | `hermes_orchestrator.decision_inbox` |  |
| `lead_wake.committed` | `hermes_orchestrator.lead_wakes` |  |
| `lead_wake.delivered` | `hermes_orchestrator.channel_hub`, `hermes_orchestrator.lead_intake`, `hermes_orchestrator.lead_wakes` |  |
| `lead_wake.publish_failed` | `hermes_orchestrator.cells` |  |
| `lead_wake.repair_failed` | `hermes_orchestrator.lead_wakes` |  |
| `lead_wake.resignaled` | `hermes_orchestrator.lead_wakes` |  |
| `lead_wake.signaled` | `hermes_orchestrator.lead_wakes` |  |
| `managed_launch.seat_pid_associated` | `hermes_orchestrator.managed_launches` |  |
| `merge.advanced` | `hermes_orchestrator.post_merge` |  |
| `merge.convergence_skipped` | `hermes_orchestrator.reviews` |  |
| `merge.proven` | `hermes_orchestrator.reviews` |  |
| `merge.successor_pending` | `hermes_orchestrator.post_merge` |  |
| `merge_effect.included` | `hermes_orchestrator.reviews` |  |
| `merge_effect.resolved` | `hermes_orchestrator.reviews` |  |
| `merger.admission_catchup` | `hermes_orchestrator.merger_session` |  |
| `merger.channel_recovery_attempted` | `hermes_orchestrator.merger_session` |  |
| `merger.channel_recovery_escalated` | `hermes_orchestrator.merger_session` |  |
| `merger.contract_adopted` | `hermes_orchestrator.codex_merger` |  |
| `merger.release_held_project_paused` | `hermes_orchestrator.codex_merger` |  |
| `merger.release_held_system` | `hermes_orchestrator.codex_merger` |  |
| `merger.seat_tick_failed` | `hermes_orchestrator.merger_session`, `hermes_orchestrator.reviews` |  |
| `merger.session_opened` | `hermes_orchestrator.merger_session` |  |
| `merger.session_released` | `hermes_orchestrator.merger_session` |  |
| `merger.stalled_wakes_outstanding` | `hermes_orchestrator.merger_session` |  |
| `merger.turn_retry_requested` | `hermes_orchestrator.merger_turns` |  |
| `merger.turn_stalled` | `hermes_orchestrator.completed_turn_stall`, `hermes_orchestrator.merger_turns` |  |
| `merger.turn_start_failed` | `hermes_orchestrator.merger_turns` |  |
| `merger_switch.*` | `hermes_orchestrator.role_drift_reconcile` |  |
| `operator_decision.auto_resolved` | `hermes_orchestrator.activation_notice`, `hermes_orchestrator.response_watchdog` |  |
| `operator_decision.raised` | `hermes_orchestrator.decision_inbox` |  |
| `operator_decision.unrecorded_comment` | `hermes_orchestrator.linear_reconcile` |  |
| `operator_instruction.disposition` | `hermes_orchestrator.remote.orchestrator_instructions` |  |
| `operator_instruction.received` | `hermes_orchestrator.remote.orchestrator_instructions` |  |
| `ownership.terminal_settled` | `hermes_orchestrator.terminal_ownership` |  |
| `photon_message_refused` | `hermes_orchestrator.remote.photon` |  |
| `photon_notification_rendered` | `hermes_orchestrator.remote.photon` |  |
| `photon_stream.*` | `hermes_orchestrator.cli` |  |
| `process.*` | `hermes_orchestrator.processes` | a leased process moved to a new phase or state |
| `process.registered` | `hermes_orchestrator.processes` |  |
| `process.stop_unconfirmed` | `hermes_orchestrator.processes` |  |
| `process_lease.expired` | `hermes_orchestrator.service` |  |
| `profile_lease.released` | `hermes_orchestrator.project_decommission` |  |
| `profile_rollout.applied` | `hermes_orchestrator.instance_profiles` |  |
| `profile_rollout.failed` | `hermes_orchestrator.instance_profiles` |  |
| `profile_rollout.retried` | `hermes_orchestrator.instance_profiles` |  |
| `profile_rollout.reverted` | `hermes_orchestrator.instance_profiles` |  |
| `project.archived` | `hermes_orchestrator.project_registry` |  |
| `project.decommissioned` | `hermes_orchestrator.project_decommission` |  |
| `project.paused` | `hermes_orchestrator.project_pauses` |  |
| `project.registered` | `hermes_orchestrator.project_registry` |  |
| `project.restored` | `hermes_orchestrator.project_registry` |  |
| `project.resumed` | `hermes_orchestrator.project_pauses` |  |
| `project.start_requested` | `hermes_orchestrator.project_registry` |  |
| `project_cell.adopted_awaiting_channel` | `hermes_orchestrator.cells` |  |
| `project_cell.adopted_prior_seat` | `hermes_orchestrator.cells` |  |
| `project_cell.dead_worker_retired` | `hermes_orchestrator.cmux_surfaces` |  |
| `project_cell.decommissioned` | `hermes_orchestrator.project_decommission` |  |
| `project_cell.handoff_required` | `hermes_orchestrator.cells` |  |
| `project_cell.incumbent_retired` | `hermes_orchestrator.cells`, `hermes_orchestrator.failed_launch_reseat` |  |
| `project_cell.issue_already_completed` | `hermes_orchestrator.cells` |  |
| `project_cell.prior_seat_ambiguous` | `hermes_orchestrator.cells` |  |
| `project_cell.prior_seat_live_nonclassic` | `hermes_orchestrator.cells` |  |
| `project_cell.prior_seat_profile_conflict` | `hermes_orchestrator.cells` |  |
| `project_cell.prior_seat_unproven` | `hermes_orchestrator.cells` |  |
| `project_cell.prior_seat_unrestorable` | `hermes_orchestrator.cells` |  |
| `project_cell.readopted` | `hermes_orchestrator.cmux_surfaces` |  |
| `project_cell.retirement_pending` | `hermes_orchestrator.cells` |  |
| `project_cell.rotated` | `hermes_orchestrator.cells` |  |
| `project_cell.start_failed` | `hermes_orchestrator.cells` |  |
| `project_cell.started` | `hermes_orchestrator.cells` |  |
| `project_decommission.external_uncertain` | `hermes_orchestrator.project_decommission` |  |
| `provider.limit` | `hermes_orchestrator.cells` |  |
| `provider_session.acknowledged` | `hermes_orchestrator.provider_sessions` |  |
| `provider_session.launch_frozen` | `hermes_orchestrator.codex_merger` |  |
| `qa_origin.recorded` | `hermes_orchestrator.qa` |  |
| `reconciliation.completed` | `hermes_orchestrator.reconcile`, `hermes_orchestrator.service` |  |
| `reconciliation.deferred_completed` | `hermes_orchestrator.reconcile` | the daemon's first maintenance pass settled the startup stages left until after daemon.started (Linear, INFRA-616); findings appended to the startup run |
| `reconciliation.stage_completed` | `hermes_orchestrator.reconcile` | one startup reconciliation stage finished; payload `stage` and `seconds` (INFRA-613) |
| `reconciliation.started` | `hermes_orchestrator.reconcile`, `hermes_orchestrator.service` |  |
| `redaction_applied` | `hermes_orchestrator.remote.views` |  |
| `redaction_failure` | `hermes_orchestrator.remote.commands`, `hermes_orchestrator.remote.views` |  |
| `rehearsal.completed` | `hermes_orchestrator.rehearsal_cli` |  |
| `rehearsal.milestone_saved` | `hermes_orchestrator.rehearsal_cli` |  |
| `rehearsal.milestone_skipped` | `hermes_orchestrator.rehearsal_cli` |  |
| `rehearsal.milestones_pruned` | `hermes_orchestrator.rehearsal_cli` |  |
| `rehearsal.phase_failed` | `hermes_orchestrator.rehearsal_cli` |  |
| `rehearsal.run_abandoned` | `hermes_orchestrator.rehearsal_cli` |  |
| `rehearsal.run_failed` | `hermes_orchestrator.rehearsal_cli` |  |
| `rehearsal.run_started` | `hermes_orchestrator.rehearsal_cli` |  |
| `remote_command_claimed` | `hermes_orchestrator.remote.commands` |  |
| `remote_command_denied` | `hermes_orchestrator.remote.commands` |  |
| `remote_command_executed` | `hermes_orchestrator.remote.commands` |  |
| `remote_command_prepared` | `hermes_orchestrator.remote.commands` |  |
| `remote_command_rejected` | `hermes_orchestrator.remote.commands` |  |
| `remote_command_unresolved` | `hermes_orchestrator.remote.commands` |  |
| `residual_disposition.applied` | `hermes_orchestrator.residual_dispositions` |  |
| `residual_disposition.scope_transferred` | `hermes_orchestrator.residual_dispositions` |  |
| `resource.*` | `hermes_orchestrator.service` |  |
| `response_watchdog.inspected` | `hermes_orchestrator.response_watchdog` |  |
| `response_watchdog.switch_intended` | `hermes_orchestrator.response_watchdog` |  |
| `response_watchdog.switch_settled` | `hermes_orchestrator.response_watchdog` |  |
| `review.*` | `hermes_orchestrator.reviews` | a candidate review moved to a new state (`review.<state>`) |
| `review.administrative_attested` | `hermes_orchestrator.reviews` |  |
| `review.advance_evidence` | `hermes_orchestrator.reviews` |  |
| `review.approved` | `hermes_orchestrator.reviews` |  |
| `review.ci_escalated` | `hermes_orchestrator.reviews` |  |
| `review.ci_pending` | `hermes_orchestrator.reviews` |  |
| `review.ci_reclassified` | `hermes_orchestrator.reviews` |  |
| `review.ci_recovered` | `hermes_orchestrator.reviews` |  |
| `review.ci_settled` | `hermes_orchestrator.reviews` |  |
| `review.ci_settlement_blocked` | `hermes_orchestrator.reviews` |  |
| `review.corrections` | `hermes_orchestrator.reviews` |  |
| `review.externally_integrated` | `hermes_orchestrator.reviews` |  |
| `review.hold.created` | `hermes_orchestrator.review_holds` |  |
| `review.hold.reassessed` | `hermes_orchestrator.review_holds` |  |
| `review.hold.resumed` | `hermes_orchestrator.review_holds` |  |
| `review.pr_close_abandoned` | `hermes_orchestrator.reviews` |  |
| `review.pr_close_deferred` | `hermes_orchestrator.reviews` |  |
| `review.pr_close_retry` | `hermes_orchestrator.reviews` |  |
| `review.pr_closed` | `hermes_orchestrator.reviews` |  |
| `review.qa_rejected` | `hermes_orchestrator.graph_same_scope`, `hermes_orchestrator.reviews` |  |
| `review.reapproved` | `hermes_orchestrator.reviews` |  |
| `review.recorded` | `hermes_orchestrator.reviews` |  |
| `review.return_pending` | `hermes_orchestrator.reviews` |  |
| `review.returned` | `hermes_orchestrator.reviews` |  |
| `review.rework_reopened` | `hermes_orchestrator.reviews` |  |
| `review.scope_returned` | `hermes_orchestrator.graph_same_scope` |  |
| `review_custody.recovered` | `hermes_orchestrator.reviews` |  |
| `review_seat.relaunch_failed` | `hermes_orchestrator.review_seat_lane` |  |
| `review_seat.relaunched` | `hermes_orchestrator.review_seat_lane` |  |
| `reviewer.terminal_turn_superseded` | `hermes_orchestrator.terminal_turn_reconcile` |  |
| `reviewer_channel.administratively_restored` | `hermes_orchestrator.administrative_wake_delivery` |  |
| `reviewer_channel.adopted` | `hermes_orchestrator.codex_merger` |  |
| `reviewer_channel.retired` | `hermes_orchestrator.project_decommission` |  |
| `reviewer_fix.*` | `hermes_orchestrator.reviewer_fix` | a bounded reviewer-fix moved to a new state (`reviewer_fix.<state>`) |
| `reviewer_fix.intended` | `hermes_orchestrator.reviewer_fix` |  |
| `reviewer_seat.bound` | `hermes_orchestrator.reviewer_channel_store` |  |
| `reviewer_seat.registered` | `hermes_orchestrator.reviewer_seats` |  |
| `reviewer_seat.replacement_begun` | `hermes_orchestrator.reviewer_channel_store` |  |
| `reviewer_seat.rotated` | `hermes_orchestrator.reviewer_channel_store` |  |
| `role_drift.episode_completed` | `hermes_orchestrator.role_drift_reconcile` |  |
| `role_drift.episode_started` | `hermes_orchestrator.role_drift_reconcile` |  |
| `role_drift.episode_superseded` | `hermes_orchestrator.role_drift_reconcile` |  |
| `role_drift.start_requested` | `hermes_orchestrator.role_drift_reconcile` |  |
| `role_drift.step_completed` | `hermes_orchestrator.role_drift_reconcile` |  |
| `role_drift.waiting` | `hermes_orchestrator.role_drift_reconcile` |  |
| `runtime_activation.*` | `hermes_orchestrator.activation` |  |
| `runtime_activation.failed` | `hermes_orchestrator.activation` | a runtime activation attempt failed |
| `runtime_activation.runtimes_pruned` | `hermes_orchestrator.activation` |  |
| `seat.unmanaged_resume` | `hermes_orchestrator.unmanaged_resume` |  |
| `seat.workspace_authority_reconciled` | `hermes_orchestrator.seat_workspaces` |  |
| `seat_login.adopted` | `hermes_orchestrator.seat_login_adoption` | a manual /login in a seat was adopted as that seat's grant (INFRA-608) |
| `seat_login.observed` | `hermes_orchestrator.seat_login_adoption` | the census recorded a seat's stored-login baseline under its grant |
| `seat_package.brief_contract_delivered` | `hermes_orchestrator.seat_packages` |  |
| `seat_package.continuation_adopted` | `hermes_orchestrator.seat_packages` |  |
| `seat_packet.received` | `hermes_orchestrator.claude_seat_adapter` |  |
| `seat_packet.superseded` | `hermes_orchestrator.claude_seat_adapter` |  |
| `seat_store.seed_skipped` | `hermes_orchestrator.seat_store` |  |
| `seat_store.seeded` | `hermes_orchestrator.seat_store` |  |
| `seat_stores.config_finding` | `hermes_orchestrator.cli` |  |
| `seat_stores.seed_finding` | `hermes_orchestrator.cli` |  |
| `settlement.claimed` | `hermes_orchestrator.settlement` |  |
| `settlement.provenance_blocked` | `hermes_orchestrator.settlement` |  |
| `settlement.recorded` | `hermes_orchestrator.settlement` |  |
| `settlement.released` | `hermes_orchestrator.settlement` |  |
| `settlement.reopen_skipped` | `hermes_orchestrator.reviews` |  |
| `settlement.reopened` | `hermes_orchestrator.settlement` |  |
| `settlement.revoked` | `hermes_orchestrator.settlement` |  |
| `stall.automatic` | `hermes_orchestrator.stalls` |  |
| `stall.consultation_*` | `hermes_orchestrator.stalls` |  |
| `stall.consultation_requested` | `hermes_orchestrator.stalls` |  |
| `stall.reset_consumed` | `hermes_orchestrator.stalls` |  |
| `stall.reset_scheduled` | `hermes_orchestrator.stalls` |  |
| `stored_login.identity_changed` | `hermes_orchestrator.stored_login_drift` |  |
| `stored_login.identity_recorded` | `hermes_orchestrator.stored_login_drift` |  |
| `subagent.rejected` | `hermes_orchestrator.cells` |  |
| `subagent_packet.*` | `hermes_orchestrator.subagent_packets` | a subagent packet moved to a new state (`subagent_packet.<target_state>`) |
| `subagent_packet.accepted` | `hermes_orchestrator.subagent_packets` |  |
| `subagent_packet.adopted` | `hermes_orchestrator.subagent_packets` |  |
| `subagent_packet.boundary_violation` | `hermes_orchestrator.subagent_packets` |  |
| `subagent_packet.failed` | `hermes_orchestrator.subagent_packets` |  |
| `subagent_packet.identity_reseeded` | `hermes_orchestrator.graph_lifecycle` |  |
| `subagent_packet.planned` | `hermes_orchestrator.subagent_packets` |  |
| `subagent_packet.quarantined` | `hermes_orchestrator.subagent_packets` |  |
| `subagent_packet.rejected` | `hermes_orchestrator.subagent_packets` |  |
| `subagent_packet.released` | `hermes_orchestrator.subagent_packets` |  |
| `subagent_packet.reserved` | `hermes_orchestrator.subagent_packets` |  |
| `subagent_packet.retired` | `hermes_orchestrator.subagent_packets` |  |
| `submitted_verdict.reconciled_settled` | `hermes_orchestrator.merger_turns` |  |
| `submitted_verdict.skew_repaired` | `hermes_orchestrator.reviews` |  |
| `system.force_stop` | `hermes_orchestrator.system_winddown` |  |
| `system.force_stop_superseded` | `hermes_orchestrator.system_winddown` |  |
| `system.inspection_only` | `hermes_orchestrator.system_winddown` |  |
| `system.resume_requested` | `hermes_orchestrator.system_winddown` |  |
| `system.resumed` | `hermes_orchestrator.system_winddown` |  |
| `system.safely_off` | `hermes_orchestrator.system_winddown` |  |
| `system.wind_down_requested` | `hermes_orchestrator.system_winddown` |  |
| `task.edited` | `hermes_orchestrator.task_edits` |  |
| `task.linear_issue_linked` | `hermes_orchestrator.task_linear_sync` |  |
| `task.linear_sync_recorded` | `hermes_orchestrator.task_linear_sync` |  |
| `verification_receipt.baseline_evidence` | `hermes_orchestrator.verifier` |  |
| `verification_receipt.recorded` | `hermes_orchestrator.verifier` |  |
| `wake.completed_turn_retried` | `hermes_orchestrator.completed_turn_stall` |  |
| `wake.completed_turn_retry_attempted` | `hermes_orchestrator.completed_turn_stall` |  |
| `wake.fresh_attempt_adopted` | `hermes_orchestrator.codex_merger` |  |
| `wake.graph_blocked` | `hermes_orchestrator.codex_merger` |  |
| `wake.legacy_requeued` | `hermes_orchestrator.legacy_wake_requeue` |  |
| `wake.predecessor_ambiguous` | `hermes_orchestrator.codex_merger` |  |
| `wake.requeued_for_seat_rotation` | `hermes_orchestrator.reviewer_channel_store` |  |
| `wake.succession_recorded` | `hermes_orchestrator.review_holds` |  |
| `wake.terminal_turn_reconcile_intent` | `hermes_orchestrator.terminal_turn_reconcile` |  |
| `wake.terminal_turn_reconciled` | `hermes_orchestrator.terminal_turn_reconcile` |  |
| `wake_admission.administrative_delivered` | `hermes_orchestrator.administrative_wake_delivery` |  |
| `wake_admission.administratively_requeued` | `hermes_orchestrator.administrative_wake_delivery` |  |
| `wake_admission.committed` | `hermes_orchestrator.codex_merger` |  |
| `wake_admission.dispatched` | `hermes_orchestrator.codex_merger` |  |
| `wake_admission.pending_reconciled` | `hermes_orchestrator.pending_wake_admission` |  |
| `wake_admission.publication_refused` | `hermes_orchestrator.codex_merger` |  |
| `wake_admission.receipt_cleared` | `hermes_orchestrator.codex_merger` |  |
| `wake_delivery.advanced` | `hermes_orchestrator.merger_turns` |  |
| `wake_delivery.reconciled_complete` | `hermes_orchestrator.merger_turns`, `hermes_orchestrator.reviews` |  |
| `wake_delivery.withdrawn` | `hermes_orchestrator.candidate_withdrawal` |  |
| `work.add_requested` | `hermes_orchestrator.work_add` |  |
| `work_claim.closed` | `hermes_orchestrator.work_claims` |  |
| `work_claim.opened` | `hermes_orchestrator.work_claims` |  |
| `work_graph.binding.claims_released` | `hermes_orchestrator.graph_lifecycle` |  |
| `work_graph.binding_auto_renewed` | `hermes_orchestrator.graph_lifecycle` |  |
| `work_graph.binding_changed` | `hermes_orchestrator.graph_lifecycle` |  |
| `work_graph.cancelled_prerequisite_released` | `hermes_orchestrator.project_work_graph` |  |
| `work_graph.completion_deferred` | `hermes_orchestrator.graph_lifecycle` |  |
| `work_graph.edge_removed` | `hermes_orchestrator.project_work_graph` |  |
| `work_graph.edge_upserted` | `hermes_orchestrator.project_work_graph` |  |
| `work_graph.node_plan_edited` | `hermes_orchestrator.project_work_graph` |  |
| `work_graph.node_state` | `hermes_orchestrator.graph_lifecycle`, `hermes_orchestrator.graph_same_scope`, `hermes_orchestrator.project_work_graph` |  |
| `work_graph.node_upserted` | `hermes_orchestrator.project_work_graph` |  |
| `work_graph.reconciled` | `hermes_orchestrator.graph_lifecycle` |  |
| `work_graph.resources_transferred` | `hermes_orchestrator.graph_lifecycle` |  |
| `work_graph.scope_returned` | `hermes_orchestrator.graph_same_scope` |  |
| `worker_binding.bound` | `hermes_orchestrator.work_claims` |  |
| `worker_binding.retired` | `hermes_orchestrator.project_decommission`, `hermes_orchestrator.work_claims` |  |
| `worker_lease.expired` | `hermes_orchestrator.reconcile`, `hermes_orchestrator.service` |  |
| `worktree.checkpoint_claim_expired` | `hermes_orchestrator.worktrees` |  |
| `worktree.checkpoint_claimed` | `hermes_orchestrator.worktrees` |  |
| `worktree.checkpoint_released` | `hermes_orchestrator.worktrees` |  |
| `worktree.checkpointed` | `hermes_orchestrator.worktrees` |  |
| `worktree.cleanup_candidate` | `hermes_orchestrator.scratch_worktrees`, `hermes_orchestrator.subagent_packets` |  |
| `worktree.cleanup_claimed` | `hermes_orchestrator.worktrees` |  |
| `worktree.cleanup_deferred` | `hermes_orchestrator.cli`, `hermes_orchestrator.worktrees` |  |
| `worktree.cleanup_recovered` | `hermes_orchestrator.worktrees` |  |
| `worktree.cleanup_released` | `hermes_orchestrator.worktrees` |  |
| `worktree.cleanup_requested` | `hermes_orchestrator.worktrees` |  |
| `worktree.identity_reseeded` | `hermes_orchestrator.graph_lifecycle` |  |
| `worktree.reclaimed` | `hermes_orchestrator.worktrees` |  |
| `worktree.recovery_archived` | `hermes_orchestrator.cli`, `hermes_orchestrator.worktrees` |  |
| `worktree.registered` | `hermes_orchestrator.worktrees` |  |
| `worktree.relocated` | `hermes_orchestrator.worktree_relocation` |  |
| `worktree.relocation_abandoned` | `hermes_orchestrator.worktree_relocation` |  |
| `worktree.relocation_intended` | `hermes_orchestrator.worktree_relocation` |  |
| `worktree.remote_verified` | `hermes_orchestrator.worktrees` |  |
| `worktree.restored` | `hermes_orchestrator.lost_work` |  |
| `worktree.submitted_candidate_advanced` | `hermes_orchestrator.worktrees` |  |
| `worktree.test_artifacts_pruned` | `hermes_orchestrator.worktrees` |  |
| `worktree.tombstone_stuck` | `hermes_orchestrator.worktrees` |  |
| `worktree.untracked_reclaimed` | `hermes_orchestrator.cli` |  |
| `worktree.writer_relinquished` | `hermes_orchestrator.worktrees` |  |
| `worktree.writer_transferred` | `hermes_orchestrator.candidate_withdrawal`, `hermes_orchestrator.worktrees` |  |
