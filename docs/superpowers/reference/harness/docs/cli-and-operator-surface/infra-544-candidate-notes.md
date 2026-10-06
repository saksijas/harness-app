# INFRA-544 candidate notes: refusal registry and `stuck`

## Design

This change adds one registry. It does not add a new exception hierarchy.

- `src/hermes_orchestrator/refusals.py` holds the registry:
  - `Refusal(code, meaning, clear)` is a frozen record.
  - `REFUSALS` maps each code to its `Refusal`. Each `clear` is either a runnable command, spelled through `command_names.CLI_LAUNCHER`, or a `retry after ...` text. Templates use `{issue}`, `{project}`, `{switch_id}`, `{event}` and `{pr}`. A value missing from the context stays a visible `<name>` placeholder.
  - `refusal_payload(code, **ctx)` returns `{code, meaning, clear}`, or `None` for an unregistered code.
  - `render_clear`, `code_of(error)` and `annotate(payload)` are the helpers the boundaries use.
  - `PENDING_CLEAR` maps every enumerated code that has no supported clear to a one-line reason.
- Existing typed refusals keep raising what they raised. Two gained a code:
  - `LiveDatabaseRefused` gained `code`, which is one of `live_schema_ahead`, `live_schema_differs`, `live_runtime_identity_unavailable`, `candidate_code_live_state` or `stale_runtime_copy`. The default is `live_schema_differs`.
  - `CodexRequestFailed` gained `refusal_code`. For `thread/read` -32600 it is `thread_read_archived`, `thread_read_not_loaded` or `thread_read_rejected_unknown` (see correction 85b5532d and the critic items below).
- The shared JSON boundaries only ADD keys. They never rename or drop one:
  - `cli._print(..., json_output=True)`: a payload whose `refused`, `reason_code`, `code`, `error`, `reason` or `delivery_reason` names a registered code gains `refusal: {code, meaning, clear}`. A payload that already has a `refusal` key is left untouched. Human output is unchanged.
  - `hermes-command`: a handler `ValueError`/`KeyError` that carries a registered code gains `state.refusal`. `state.reason` is kept.
  - `cli.main`: `LiveDatabaseRefused` used to escape as a traceback. It now prints one stderr JSON line, `{code, meaning, clear, detail}`. The exit status stays 1.
- `explain.py`:
  - `NextAction` and `Fence` carry an optional `code`. It is a new key in `explain --json` `next`.
  - An open switch whose newest journaled event is `account_switch.adoption_uncertain` is coded `adoption_uncertain`. Any other open switch is `account_switch_in_progress`. This costs one indexed read per OPEN switch, not per issue, so the fixed-query board test still passes.
  - The `project_pause` next command stays `None`. Its reason now ends "operator decision: resume only on operator instruction (hermes-command ... resume ...)" (correction 85b5532d packet 2).
- `hermes-orchestrator stuck [--project P] [--json]` is read-only:
  - It uses the same single `mode=ro` connection and schema-generation refusal as `board`, and the same `build_board`/`derive_next`.
  - It lists every `blocked` board entry, plus every project fence that no blocked issue's command already names.
  - Each item has `code`, `reason`, `meaning`, and `clear`: `derive_next`'s own command, else the registry's. When no supported clear exists, `clear` is `None` and `clear_pending` gives the `PENDING_CLEAR` reason.

## Registry size

- `REFUSALS` has 43 codes after the critic items below (35 before them): 20, plus `admission_parked`, `thread_read_archived` and `thread_read_not_loaded` from correction 85b5532d, plus 12 from the lead decision below (`development_without_claim`, `review_without_wake`, `not_in_work_graph`, and the nine `issue-requeue` refusal codes). The registered 2026-09-24 cases are `undispositioned_residuals` and its three disposition siblings (`follow_up_required`, `evidence_required`, `decider_required`), `adoption_uncertain`, and `account_switch_in_progress`.
- Also registered:
  - the other account-switch fences: `switch_in_progress`, `rollback_pending`, `rollback_restore_failed`, `superseded_by_hand_back`, `credential_write_pending`;
  - the five live-database guards;
  - `correction_binding_required`;
  - `seat_runtime_thread_unavailable`;
  - `settlement_failed_after_merge`;
  - `project_paused`.
- `tests/test_refusals.py` checks each registered clear. It either starts with `retry after ` or parses against the real argparse: `cli._parser()`, or `account_switch._build_arg_parser()` for account-switch. The hermes-command JSON is also validated through `_COMMAND_ADAPTER`.

## PENDING_CLEAR (444 codes after the critic items)

