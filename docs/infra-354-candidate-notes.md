# INFRA-354 candidate notes: task delivery evidence and contextual recovery actions

Scope: join existing delivery evidence into a task-local disclosure with a
bounded history, link it to Linear/PRs, and put the already-supported
recovery actions on the element they affect. No new state machine,
transcript store, recovery loop or mutation path.

## 1. Inventory

### Dashboard surfaces and their data sources

| Surface | Route | Source | Live? |
| --- | --- | --- | --- |
| Operations console | `GET /console`, `/projects/{key}` | `StatusViewService` over `_ConsoleStatusSource` (`remote/serve.py`) | live |
| Jo dashboard shell | `GET /dashboard?fixture=` | `DASHBOARD_FIXTURES` (`remote/console.py`) | fixture only (INFRA-357 binds it) |
| Projection API | `GET /api/projection/snapshot`, `/changes` | `ProjectionViewService` over `DatabaseProjectionSource` (`remote/views.py`) | live, no evidence/history fields |
| Terminal dashboard | `hermes-orchestrator dashboard` | `dashboard_sources.py` providers + `dashboard_render.py` | live, terminal |
| Action flow | `/console/actions/{slug}` prepare/confirm | `ConfirmationService` (`remote/commands.py`) -> `HermesCommandService` handlers wired in `build_console_dependencies` | live |

The fixture contract already carries per-task `evidence`/`history` arrays
(`{kind, ref, label, at}` + `*_available`), but nothing live produced them.

### Evidence owners (each fact read from its own table, never derived)

| Fact | Owner (table / module) | Identity used to join |
| --- | --- | --- |
| Admission | `admitted_issues` (`queue.py`) | `issue_id` |
| Attempt | `lead_assignments` (`lead_assignments.py`) | `issue_id` -> `assignment_id`, `session_id`, `cell_id`, `package_hash`, `work_claim_id`, `worktree_lease_id` |
| Claim | `work_claims` (`work_claims.py`) | `lead_assignments.work_claim_id` / `issue_id` |
| Branch / worktree | `worktree_leases` (`worktrees.py`) | `lead_assignments.worktree_lease_id` |
| Worker role/runtime/model | `role_package_snapshots` (`role_packages.py`) | `lead_assignments.package_hash` (`role`, `binding.runtime`, `binding.model`, `binding.max_slices`) |
| Worker occupancy | `execution_occupancy.active_workers` | `project_key`, session |
| Worker seat | `project_cells`, `worker_bindings` | `cell_id` |
| Candidate sha | `candidate_provenance` (candidate submit) | `issue_id` -> `candidate_sha`, `event_id` |
| Review delivery (queued/admitted/completed) | `wake_deliveries` (`review_intake.py`, wake admission); a wake is also `completed` by a resubmission with no verdict (`cli` candidate submit), so "verdict recorded" is read from `submitted_verdicts`/`reviews` for the same `event_id` | `event_id` |
| Pull request | `candidate_pull_requests` (`pull_request_publication.py`) | `project_key` + `head_sha` = candidate sha |
| Review verdict | `reviews` (`reviews.py`) | `issue_id` -> `review_id`, `reviewed_sha`, `merge_sha` |
| Correction | `lead_corrections` | `issue_id`, `reviewed_sha` |
| Integration membership/head | `aggregate_stack_members`, `aggregate_pull_requests` | `issue_id` / `candidate_sha`, `pr_number` |
| CI | `ci_merge_ledger` (`ci_settlement.py`) | `project_key` + `candidate_sha` |
| Merge | `merge_settlements` (`reviews.py` settlement) | `issue_id` -> `settlement_id`, `merge_sha` |
| Activation | `activation_applies` row `activate:<merge_sha>` (`activation.merge_intent_state`) + `control_operations` `merge.activated:<merge_sha>` receipt (`post_merge._record_merge_activated_in`); recorded ONLY for `self_host` projects (`post_merge` checks `project.self_host`) | exact `merge_sha`; project `self_host` from settings |
| Final outcome | `control_operations` `review.settled:<review_id>` / `merge.activated:<merge_sha>` | exact dedup keys |
| History | `events` on the exact aggregate ids above | `aggregate_id IN (...)` |
| Pause / system off | `project_pauses` (`project_pauses.py`), `system_operating_state` (`system_winddown.current_system_state`) | `project_key` |
| Console action outcome | `remote_pending_commands` + `remote_command_results` | `target` (`project:<key>` / `issue:<id>`), `confirmation_id` |
| Linear link base | `publication_narrative.read_issue_base_url` | `project_key` |
| PR link | configured `github_repo` per project (same value `StatusViewService` uses) | `project_key` + `pr_number` |
| Intervention definition (INFRA-253) | `baseline_scorecard._OPERATOR_ACTORS` | event `actor` |

### Supported contextual operations (existing, via `ConfirmationService`)

