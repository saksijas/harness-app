# INFRA-571 candidate notes: the Coordinator as a managed seat

Outcome asked for: the Coordinator runs as a harness-managed seat with the
Coordinator contract and command card (INFRA-545), the context cap
`CLAUDE_CODE_AUTO_COMPACT_WINDOW` (INFRA-436/553), and boundary restart
with its handoff file as the progress log (INFRA-553).

## Read this first: nothing changes live on merge

- **Acceptance is proven on a fixture topology only.** Every test drives
  the daemon's own composition (`open_runtime` ->
  `OrchestratorWorkspaceOwner`) over a test `roles.yaml` whose
  orchestrator template says `runtime: claude-code`, with a fake cmux port
  that runs the real `validate_respawn_command` and a `ps`-shaped process
  table. Nothing real was launched.
- **The shipped and live `config/roles.yaml` still say `runtime: hermes`.**
  This candidate does not flip them; it only adds a comment pointing at
  the runbook. `coordinator_context_ceiling` stays `false` by default.
- **After merge, the live Coordinator is unchanged** until an operator
  runs the flip below. On a hermes Coordinator, the one visible effect is
  that a `request_coordinator_restart` is discarded
  (`reason: runtime_not_claude_code`); the new first message (it names the
  progress log) applies only to claude-code launches.
- No new config keys, no new refusal codes, no migration.

## Operator flip (exact steps)

Full text: `docs/operations/role-runtime-switch.md`, "Flip the live
Coordinator to Claude Code" and "Managed Coordinator seat".

1. In `config/roles.yaml`, orchestrator template only: `runtime:
   claude-code`, `model: <claude model>`, add `profile: <exact
   config/profiles.yaml alias>` and `unattended: true`. Leave
   `role_package`, `wake_route` and `workspace:` unchanged. Run
   `hermes-orchestrator roles validate --json`.
2. In `config/policies.yaml`, add `coordinator_context_ceiling: true`
   (the cap is `lead_context_ceiling_tokens`, default 200000).
3. `hermes-orchestrator roles status --json`: the orchestrator row shows
   `binding_drift`; note `observed.generation` as N.
4. Stop the daemon (adopt-binding needs the workspace fence).
5. `hermes-orchestrator orchestrator-workspace adopt-binding
   --expected-generation <N> --json` -> `"outcome": "rebuilt"`,
   generation N+1, `launch_package.runtime: "claude-code"`.
6. Start the daemon; `roles status` shows the orchestrator `adopted` at
   N+1.

Rollback: revert step 1's edit and repeat steps 3-6 (N+1 -> N+2); set
`coordinator_context_ceiling: false` to drop the cap.

## What ships

- **Card.** Unchanged mechanism: the role package's `instructions.md`
  (from `prompts/claude-coordinator.md`, opening with `## Command card:
  Coordinator`) goes in via `--append-system-prompt-file`. The card gains
  `request_coordinator_restart` (card budget 44 -> 45 lines) and a
  "Progress log and boundary restarts" section.
- **Cap.** Unchanged mechanism (INFRA-553): pane env plus an `env` prefix
  on every respawn.
- **Progress log.** Every claude-code launch's first message names
  `<state_dir>/handoffs/coordinator.md`. If the state path does not fit
  the first-message grammar, it falls back to the old fixed message
  instead of refusing `coordinator_kickoff_invalid`.
- **Boundary restart**, `coordinator_restart.py`:
  1. The Coordinator runs `hermes-command
     {"intent":"request_coordinator_restart"}`. This journals
     `coordinator.restart_requested` (aggregate
     `coordinator_seat/coordinator`; `request_id` = event id). Only one
     request is pending at a time; requesting again returns it.
  2. The Coordinator rewrites the progress log.
  3. The daemon's tick (`_adopt`) checks for the proven claude-code pane,
     a pending request, and a log mtime >= `requested_at`. It then
     respawns in place and, **only after the respawn succeeds**, journals
     `coordinator.boundary_restarted` {request_id, binding_id, generation,
     surface_uuid} as a compare-and-swap on that exact request.
  4. Replay is safe: the request is settled, so later ticks adopt.
- **Discards** journal `coordinator.restart_request_discarded` with a
  reason: `cancelled` (`cancel: true`), `crash_respawn`,
  `workspace_created` (cleared before `_create`'s recovered-pair branch
  as well as fresh creates), `runtime_not_claude_code`.

## Why the events journal, not a new table or control_operations

The existing-mechanism search:

- **`context.py` rotation engine** (`ContextMonitor`) and
  **`lead_restart.py` / `lead_rotation.py`**: these restart Builder
  seats keyed by project cell, `managed_launches` and `handoff_requests`.
  The Coordinator has no project cell, no `managed_launches` row and a
  non-UUID session name (INFRA-436 deduction 1), so none of them can
  address it.
- **`control_operations`**: a lead-channel receipt that is published,
  woken and acknowledged per (project, cell, session). It is the wrong
  direction (daemon -> lead). A Coordinator -> daemon request would need
  fake cell and session values and would wake a channel nobody consumes.
- **hermes-command intents**: this is the sanctioned seat -> harness
  channel, so the request uses one (`request_coordinator_restart`, beside
  `request_checkpoint` / `request_cleanup`).
- **Durable store**: `request_checkpoint` writes a cell-keyed
  `handoff_requests` row. A new table would need a migration, and a
  checkout's schema must match the live one to activate. The append-only
  `events` journal is already where this lifecycle's own durable facts
  go (`cmux_binding.*` events), and the request lifecycle is
  a pure fold over one aggregate, so it needs no schema change.

## Children: a documented gap

`lead_children` cannot see the Coordinator's children. `child_started`
drops any SubagentStart from a session not bound to an active project
cell (INFRA-204), and the Coordinator is bound to none. So the restart
is not held while children run. The card makes "no child you launched is
still running" the Coordinator's own precondition, and says a restart
kills them. Closing this means binding the Coordinator's Claude session
into the child ledger (follow-up).

## Other caveats

- **Crash window.** If the daemon dies after a successful respawn but
  before the `boundary_restarted` commit, the next tick restarts once
  more: the request is still pending and the log is still fresh. This is
  at-least-once, bounded by one extra restart, and the new session
  resumes from the same log. The alternative (settle before respawn) is
  at-most-once, but it loses the request when a respawn fails, which the
  critique rejected.
- **The Coordinator alone decides when it is at a boundary.** There is
  no automatic context-size trigger (INFRA-553 follow-up).
- **The respawn is in place.** Anything mid-turn is cut off; the card
  orders "request, rewrite log, end turn".
- **Freshness uses the log's mtime** against the request's journal
  time, both on the same host.
