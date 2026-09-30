# INFRA-322: finalize merged issue ownership without manual completion cleanup

## The defect

After a Review is `merged` and its merge settlement `settled`,
`ReviewService._project_after_merge` ran the completion barrier
(`CompletionBarrier.check_in`) BEFORE anything retired the merged issue's own
live `lead_assignments` row and active `work_claims` row. The barrier counted
that routine, issue-owned ownership as blocking residuals, journaled
`completion.scope_required`, and left `admitted_issues.state = 'review'`
forever -- until an operator ran `completion-dispose`, `queue-complete`, or
`reconcile --linear`. Because every issue's assignment shares the one lead
session, `residual_completion._observe_children` also attributed every
started child of the lead to every merged issue. The stale projections then
held issue-lane occupancy and stale dependency readiness (six-lane cap full,
`dependency_ready=false` for successors), so this was a throughput invariant,
not presentation.

## The repair: one canonical terminal ownership finalizer

`terminal_ownership.settle_issue_ownership_in(connection, ...)` is a pure
library composed INTO the caller's own transaction, immediately before every
authoritative Done compare-and-swap:

1. Proves terminal truth on that connection, exactly and unambiguously
   (Sol correction 508046b3 C01): the exact Review is `merged` with a merge
   SHA, and its settlement (`settlement_id = review_id`) is `settled`, bound
   to the same project and issue, records the review's `reviewed_sha` as its
   `candidate_sha`, and carries a NON-EMPTY `merge_sha` equal to the review's.
   No settled settlement at all is a harmless absence (`no_settled_merge`:
   nothing retired, nothing blocked). A settled settlement that contradicts
   the review (NULL, empty, or different merge SHA; different project,
   issue, or candidate) is `contradictory_settlement:<id>`: a fail-closed
   hold that blocks Done and records the marker, so recovery never projects
   Done over incoherent evidence.
2. Preserves genuine same-issue obligations, failing closed with zero writes:
   a pending acceptance gate, any other nonterminal Review for the issue, a
   pending correction, a nonterminal delegation packet, a started child whose
   session holds a nonterminal packet for THIS issue, a running or blocked
   work node, and (in legacy mode) an active claim.
3. Otherwise retires, by compare-and-set, exactly this issue's ownership:
   closes its active work claims (`terminal:merged:<review>`), retires its
   published/acknowledged assignment packets
   (`LeadAssignments.retire_terminal_in`, state `superseded`, journaled
   `assignment.retired_terminal`), releases their unreleased replay holds
   WITHOUT a successor packet, and journals one `ownership.terminal_settled`.
   A replay finds nothing left and reports `already_settled` with no writes.

Composition points in `reviews.py` (`_settle_ownership_before_done_in`):

- `_completion_pre_check` -- the fresh merge path and every replay of
  `_project_after_merge` (hold convergence, external-merge reconciliation).
- `_reconstruct_missing_after_merge_intents` -- the lost-intent recovery.
- `reconcile_acceptance` -- a satisfied acceptance gate's completion (its
  own acceptance assignment is issue-owned ownership too), with and without a
  wired barrier.

The finalizer acts only on a PROVEN settled merge. Without that proof
(`no_settled_merge`) it neither retires nor blocks: the Done path proceeds to
the completion barrier exactly as before this repair, which matters for an
operator-satisfied acceptance gate whose settlement row is not recorded as
settled. Any other held reason is a genuine same-issue obligation. A held
finalizer records the same durable `completion_held` marker a barrier
hold does, with reason `ownership_held:<code>`, so the existing
hold-convergence pass re-drives the exact review later. Only AFTER ownership
is retired does the completion barrier run, so `scope_required` remains valid
only for a real unresolved or newly scoped remainder. The lane is reclaimed
afterwards through the existing custodian chain (`_settle_development_lane`:
checkpoint -> remote proof -> reclaim); a cleanup refusal leaves the lease put
and can never resurrect the retired ownership or report the issue as `review`.

## Exact child attribution