| Operation | Intent | Target | Handler | Applicability precheck |
| --- | --- | --- | --- | --- |
| Pause project | `pause` | project | `ProjectPauses.pause` | not already paused |
| Resume project | `resume` | project | `ProjectPauses.resume` | paused |
| Retry issue | `retry` | issue | `QueueService.transition_if` from paused/blocked | `admitted_issues.state` in `serve._RETRYABLE_STATES` (injected as `retryable`, never copied) |
| Request checkpoint | `request_checkpoint` | project | `CheckpointRequests.request` | `serve._checkpoint_offer`: exactly one active cell, current safe boundary, no other pending request and this boundary's request not already resolved; withheld while the project is paused or the system is off |
| Replace worker | none in the console | - | `rotate-lead` / `request-rotation` / `failed-launch-reseat` CLI only; console operation belongs to INFRA-281 | always explained, never offered |
| System resume | none in the console | - | `system-resume` CLI (INFRA-330 keeps it operator-only) | explained |

### Acceptance status before this candidate

| Item | Status before | This candidate |
| --- | --- | --- |
| Task-local evidence joined from owners | missing (fixture only) | delivered: `task_evidence.read_task_evidence` + `/dashboard/tasks/{project}/{issue}` + JSON |
| Bounded history, routine collapsed | missing | delivered (last 60 exact-aggregate events; attention events listed, routine in a closed disclosure) |
| Real Linear/PR links | Linear `None` in projection; PR only on console reviews | delivered for the task page |
| Contextual actions without retyping ids | action forms require typing the target | delivered: prefilled prepare forms on the affected element; the typed confirmation phrase stays (existing safety guard) |
| Unavailable operation explained | n/a | delivered (replacement, system resume, retry/checkpoint not applicable) |
| Worker role/runtime/model/work/capacity | partial (terminal dashboard) | delivered per attempt: package role/runtime/model, session, cell, occupancy or "unavailable" |
| Attention only on failure/actionable wait/conflict/stale | missing | delivered, each with a stable fingerprint; the page announces only fingerprints this browser tab has not seen. Alert-once is per browser tab (`sessionStorage`), not durable or cross-viewer. "Last refusal" and history waits use explicit event-type allowlists (`REFUSAL_EVENT_TYPES`, `WAIT_EVENT_TYPES`) built from the live journal's types; routine `continuation.held_paused`/`held_system` are excluded |
| Interrupted/repeated action truthful | results only on the result page | delivered: per-target command list (pending / accepted-unresolved / accepted / refused / expired) plus the observed pause state |
| Pause / system off respected | console banner | delivered: retry and checkpoint withheld and explained while the project is paused or the system is off |
| Recovery visibility (stage/owner, oldest blocked age, next retry, last refusal, admission proof, final outcome, queued vs delivered vs verified) | missing | delivered from durable fields only; "none recorded" when absent |

## 2. Real trace: INFRA-510 (read-only, live db, 2026-09-23)

Every line below comes from its own table; none was inferred from another.

1. Admission: `admitted_issues` INFRA-510; event `issue.admitted` seq 185773 (06:54:20).
2. Attempt: `lead_assignments` `bafb0bd9...` session `ac4a55a8...`, cell `fcf9f909...`, profile `max-c`, kind `product_implementation`, acknowledged 12:03:38, now `superseded`; claim `90e1e74f...` `development`, closed `terminal:merged:...`; lease `807c716d...` branch `feature/infra-510`, `reclaimed`; package `7dea3047...` = role `implementer`, runtime `claude-code`, model `opus`, max_slices 6.
3. Candidate 1: `candidate_provenance` `8609258d...` event `candidate_ready-infra-510-8609258df718-...` (12:34:38); PR #454 `published` (`candidate_pull_requests`); wake `completed`, admitted 12:35:32 via `channel_receipt` after 4 attempts (`wake_admission.retry_pending` reasons `owner_unreadable`, `seat_receipt_pending`).
4. Correction: review `...8609258df718...` `superseded`; `lead_corrections` `11276617...` `codex_review`, 3 packets, acknowledged 12:43:15, `resolved` 12:51:46; rework packet `rejected` (retired).
5. Candidate 2: `1216ea35...` (12:51:46); PR #455 `published`; wake admitted 12:52:32, `completed`.
6. Review/merge: review `...1216ea35c4ac...` `merged`, `merge_sha 91f3c8ad...`, reason `proven reviewed_tree_equivalent`; `merge_settlements` `settled`.
7. CI: `ci_merge_ledger` merge `91f3c8ad...` on `main` `resolved`, reason `ci_not_configured`.
8. Activation: `activation_applies` `activate:91f3c8ad...` `intended` 12:59:39 -> `verified` 13:00:38; `control_operations` `merge.activated:91f3c8ad...` generation 219, acknowledged. Between 12:59:36 (merge) and 13:00:38 the `review.settled` receipt carried `activation.state = pending`: the merged-with-activation-pending window is real and lasted about a minute.

## 3. Leftovers (explicit follow-up, not delivered here)

- INFRA-357: bind the fixture DAG's per-task `evidence`/`history` arrays to this read model (the DAG node links to the task page today).
- INFRA-281: a console replacement operation; the worker element shows the exact CLI command instead.
- Linear link needs a project whose node deliverables name one Linear workspace (`read_issue_base_url`); otherwise "unlinked" is shown.
- A future instant exists durably only for settlement lease expiry, wake claim lease expiry (labelled "lease expires", not a retry) and worktree cleanup's next attempt (`cleanup_next_after`); other waits show "no scheduled retry or lease recorded".
- Activation for a non-self-host project reads "not applicable" and the merge is the final outcome; when the self-host setting is not wired (no settings), an absent intent reads "unavailable", never pending.