The enumeration collects codes from four sources:

- the first positional argument and the `code`/`reason_code`/`reason` keywords of every `*Refused`/`*Refusal`/`*refuse(d)` call, whether a string literal or a module string constant;
- every non-success `HermesCommandResult` code;
- every `NextAction`/`Fence` code;
- an explicit list of 14 codes that arrive through variables (seven before, plus the seven `issue-requeue` predicate codes raised from its check table).

The enumeration finds 487 codes. Of these, 43 are registered and 444 are pending (7 with a specific reason, 437 unaudited). Every pending reason ends `(audit: INFRA-561)`, from `refusals.PENDING_CLEAR_AUDIT_ISSUE`. The test fails on any code that is in neither map, in both maps, or pending but no longer enumerated.

- 7 codes have a specific reason (the `hermes-command` codes). `review_blocked` and `unknown_admission_state` had one until the critic items registered them.
  - The seven hermes-command result codes (`admission_denied`, `intent_not_allowed`, `intent_unavailable`, `invalid_command`, `issue_not_found`, `operator_instruction_required`, `qa_routing_unavailable`) are caller or config errors.
- 437 codes share the reason "enumerated but no single supported clearing command is audited yet". No clearing command was invented for any of them. Each one is a candidate to promote into `REFUSALS` in a later slice, once its clear has been checked by hand.

## Follow-ups: hand repairs that are out of scope here

- No stuck-derived code is pending any more (`test_no_stuck_derived_code_stays_pending`).

## Correction 85b5532d (review of d1421d65)

### (a) Searches for an existing clear

I read each named candidate at its entry point:

- **`work-graph reconcile` (tick) and its repair pass**: they reconcile graph nodes to admissions. None moves an admission out of `in_development`, and none writes a wake.
- **`reconcile`**: reconciles leases and cells. It leaves admission state alone.
- **INFRA-408 cap/parked self-heal** (`terminal_ownership`, `residual_completion`, `graph_lifecycle`): this heals graph-parked nodes and terminal ownership. It does not touch `admitted_issues.state` for a blocked/paused or unclaimed row.
- **Queue/admission return paths**:
  - `hermes-command retry` (`remote/serve._retry_handler`, via `QueueService`): moves `blocked`/`paused` to `queued`, and refuses anything else with `retry_not_applicable`. **It clears `admission_parked`.**
  - `target-issue` refuses `in_development` except for a same-scope repair.
  - Activation CASes only from `queued`/`blocked` (`cells._RUNNABLE_ISSUE_STATES`).
  - `unwind-harness-followup` is harness-lane only and needs a live PRODUCT_IMPLEMENTATION assignment.
  - `rework-lease-reconcile` returns a lease, not an admission.
- **Wake re-arm** (`wake-legacy-requeue`, `wake-pending-reconcile`, the `hermes-command retry` redelivery branch): these redeliver pending or stalled wakes only. `wake_deliveries_candidate_unique` (project, status, candidate_sha) plus codex_merger's check of both status spellings means a completed or rejected wake cannot be re-armed for the same sha. **None clears `review_without_wake`.**
- **Candidate re-submit** (`candidate submit ISSUE --correction ID`): this is the supported path when an `in_development` issue has an unresolved correction but no claim. That is the live 1ALL-3624/1ALL-3628 shape: a qa_rejected review led to an acknowledged correction and a planned rework packet. **It clears the corrected `development_without_claim` case.**

Result:

- **`admission_parked`**: registered. The clear is `hermes-command --json '{"intent": "retry", "issue_id": ISSUE}'`, marked operator-only. The live case, 1ALL-3438, was parked by a Coordinator decision (a hand-written `issue.coordinator_state_set`), so an agent must not undo it.
- **`development_without_claim`**: `derive_next` no longer reports an unclaimed `in_development` issue WITH an unresolved correction as blocked. It gives stage `claimed` and `candidate submit ISSUE --correction ID`, which is the same logic a claimed rework already used. A true orphan (no claim, no correction) stays pending.
- **`review_without_wake`**: stays pending.

I reported a STOP on the two remaining clears. The Coordinator's lead decision resolved both (see "Lead decision on the STOP items" below).

### (b) thread/read -32600 split

`CodexRequestFailed.refusal_code` now splits the error by the only observable signal, its message:

