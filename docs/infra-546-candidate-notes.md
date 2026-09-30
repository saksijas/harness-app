# INFRA-546 candidate notes

These notes follow `docs/review-contract.md`, one section per compound
command.

## work add

`hermes-orchestrator work add --title T --project P --priority N
[--after ISSUE] [--parent ISSUE] [--description D] [--key K] [--json]`

This command replaces five manual steps: create the Linear issue,
`queue-add` it, upsert the graph node, add the after/parent edges, and
`lead-instruct` the owning lead. Each step runs through the code that
already owns it. There is no second path.

| Step | Existing code reused |
| --- | --- |
| node, parent edge | `TaskEditService.create_task` |
| `--after` edge | `TaskEditService.set_dependency` |
| Linear issue | `TaskEditService.create_linear_issue` journals the effect; `TaskLinearSync` drains it (the `work-graph linear-sync` drain) |
| admission and binding | `graph_lifecycle.admit_bound_in` (the `queue-add --roadmap-node` path) |
| lead notify | `ControlOperations.enqueue_instruction`, the helper `lead-instruct` and `tell` share |

### Entry point

- The handler is `cli._work_add`. It is dispatched early, next to
  `lead-instruct`, and runs on the bare state database.
- The orchestration lives in `src/hermes_orchestrator/work_add.py`
  (`WorkAdd.run`). The CLI only composes the pieces:
  - the settings;
  - the database;
  - the Keychain-backed drain from `task_linear_sync_from_settings`, which
    is the same composition `work-graph linear-sync` uses.
- The command is on the Coordinator command card.
- **No hermes-command intent.** The neighbouring compound commands a
  Coordinator runs (`lead-instruct`, `queue-add --roadmap-node`,
  `work-graph ...`, `completion-dispose`) are CLI-only. The intents in
  `hermes_tools._ALLOWED_INTENTS` are small single-row mutations.
  `work add` makes a network call to Linear, so it follows the CLI
  pattern.

### Idempotency key and derived ids

The key is `--key`, which must match `[A-Za-z0-9_-]{1,40}`. Without
`--key`, it is `d` followed by the first 24 hex characters of the sha256
of the canonical input: project, title, priority, after, parent and
description.

Every id comes from the key:

| Id | Value |
| --- | --- |
| receipt event | `work-add:<key>` (type `work.add_requested`, carrying the input digest) |
| task-edit request ids | `wa-<key>-node`, `wa-<key>-after`, `wa-<key>-linear` |
| node id | `created_node_id("wa-<key>-node")` = `roadmap:task-<sha16>` |
| Linear effect | `linear-task:<node>:create:wa-<key>-linear` |
| admission instruction | `work-add:<key>` |
| notify dedup key | `work-add:<key>:<lead cell id>` (per live lead cell) |
| notify packet id | `uuid5(NAMESPACE_URL, "hermes-orchestrator:work-add:<key>:<lead cell id>").hex` |

### Where the key → Linear id mapping lives (searched; no new table)

I checked four existing places:

- **`external_effects`, adapter `linear`, operation `task_issue_create`.**
  This row is already the durable ledger for a Harness-created issue. Its
  `request_json` holds the UUID v4 sent as `IssueCreateInput.id`, and its
  `response_json` holds `{linear_id, identifier}` once the drain applies
  it. The drain also writes `work_nodes.issue_id` in the same
  transaction. The effect id derives from the key, so this row is the
  mapping from key to Linear id.
- **`events` receipts (`task-edit:<request_id>`).** These are the
  per-step replay guards. The `work-add:<key>` receipt is one more event
  of the same kind; it stores the input digest.
- **`admitted_issues.instruction_id`.** This is the admission's own
  idempotency key.
- **`control_operations.dedup_key` with `permanent=True`.** This makes
  the notification once-ever per key.

No new table and no migration were needed.

### State change

`work add` runs a chain of short transactions. Each one is a replayable
step of its owning service.

1. **Receipt.** `work-add:<key>` is written in one `BEGIN IMMEDIATE`
   transaction. The check and the insert share that transaction.
2. **Node.** `create_task` creates the `work_nodes` row. With `--parent`
   it also adds a `work_edges` row of kind `parent` (child → parent). It
   writes a `task.edited` receipt with actor `work-add`.
3. **`--after` edge.** `set_dependency` adds a `work_edges` row of kind
   `prerequisite` (after → node) and bumps the plan revision.
4. **Linear effect.** `create_linear_issue` adds a pending
   `external_effects` row.
5. **Drain.** The drain calls Linear `IssueCreate` with the fixed UUID
   and the task's `plan_priority` as the issue's `priority`.
   On success, one transaction sets `work_nodes.issue_id`, completes the
   effect and writes `task.linear_issue_linked`.
6. **Admission and binding.** `admit_bound_in` runs in one transaction.
   It writes the `admitted_issues` row and `issue.admitted` (with
   `requested_by: work-add`), then binds the node in `work_node_bindings`
   to `issue:<id>` with a manual completion.
7. **Notify.** If the project has a live `development` lead, the command
   records a `coordinator.instruction` `control_operations` row naming
   the issue, title, priority, node and edges. With no live lead the
   result reports `notify.status = no_live_lead` and nothing is written.
   A later replay notifies once a lead is live.

`TaskEditService` gained an `actor` parameter, which defaults to
`dashboard`. Existing callers are byte-identical. `work add` passes
`work-add` so its receipts are attributed correctly.

