<!-- generated: python -m hermes_orchestrator.reference_docs --write -->
# State reference

Every durable table, from the migrations actually applied by `Database.open` (never a text guess): the creating migration is the file whose `CREATE TABLE` (or the earliest ancestor of a rename chain) produced it, and the writer modules are found by an AST scan of `src/hermes_orchestrator/*.py` for `INSERT` / `UPDATE` / `DELETE` inside an `.execute(...)` call's SQL string. A table with no writer listed is written only through generic migration-script replay or a dynamically built table name -- see its migration, not a writer module, for how. Regenerate with `uv run python -m hermes_orchestrator.reference_docs --write`; `--check` fails when this file is stale.

| table | creating migration | writer module(s) |
| --- | --- | --- |
| `acceptance_gates` | `0053_acceptance_gates.sql` | `hermes_orchestrator.acceptance` |
| `activation_applies` | `0044_activation_applies.sql` | `hermes_orchestrator.activation`, `hermes_orchestrator.activation_notice`, `hermes_orchestrator.post_merge` |
| `active_intervals` | `0015_context_pressure.sql` | `hermes_orchestrator.context` |
| `admitted_issues` | `0001_initial.sql` | `hermes_orchestrator.cells`, `hermes_orchestrator.followup_unwind`, `hermes_orchestrator.issue_targeting`, `hermes_orchestrator.queue` |
| `aggregate_merge_evidence` | `0112_aggregate_merge_gate.sql` | `hermes_orchestrator.merge` |
| `aggregate_merge_intents` | `0112_aggregate_merge_gate.sql` | `hermes_orchestrator.merge` |
| `aggregate_pull_requests` | `0110_stacked_candidates.sql` | `hermes_orchestrator.merge`, `hermes_orchestrator.reviews` |
| `aggregate_stack_members` | `0131_aggregate_integration_authority.sql` | `hermes_orchestrator.merge`, `hermes_orchestrator.reviews` |
| `assignment_replay_holds` | `0083_reboot_reassociation.sql` | `hermes_orchestrator.assignment_supersede`, `hermes_orchestrator.failed_launch_reseat`, `hermes_orchestrator.terminal_ownership` |
| `background_jobs` | `0136_background_jobs.sql` | `hermes_orchestrator.background_jobs` |
| `candidate_attributions` | `0067_candidate_attribution.sql` | `hermes_orchestrator.role_packages` |
| `candidate_provenance` | `0068_candidate_provenance.sql` | `hermes_orchestrator.merger_turns`, `hermes_orchestrator.role_packages` |
| `candidate_provenance_attempts` | `0107_candidate_provenance_attempts.sql` | `hermes_orchestrator.role_packages` |
| `candidate_pull_requests` | `0121_candidate_pull_requests_custody.sql` | `hermes_orchestrator.github` |
| `channel_capabilities` | `0033_channel_hub.sql` | `hermes_orchestrator.channel_hub` |
| `channel_events` | `0128_seat_packets.sql` | `hermes_orchestrator.channel_hub`, `hermes_orchestrator.claude_seat_adapter`, `hermes_orchestrator.lead_intake`, `hermes_orchestrator.lead_outbox`, `hermes_orchestrator.reviewer_channel_store` |
| `channel_hub_incarnations` | `0077_channel_reconnect_grants.sql` | `hermes_orchestrator.channel_hub` |
| `channel_reboot_reassociations` | `0085_dead_seat_reassociation.sql` | (none found) |
| `channel_reconnect_grants` | `0077_channel_reconnect_grants.sql` | (none found) |
| `channel_registrations` | `0033_channel_hub.sql` | `hermes_orchestrator.channel_hub`, `hermes_orchestrator.project_decommission` |
| `channel_trust_anchors` | `0049_channel_trust_anchors.sql` | `hermes_orchestrator.channel_trust` |
| `checkpoint_requests` | `0013_checkpoints.sql` | `hermes_orchestrator.checkpoints` |
| `checkpoint_safety` | `0013_checkpoints.sql` | `hermes_orchestrator.checkpoints` |
| `ci_merge_ledger` | `0007_ci_merge_ledger.sql` | `hermes_orchestrator.ci_window` |
| `ci_reconciliation_claims` | `0007_ci_merge_ledger.sql` | `hermes_orchestrator.ci_window` |
| `ci_repair_custody` | `0116_ci_repair_custody.sql` | `hermes_orchestrator.ci_repair_custody`, `hermes_orchestrator.merge`, `hermes_orchestrator.reviews` |
| `ci_repair_wakes` | `0081_ci_repair_wakes.sql` | `hermes_orchestrator.codex_merger` |
| `cmux_activation_intents` | `0129_review_lane_role.sql` | `hermes_orchestrator.cmux_surfaces` |
| `cmux_classic_seats` | `0028_classic_seats_and_lead_intake.sql` | `hermes_orchestrator.cmux_surfaces` |
| `cmux_surface_bindings` | `0129_review_lane_role.sql` | `hermes_orchestrator.cmux_surfaces`, `hermes_orchestrator.handoff_recovery`, `hermes_orchestrator.project_decommission` |
| `config_adoption_claims` | `0075_config_adoptions.sql` | `hermes_orchestrator.config_adoption` |
| `config_adoptions` | `0075_config_adoptions.sql` | `hermes_orchestrator.config_adoption` |
| `context_evidence` | `0015_context_pressure.sql` | `hermes_orchestrator.context` |
| `control_operations` | `0040_control_operations.sql` | `hermes_orchestrator.channel_hub`, `hermes_orchestrator.channel_trust`, `hermes_orchestrator.control_operations`, `hermes_orchestrator.intent_revision`, `hermes_orchestrator.lead_intake`, `hermes_orchestrator.merge_flow`, `hermes_orchestrator.native_intent` |
| `credential_invocation_fences` | `0127_credential_invocation_fences.sql` | `hermes_orchestrator.credential_renewal` |
| `dispatch_windows` | `0069_dispatch_windows.sql` | `hermes_orchestrator.dispatch_metrics` |
| `events` | `0001_initial.sql` | `hermes_orchestrator.db`, `hermes_orchestrator.events`, `hermes_orchestrator.github` |
| `external_effects` | `0001_initial.sql` | `hermes_orchestrator.decision_requests`, `hermes_orchestrator.linear`, `hermes_orchestrator.operator_notify`, `hermes_orchestrator.orchestrator_workspace`, `hermes_orchestrator.project_decommission`, `hermes_orchestrator.reviews`, `hermes_orchestrator.task_edits`, `hermes_orchestrator.task_linear_sync` |
| `failed_launch_reseats` | `0096_failed_launch_reseats.sql` | `hermes_orchestrator.failed_launch_reseat` |
| `fakechat_signal_ports` | `0048_fakechat_signal_ports.sql` | `hermes_orchestrator.fakechat_signal` |
| `frozen_replacement_packages` | `0090_frozen_replacement_packages.sql` | `hermes_orchestrator.launch_packages` |
| `github_merge_effect_inclusions` | `0122_merge_effect_inclusions.sql` | `hermes_orchestrator.github` |
| `github_merge_effects` | `0005_github_merge_effects.sql` | `hermes_orchestrator.github` |
| `handoff_execution_permits` | `0082_handoff_first_action.sql` | `hermes_orchestrator.cells`, `hermes_orchestrator.handoff_permits`, `hermes_orchestrator.project_decommission` |
| `handoff_requests` | `0002_handoffs.sql` | `hermes_orchestrator.handoffs` |
| `handoffs` | `0002_handoffs.sql` | `hermes_orchestrator.handoffs` |
| `journal_identity` | `0115_journal_identity.sql` | (none found) |
| `journal_prune_proofs` | `0115_journal_identity.sql` | `hermes_orchestrator.channel_retention` |
| `lead_assignments` | `0039_lead_assignments.sql` | `hermes_orchestrator.channel_hub`, `hermes_orchestrator.followup_unwind`, `hermes_orchestrator.lead_assignments`, `hermes_orchestrator.lead_intake`, `hermes_orchestrator.project_decommission` |
| `lead_child_invocations` | `0097_lead_child_invocations.sql` | `hermes_orchestrator.lead_children` |
| `lead_children` | `0114_lead_child_reserved_executions.sql` | `hermes_orchestrator.lead_children`, `hermes_orchestrator.resume_gate` |
| `lead_continuations` | `0041_lead_children_continuations.sql` | `hermes_orchestrator.lead_children` |
| `lead_corrections` | `0009_legacy_channel_upgrade.sql` | `hermes_orchestrator.lead_outbox` |
| `lead_intake_deliveries` | `0128_seat_packets.sql` | `hermes_orchestrator.channel_hub`, `hermes_orchestrator.claude_seat_adapter`, `hermes_orchestrator.lead_intake`, `hermes_orchestrator.lead_outbox` |
| `lead_restart_claims` | `0071_lead_restart_claims.sql` | `hermes_orchestrator.lead_children` |
| `lead_terminal_wakes` | `0023_lead_terminal_wakes.sql` | `hermes_orchestrator.channel_hub`, `hermes_orchestrator.decision_inbox`, `hermes_orchestrator.intent_revision`, `hermes_orchestrator.lead_intake`, `hermes_orchestrator.lead_wakes` |
| `lead_wake_repair` | `0024_lead_wake_repair_floor.sql` | `hermes_orchestrator.lead_wakes` |
| `managed_launches` | `0078_managed_launches.sql` | `hermes_orchestrator.managed_launches` |
| `managed_writer_freezes` | `0095_managed_writer_freezes.sql` | (none found) |
| `managed_writer_operations` | `0095_managed_writer_freezes.sql` | (none found) |
| `merge_settlements` | `0034_merge_settlements.sql` | `hermes_orchestrator.reviews`, `hermes_orchestrator.settlement` |
| `operator_decisions` | `0032_operator_decisions.sql` | `hermes_orchestrator.operator_decisions` |
| `playbook_versions` | `0016_stall_playbooks.sql` | `hermes_orchestrator.stalls` |
| `process_leases` | `0011_process_leases.sql` | `hermes_orchestrator.processes` |
| `profile_capacity_observations` | `0139_profile_capacity_observations_account.sql` | `hermes_orchestrator.account_switch`, `hermes_orchestrator.cells`, `hermes_orchestrator.cli`, `hermes_orchestrator.codex_accounts`, `hermes_orchestrator.usage_census` |
| `profile_duo_pins` | `0138_profile_orchestrator_replacement.sql` | `hermes_orchestrator.instance_profiles` |
| `profile_leases` | `0129_review_lane_role.sql` | `hermes_orchestrator.cells`, `hermes_orchestrator.cmux_surfaces`, `hermes_orchestrator.handoff_recovery`, `hermes_orchestrator.project_decommission`, `hermes_orchestrator.review_seat_lane` |
| `profile_noop_applies` | `0138_profile_orchestrator_replacement.sql` | `hermes_orchestrator.instance_profiles` |
| `profile_revisions` | `0134_instance_profiles.sql` | `hermes_orchestrator.instance_profiles` |
| `profile_rollouts` | `0138_profile_orchestrator_replacement.sql` | `hermes_orchestrator.instance_profiles` |
| `project_cells` | `0001_initial.sql` | `hermes_orchestrator.account_switch`, `hermes_orchestrator.cells`, `hermes_orchestrator.cmux_surfaces`, `hermes_orchestrator.handoff_recovery`, `hermes_orchestrator.lead_rotation`, `hermes_orchestrator.project_decommission` |
| `project_decommissions` | `0105_project_decommissions.sql` | `hermes_orchestrator.project_decommission` |
| `project_operations` | `0132_project_registry.sql` | `hermes_orchestrator.project_registry` |
| `project_pauses` | `0064_project_pauses.sql` | `hermes_orchestrator.project_pauses` |
| `project_registrations` | `0132_project_registry.sql` | `hermes_orchestrator.project_registry` |
| `project_teams` | `0135_project_teams_role_states.sql` | `hermes_orchestrator.project_decommission`, `hermes_orchestrator.project_teams` |
| `qa_origins` | `0008_qa_routing_reviews.sql` | `hermes_orchestrator.qa` |
| `reconciliation_runs` | `0001_initial.sql` | `hermes_orchestrator.reconcile`, `hermes_orchestrator.service` |
| `rehearsal_milestones` | `0143_rehearsal_milestones.sql` | `hermes_orchestrator.milestone_store`, `hermes_orchestrator.rehearsal_cli` |
| `rehearsal_runs` | `0143_rehearsal_milestones.sql` | `hermes_orchestrator.rehearsal_cli` |
| `remote_command_results` | `0020_remote_confirmations.sql` | `hermes_orchestrator.remote.commands` |
| `remote_pending_commands` | `0021_remote_command_claims.sql` | `hermes_orchestrator.remote.commands` |
| `residual_dispositions` | `0076_residual_dispositions.sql` | `hermes_orchestrator.residual_dispositions` |
| `resource_samples` | `0001_initial.sql` | `hermes_orchestrator.service` |
| `reviewer_channels` | `0009_legacy_channel_upgrade.sql` | `hermes_orchestrator.administrative_wake_delivery`, `hermes_orchestrator.codex_merger`, `hermes_orchestrator.project_decommission`, `hermes_orchestrator.project_teams`, `hermes_orchestrator.reviewer_channel_store`, `hermes_orchestrator.role_drift_reconcile` |
| `reviewer_fixes` | `0037_reviewer_fix_owner_lease.sql` | `hermes_orchestrator.reviewer_fix` |
| `reviews` | `0008_qa_routing_reviews.sql` | `hermes_orchestrator.graph_same_scope`, `hermes_orchestrator.merge`, `hermes_orchestrator.reviews` |
| `role_package_snapshots` | `0066_role_packages.sql` | `hermes_orchestrator.role_packages` |
| `rotation_queue` | `0089_rotation_queue.sql` | `hermes_orchestrator.cells`, `hermes_orchestrator.lead_rotation` |
| `runtime_activations` | `0042_runtime_activations.sql` | `hermes_orchestrator.activation` |
| `scheduled_resets` | `0017_scheduled_resets.sql` | `hermes_orchestrator.stalls` |
| `schema_migrations` | `0001_initial.sql` | (none found) |
| `seat_native_sessions` | `0141_seat_native_sessions.sql` | `hermes_orchestrator.seat_native_sessions` |
| `seat_package_bindings` | `0066_role_packages.sql` | `hermes_orchestrator.role_packages` |
| `seat_packets` | `0128_seat_packets.sql` | `hermes_orchestrator.claude_seat_adapter`, `hermes_orchestrator.reviewer_channel_store` |
| `seat_workspace_authorities` | `0092_seat_workspace_authorities.sql` | `hermes_orchestrator.seat_workspaces` |
| `sol_task_reconciliations` | `0087_sol_task_operations.sql` | `hermes_orchestrator.sol_task_reconcile` |
| `sol_task_retirements` | `0088_reviewer_channel_configured.sql` | `hermes_orchestrator.project_decommission`, `hermes_orchestrator.sol_task_reconcile` |
| `stall_consultations` | `0016_stall_playbooks.sql` | `hermes_orchestrator.stalls` |
| `stall_executions` | `0016_stall_playbooks.sql` | `hermes_orchestrator.stalls` |
| `subagent_packets` | `0045_subagent_packets.sql` | `hermes_orchestrator.graph_lifecycle`, `hermes_orchestrator.subagent_packets`, `hermes_orchestrator.worktree_relocation` |
| `submitted_verdicts` | `0052_submitted_verdicts.sql` | `hermes_orchestrator.merger_turns`, `hermes_orchestrator.reviews` |
| `system_operating_state` | `0100_system_operating_state.sql` | `hermes_orchestrator.system_winddown` |
| `unavailable_sol_replacements` | `0094_unavailable_sol_replacements.sql` | (none found) |
| `verification_receipts` | `0046_verification_receipts.sql` | `hermes_orchestrator.verifier` |
| `wake_deliveries` | `0004_wake_deliveries.sql` | `hermes_orchestrator.administrative_wake_delivery`, `hermes_orchestrator.candidate_withdrawal`, `hermes_orchestrator.cli`, `hermes_orchestrator.codex_merger`, `hermes_orchestrator.merger_turns`, `hermes_orchestrator.review_holds`, `hermes_orchestrator.reviews` |
| `wake_reattestations` | `0083_reboot_reassociation.sql` | (none found) |
| `work_claims` | `0062_work_claims_worker_bindings.sql` | `hermes_orchestrator.work_claims` |
| `work_edges` | `0109_work_edge_kind_identity.sql` | `hermes_orchestrator.db`, `hermes_orchestrator.graph_lifecycle`, `hermes_orchestrator.project_work_graph`, `hermes_orchestrator.subagent_packets` |
| `work_graph_repair` | `0103_graph_lifecycle.sql` | `hermes_orchestrator.events`, `hermes_orchestrator.graph_lifecycle` |
| `work_node_bindings` | `0103_graph_lifecycle.sql` | `hermes_orchestrator.graph_lifecycle`, `hermes_orchestrator.worktree_relocation` |
| `work_nodes` | `0070_project_work_graph.sql` | `hermes_orchestrator.graph_lifecycle`, `hermes_orchestrator.graph_same_scope`, `hermes_orchestrator.project_work_graph`, `hermes_orchestrator.task_linear_sync`, `hermes_orchestrator.worktree_relocation` |
| `worker_bindings` | `0062_work_claims_worker_bindings.sql` | `hermes_orchestrator.claude_seat_adapter`, `hermes_orchestrator.project_decommission`, `hermes_orchestrator.work_claims` |
| `worker_leases` | `0001_initial.sql` | `hermes_orchestrator.cells`, `hermes_orchestrator.reconcile`, `hermes_orchestrator.service` |
| `worktree_identity_reseeds` | `0124_reseed_identity_index.sql` | `hermes_orchestrator.graph_lifecycle` |
| `worktree_leases` | `0018_worktree_leases.sql` | `hermes_orchestrator.candidate_withdrawal`, `hermes_orchestrator.cli`, `hermes_orchestrator.graph_lifecycle`, `hermes_orchestrator.worktree_relocation`, `hermes_orchestrator.worktrees` |
