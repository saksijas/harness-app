# INFRA-245: continuously refill Fable issue capacity

Smallest observed-defect fix plus the work-context enforcement the issue
asks for. Five bounded Sonnet packets on disjoint files; the lead owns
the `cli._dispatch_idle_lead` change and integration.

## Observed delivery failure (re-signal once at the idle boundary)

`channel_hub.ChannelHub.fallback_stalled_channel_events` is the one
existing re-signal path (INFRA-238). It asks `lead_wakes.seat_is_idle`
about the seat, and that predicate fails closed on ANY still-`published`
`lead_assignments` row. For a `HERMES_ASSIGNMENT_READY` event the stuck
row is the candidate's own assignment, so the fallback could never fire
for exactly the case it exists to catch.

Fix (packet 1): `seat_is_idle(..., exclude_assignment_id=)` mirrors the
existing `exclude_channel_event_id`; the hub passes the candidate's
`packet_id` when the kind is `HERMES_ASSIGNMENT_READY`. Every OTHER
published assignment still fails the seat closed. The one-shot durable
claim, the `ManualIntakeSignal` grammar, and the idempotent assignment
row are unchanged, so the same assignment is re-signalled at most once
and never duplicated.

## Lane refill up to the cap at the Stop boundary

`cli._dispatch_idle_lead` still used the pre-INFRA-219 "any occupying
issue refuses" shape while its own docstring and the activation
transaction already bound dispatch by
`cells.development_lane_saturated` (`MAX_DEVELOPMENT_ISSUE_LANES = 6`).
The lead replaced the pre-check with that shared predicate; packet 2
adds the regression (`review` still occupies a lane; six refuse a
seventh). Dependency order, overlap risk, memory pressure, and profile
capacity keep flowing through `list_ranked`, `dependency_ready`,
`admission_priority_ceiling`, and the activation guard.

## Work context

`hermes-orchestrator work-context --session S` (`work_context.py`) is
the one supported read of a managed lead's own binding, live
assignments, capacity, and pending corrections: one compact JSON
document with the session's assignments (published and acknowledged),
each issue's worktree lease, dependency readiness, lane capacity
(occupying, headroom, cap), and pending corrections.

The command fails closed on identity: it resolves the invoking seat
directly from cwd/workspace/surface evidence via
`lead_children.bound_session_at`, independently of anything the caller
supplies. If that resolution fails, the request is refused outright. If
it succeeds, a supplied (or canonicalized) `--session` that names any
session other than the resolved seat is also refused -- a caller can
never retrieve another live seat's context merely by naming its valid
session UUID. There is no general shell-command parser and no
enforcement of what a session may otherwise do; `work-context` is a
read, not a gate.

## Backlog (not in this candidate)

- The PR2 seat `bdbd1b97` journaled no `lead_turn.stopped` after its
  rotation to max-d; hook ownership on rotated seats needs its own
  issue.