The lifecycle identity and the invocation identity are DIFFERENT namespaces
(Sol correction 8e5d1413): `lead_children.child_id` is the SubagentStart/
SubagentStop `agent_id`; `subagent_packets.tool_use_id` is the PreToolUse
invocation id the reservation was made under. They are never equated. The
evidenced mapping between them is `lead_child_invocations` (migration 0097),
captured only through real producer paths: the lead transcript's Agent launch
result (a `tool_result` block carrying the invocation `tool_use_id` alongside
`toolUseResult.agentId`) and its `<task-notification>` blocks (`task-id` plus
`tool-use-id`), scanned by `child_evidence` (the same parent-transcript `tool_result` join
INFRA-253's packet settlement already relies on as the only durable link
between a PreToolUse reservation and a SubagentStop payload) and recorded by
`LeadChildTracker.bind_invocations` from the child-start/child-stop hooks and
the children accounting sweep (the launch record may land after the start
hook fires, so bindings converge later). Every distinct notification-derived
invocation candidate is preserved before durable binding
(`scan_notification_invocations`; the last-status-wins `scan_notifications`
stays for liveness only), so contradictory notifications, or a launch record
that disagrees with a notification, reach the binder as several candidates
(Sol correction 6fab3b62). A child with exactly one row is bound; more than
one distinct invocation id, or one invocation id claimed by two children, is
ambiguous and journaled, never silently resolved; no row is unbound.

`residual_completion._observe_children(database, issue_id, session_ids)` and
the finalizer's `owned_child` check attribute a started child to an issue only
when its binding matches a nonterminal packet of THAT issue on the PAIR of
packet session and invocation id (the mapping is session-scoped, and a token
reused in another session never attributes that session's child), in one of
the issue's assignment sessions (blocking `child`
residual / `owned_child:<id>`); an ambiguous child whose candidate ids include
such a packet fails closed for that issue (`child` residual in state
`ambiguous` / `ambiguous_child:<id>`); an unbound child, or a child bound to
another issue's packet, is not this issue's residual. Session membership
alone, even through an unrelated planned packet, never borrows another
issue's known child. Nonterminal packets keep blocking on their own, whether
or not any child can be attributed.

## Automatic convergence, no operator command

`ReviewService.reconcile_terminal_ownership` runs on the ordinary settlement
cadence (`resume_settlements`, at startup and every merger intake boundary):

- **Projection drift** (`terminal_ownership.projection_drift_issues`): a
  settled merge whose admission projection is still nonterminal is re-driven
  through `_project_after_merge(reconciling=True)`, which retires ownership,
  reaches Done, reclaims the lane, and projects Linear idempotently.
- **Legacy terminal residue** (`terminal_ownership.terminal_residue_issues`):
  an issue already `done` that still holds a live assignment packet or an
  unreleased replay hold is settled with `close_claims=False` (an active claim
  refuses), then its residual completed-issue lease is reclaimed through the
  custodian. No replay, ACK, reopen, direct edit, or replacement instruction
  is ever issued for those packets.

Every pass is idempotent and fail-soft per issue; whatever holds is left
exactly as found for the next pass.

## Status invariant

`queue-list` reports `projection: projection_drift` (with the review, merge
SHA, and settlement time) and `status --json` lists `projection_drift` issues
whenever a settled merge still has a nonterminal admission projection. Such an
issue is never reported as plain `review`. To make that visible, `queue-list`
now lists every admitted issue short of `done`/`post_merge_acceptance`/`qa`
(previously only queued/blocked rows), each with its `projection`; no
previously listed issue is hidden.

## Live acceptance shape

At generation 30 the durable ledger holds: INFRA-293, INFRA-302, INFRA-320,
INFRA-325 in `review` with merged+settled Reviews, acknowledged assignments,
active development claims (and live leases for 320/325); and seven Done
issues (INFRA-301/303/312/314/316/317/318) with `published` assignments under
unreleased replay holds and closed claims, four of them (314/316/317/318,
plus 319) with residual Fable-written leases. The first cadence pass after
activation converges all of it through the paths above; operators run
nothing.