### Identity and revision checks

- **Input digest.** The receipt digest must match the input for the key,
  or the command refuses with `work_add_key_reused`. Each task-edit
  receipt carries its own request digest.
- **Revision chain.** `set_dependency` and `create_linear_issue` pass the
  revision returned by the previous step. On a replay those are the
  stored receipt revisions, so the chain replays exactly.
- **References.** `--after` and `--parent` must be an issue admitted in
  the project, an issue a graph node of the project carries
  (`work_nodes.issue_id` + `project_key`, resolved to that roadmap node;
  several such nodes refuse and ask for the node id), or a
  `roadmap:`/`issue:`/`packet:` node of the project. They are resolved
  read-only (`TaskEditService.resolve_reference`) before any write.
- **Binding.** The node is bound with `expected_revision=0`. An identical
  binding replays untouched. Any other binding refuses; nothing is
  silently rebound.
- **Linear routing.** The project must be in `settings.projects`, and the
  drain must route its Linear team (`KeychainTaskLinearSync.routes`).

### Replay and crash recovery

- **Identical replay.** Each step replays its own receipt. The command
  writes nothing: the state db dump is byte-identical. It makes no Linear
  call and returns the same issue and packet (`replayed: true`,
  `admission: replayed`, `notify: already_queued`). Tested.
- **Crash after Linear created the issue, before the link.** The effect
  stays pending, and the first run refuses with `work_add_linear_pending`.
  A replay drains the same effect with the same UUID. Linear refuses the
  duplicate id, the create path adopts the issue through
  `IssueIdentity`, and the command converges. Linear still holds exactly
  one issue. Tested with `lose_create_response`.
- **Crash between the link and the admission.** A replay finds the node
  already linked, skips the drain, then admits, binds and notifies.
  Tested by killing the process in `admit_bound_in`.
- **Competing admission.** If another path, such as the graph's
  auto-admission, admits the new issue in the same project first, that
  admission is kept and only the node is bound (`admission: existing`).
  Tested.
- **Competing drains.** The daemon's tick and `work add` may both drain
  the effect. `TaskLinearSync`'s per-task claim lets only one call Linear
  at a time; the other reports `busy`, and the command answers
  `work_add_linear_pending` until it converges.

### Refusals

All refusal codes are registered in `refusals.py` with a clear. Every
refusal before the receipt writes nothing.

| Code | When | Writes |
| --- | --- | --- |
| `work_add_unknown_project` | project not registered | none (tested) |
| `work_add_no_linear_team` | no Linear routing for the project | none (tested) |
| `work_add_invalid_input` | malformed title, description, priority or key | none |
| `work_add_unknown_reference` | `--after`/`--parent` not in the project's graph | none (tested) |
| `work_add_key_reused` | key used for a different input | none (tested) |
| `work_add_graph_refused` | a task-edit step refused mid-chain (`task_edit_code`), e.g. the new node was edited between runs | earlier steps stay committed |
| `work_add_linear_pending` | the Linear create has not completed | the journaled effect stays pending, and replay converges (tested) |
| `work_add_linear_rejected` | Linear rejected the create (effect `failed`) | the node stays local-only and unadmitted |
| `work_add_admission_refused` | admission or binding refused | the node and Linear link stay; nothing is admitted |

`work_add_linear_rejected` is not terminal for the key. Re-running the
same command after fixing the cause journals a fresh create for the SAME
node under `wa-<key>-linear-<N>` (N counts the node's earlier create
effects), then drains it. No second node is made. Tested.

| `work_add_replay_terminal` | a default-key (no `--key`) replay matched an issue that is `done` or `cancelled` | none (tested) |

Without `--key`, the key is a digest of the input, so the same title
typed again later would silently replay a finished issue. That replay
refuses; the clear says to re-run with an explicit `--key` to add the
work again. A non-terminal replay stays a replay. Every result carries
`issue_state`.

**Drain errors.** The drain catches per-effect transport errors itself.
`work add` suppresses only the credential errors that escape it
(Keychain missing/unreadable, `subprocess` and `OSError` from the
Keychain read, `ValueError` for an empty token); the journaled effect
stays pending and the command answers `work_add_linear_pending`. Any
other error propagates.

### Review-contract cases skipped

- **Stale input.** The command takes no caller revision or sha; it
  derives all of them from its own receipts. A concurrent edit of the new
  node mid-chain surfaces as `work_add_graph_refused` with
  `task_edit_code: stale_revision`.
- **Follow-on lifecycle transition.** The admitted issue and bound node
  are the same rows `queue-add --roadmap-node` produces, so the existing
  dispatch and settle paths apply unchanged. The graph test checks that
  the bound node is parked on its `--after` prerequisite and that the
  issue node is not separately dispatchable.

### Notes for review

- **Graph readiness.** `issue_dependency_readiness` reports the new
  issue's issue node as ready, because the prerequisite edge sits on the
  bound roadmap node that represents its execution. Dispatch is gated by
  that roadmap node, and the test asserts that through `build_graph`.
  This is existing `queue-add --roadmap-node` behaviour, not something
  `work add` changed.
- **Card budget.** The Coordinator command card was exactly at the
  40-line budget (`MAX_CARD_LINES`). It was raised to 44 for the
  `work add`, `settle`, `tell` and `seat-state` lines.
- **Shared query.** The live-lead SELECT is
  `control_operations.live_lane_cell`, used by `lead-instruct` and
  `work add`; the lane constants come from `cells`.