- **`is archived`** (the predicate codex_merger's `_is_archived_thread_error` recovers on) maps to `thread_read_archived`. The clear is a retry after the owning channel's thread/resume unarchives the thread.
- **Anything else** maps to `thread_read_not_loaded`. The clear is a retry after the owning desktop or App Server loads the thread.
- **The seat-runtime case** is not visible in the error. It stays typed `seat_runtime_thread_unavailable` from the channel binding.

`codex_thread_read_rejected` is gone.

### (c) Audit issue and ratchet

- Every `PENDING_CLEAR` reason names `PENDING_CLEAR_AUDIT_ISSUE = "INFRA-561"`, the Coordinator's P2 sub-issue of INFRA-544 that works the allowlist down, highest-traffic first.
- Ratchet split (Coordinator 2026-09-25): INFRA-544 lands the contract, `stuck` and a shrink-only allowlist. `test_pending_clear_only_shrinks` compares `PENDING_CLEAR` with `tests/fixtures/refusal_pending_baseline.txt` (444 codes today) and fails on any code not in the baseline, so a new refusal code must ship with a registered clear. INFRA-561 deletes baseline lines as it registers clears. The Coordinator is proceeding on this split; the operator's confirmation is pending and the Coordinator will report a change.
- No 2026-09-24 case is pending. After the lead decision, the stuck-derived codes that remain pending are `review_blocked` and `unknown_admission_state`.

### Packet 2: operator-only clears

The chosen option is: the next command is `None`, and the clear is marked and rendered as operator-only.

- `Refusal.operator_action` (`"resume"` or `"retry"`) marks `project_paused` and `admission_parked`.
- `derive_next` returns command `None` for both. Its reason ends "operator decision: <action> only on operator instruction (<command>)".
- In `stuck`, `clear` is `None`, `operator_only` is true, and `operator_clear` holds the command. The text form renders "clear: operator decision only; on operator instruction: <command>".
- `refusal_payload` adds `operator_only: true`.
- `test_every_registered_clear_parses_or_is_a_retry` still parses both commands.

## Lead decision on the STOP items

### 1. `review_without_wake`: cleared by an existing path, no new command

`test_review_without_wake_clears_by_a_new_commit_and_candidate_submit` runs the real `CodexQueueDelivery` over `make_merger(state.db)` on a bound candidate lane:

1. `candidate submit` publishes a CANDIDATE_READY wake.
2. The test forces that wake to `completed` and the admission to `review`, with no live verdict. `stuck` then lists `review_without_wake` with the registered clear.
3. A resubmit of the SAME sha is still stuck: `wake_deliveries_candidate_unique` holds.
4. A new commit, pushed to the lease branch, then `candidate submit ISSUE`, publishes a fresh wake. The issue leaves `stuck`, and `explain` reports `in_review`.

The registered clear is the retry "retry after pushing a new commit to the issue's lease branch (the same sha cannot re-arm), then run `hermes-orchestrator candidate submit {issue}`". `derive_next` keeps command `None` (a bare submit of the same sha would not clear it) and its reason carries that text.

### 2. `development_without_claim` (orphan): `issue-requeue`

`hermes-orchestrator issue-requeue --project P --issue X [--json]` (`src/hermes_orchestrator/issue_requeue.py`) is the registered clear, and it is agent-runnable, not operator-only. `derive_next` prints it for an unclaimed `in_development` issue with no unresolved correction.

Per-operation review contract:

- **Precondition, proven under the write lock.** Everything runs in ONE `Database.transaction()` (`BEGIN IMMEDIATE`). The admission row must exist for the project (`issue_not_found`) and be `in_development` (`issue_not_in_development`). Nothing may hold the issue. Each check uses the same durable query the worktree custodian keeps a checkout for (`worktrees.OBLIGATION_QUERIES`) where one exists, in this order:
  - `live_claim`: an active work claim;
  - `live_lease`: a worktree lease in `LIVE_LEASE_STATES` (active, checkpointed, reclaiming), whose writer may still act;
  - `live_assignment`: a lead assignment that is published (unacknowledged) or acknowledged;
  - `live_packet`: a subagent packet that is planned, reserved or returned;
  - `live_child`: a reserved or started child execution;
  - `unresolved_correction`: routes to `candidate submit --correction` instead;
  - `candidate_wake_pending`: a submitted candidate is still awaiting review.
- **Refusal.** A refusal raises `IssueRequeueRefused(reason)` before any write, and the transaction rolls back. The CLI prints the typed code (with `--json`, `{"refused": code, ...}` plus the registry's `refusal` key) and exits 1. Every refusal code is registered with its clear.
- **Effect.** One compare-and-set, `UPDATE admitted_issues SET state='queued' ... WHERE state='in_development'`. A rowcount other than 1 raises `issue_state_changed`. `priority`, `instruction_id` and `dependency_ready` are untouched. One `issue.transitioned` event is appended (actor `issue-requeue`; payload `from`/`to`/`reason`), in the shape `QueueService` writes.
- **Replay.** On an issue already `queued` it returns `changed: false` and writes nothing.
- **Competition.** Two writers serialize on `BEGIN IMMEDIATE`. The second sees `queued` and is a no-op, so exactly one writer changes the row and exactly one event exists.
- **Never touches.** It closes no claim, supersedes no assignment, releases no lease, and makes no Linear or GitHub call.

Tests (`tests/test_refusals.py`, all through `cli.main`):

- success: runs the clear `stuck` prints, checks the row is `queued` with its priority and instruction kept, checks the one event, and checks the issue left `stuck`;
- replay: a no-op;
- zero-write refusal (row, its `updated_at`, and every event count unchanged) on a live lease, a live assignment, a live packet, an unresolved correction, and a live claim;
- `issue_not_in_development`;
- two threads on two connections behind a barrier: `[False, True]` changed, one event.

### 3. `review_blocked`, `not_in_work_graph`, `unknown_admission_state`

What I searched, and the result for each:

- **`review_blocked`: stays pending, now explained.**
  - Searched: every `blocked` write in `reviews.py` (`_transition(record, "blocked", ...)` for `MergeRefused`, `MergeBlocked` and the implementer-provenance blocker), `_LANDED_REOPEN_STATES`, `reopen_refused_merge` (the only `blocked` → `approved` CAS), its sole caller (`merge-settle --review`, `cli.py`), and `review-hold`, `review-resume`, `review-reassess` and `review-hold-revision`.
  - Result: a `merge_refused` park is cleared only by `merge-settle --review`. That command performs the merge, and `derive_next` deliberately never hands it to an agent (the Merger is the sole merge authority). Any other `MergeBlocked` reason (draft, head moved, not cleanly mergeable, base or branch or repository mismatch, raised in `github.py`) is cleared by fixing the pull request, and no single command does that. An implementer-provenance block (`implementer_provenance_blocker`) needs provenance evidence, again with no single command. `merge-reconcile --resolve` reopens a `blocked` review (`_LANDED_REOPEN_STATES`) only when the merge actually landed, and explain already routes that shape through its settlement codes (`settlement_failed_after_merge`). `review_holds.py` and the review-hold family act on holds, not on a `blocked` review.
- **`not_in_work_graph`: registered as a retry.**
  - Searched: `project_work_graph.build_graph`, `scheduler.graph_snapshot`, `work-graph import` and `upsert-node`, and explain's fact collection.
  - Result: `build_graph` derives an `issue` node for EVERY `admitted_issues` row of the project, whatever its state (an unknown state maps to a `blocked` node). Explain reads admissions from the same project on the same `mode=ro` connection, but in a separate statement after `graph_snapshot` releases its savepoint. So a queued admission without a node only shows when an admission lands between the two reads. The clear is "retry after re-reading the issue with `hermes-orchestrator explain issue {issue}`". `test_every_admitted_issue_derives_a_graph_node` proves a node exists for every `IssueState` value. `upsert-node` creates roadmap nodes, not issue nodes, so it is not the clear.
- **`unknown_admission_state`: stays pending, now explained.**
  - Searched: `domain.IssueState`, and every admission branch of `derive_next`.
  - Result: every `IssueState` value (queued, in_development, review, qa, post_merge_acceptance, done, paused, blocked) has its own branch, and `admitted_issues.state` has no CHECK constraint. Only a row written outside `QueueService` reaches this code, and it needs a read of the row before any clear can be named.

## Review contract

- `stuck`, `explain` and `board` open the database once with `mode=ro` and write nothing. `test_stuck_never_writes` compares every table's row count and the sha256 of every `state.db*` file before and after `stuck`, `stuck --json` and `stuck --project`.
- The registry is pure data.
- The boundary adoption changes output shape only, by adding keys. `test_annotate_adds_a_refusal_key_only` and the hermes-command test check this.
- Wording changed in one place only: the `Database.open` live guard (`live_schema_ahead`/`live_schema_differs`). The guard runs before any statement and still writes nothing. The new text adds "(no operator action is needed while it is)" and the concrete `hermes-orchestrator runtime-activate --apply`. The phrases the existing tests assert are kept.

## Live check (read-only)

The live `state.db` is at schema 135, which equals this checkout's bundled max, so `stuck` did not refuse. The run used the worktree venv with `--state-dir ~/.local/share/hermes-orchestrator` over `mode=ro`. On 2026-09-24 it listed:

- `agent-orchestration INFRA-469 [settlement_failed_after_merge]`, clear `merge-reconcile --project agent-orchestration --issue INFRA-469 --event fable_ready-infra-469-e53617b9ab8c-20260923T055507 --pr 430 --resolve`
- `pr2-reboot 1ALL-3624`, `1ALL-3628 [development_without_claim]`, no supported clear
- `pr2-reboot 1ALL-3438 [admission_parked]`, no supported clear

No open account switch or undispositioned residual was live at that moment.

## Critic items on e13f71bb

1. **`review_blocked` is a Merger-only operator clear.** `Refusal` gained `decider` (default `operator`). The clear is `merge-settle --project {project} --review {review}` with `operator_action="merge-settle"` and `decider="Merger"`. `derive_next` puts "Merger decision: <command> is Merger-only" in its reason with the real review id and keeps `command` None. `stuck` renders it like `project_paused`: "clear: Merger decision only; on Merger instruction: <command>". `NextAction.review_id` carries the id to `stuck_items`. **`unknown_admission_state`** is a retry: "re-reading the row with `explain issue {issue}`". Neither is in `PENDING_CLEAR`. The stuck-codes test now covers every code `derive_next`/`stuck` can emit: every enumerated code with an `explain.py` site, plus `SWITCH_OPEN`, `SWITCH_ADOPTION_UNCERTAIN` and the `unknown_admission_state` fallback.
2. **Lease rule.** `issue-requeue` refuses `requeue_live_lease` only on a `reclaiming` lease, and `requeue_process_active` on an active or stopping `process_leases` row whose cwd is inside a non-reclaimed lease path. Active and checkpointed leases are allowed because target-issue reattaches them (`ATTACHABLE_LEASE_STATES`, issue_targeting.py:1586-1640). `test_issue_requeue_then_target_issue_reuses_the_lease` (test_cli.py) orphans a targeted issue, requeues it, and shows the next target-issue returns the same lease id with one lease row.
3. **Custodian obligations.** The check order is:
   1. claim;
   2. reclaiming lease;
   3. process in the checkout;
   4. assignment (on the newest lease id);
   5. child;
   6. packet;
   7. correction;
   8. candidate wake;
   9. `review_open`;
   10. `work_node_active`;
   11. per lease branch, `ci_repair_wake` and `ci_repair_custody`.

   The child is checked before the packet because a live child always runs a nonterminal packet. Every check except the lease, process, packet and correction checks reuses `worktrees.OBLIGATION_QUERIES`. Each has a zero-write refusal test.
4. **Correction scoping.** When a lease exists, the correction check is scoped to the newest lease's branch, the same as `_branch_corrections`. A correction on another branch does not block the requeue (tested).
5. **Effect through `QueueService`.** The hand-rolled UPDATE and event are replaced by `QueueService.transition_if_in(connection, issue, QUEUED, from_states={IN_DEVELOPMENT}, actor="issue-requeue", reason=...)` inside the same transaction. Any outcome other than `ACCEPTED_CHANGED` raises `requeue_issue_state_changed`. The event id is the newest `issue.transitioned` event for the issue.
6. **`requeue_*` prefix.** All 14 requeue codes are prefixed so they don't collide with followup_unwind's `live_lease`, `issue_state_changed` and `issue_not_in_development`. Those two unprefixed codes went back to the unaudited pending set. The requeue codes are:
   - `requeue_live_claim`, `requeue_live_lease`, `requeue_process_active`, `requeue_live_assignment`, `requeue_live_packet`, `requeue_live_child`;
   - `requeue_unresolved_correction`, `requeue_candidate_wake_pending`, `requeue_review_open`, `requeue_work_node_active`;
   - `requeue_ci_repair_wake`, `requeue_ci_repair_custody`, `requeue_issue_not_in_development`, `requeue_issue_state_changed`.
7. **thread/read -32600, three ways.**
   - Case-sensitive "is archived" maps to `thread_read_archived` (unchanged).
   - Case-insensitive "not loaded" or "not found" maps to `thread_read_not_loaded`.
   - `None`, an empty message or anything unmatched maps to `thread_read_rejected_unknown`, a retry after inspecting the thread's owner with its channel binding and the lead's Codex thread tools, and `explain issue`.
8. **`review_without_wake`** now says an empty commit is fine and that intake needs exactly one open pull request.
9. **Audit id.** `test_the_audit_issue_is_a_real_issue_id` asserts `^[A-Z]+-\d+$` and now passes with `INFRA-561`.

The lead-decision contract above still describes the precondition and the replay and competition behaviour. Its code names and its "Effect" line are superseded by items 2, 3, 5 and 6.
