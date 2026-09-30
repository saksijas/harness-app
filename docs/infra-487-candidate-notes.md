# INFRA-487: Linear projection verification on merger turns

## Root cause

The projections were correct. The verification was reading the wrong
thing.

`LinearClient.project` (`src/hermes_orchestrator/linear.py`) checked its
own `IssueUpdate` with a second, separate `Issue` read
(`validate_issue`) sent right after the write. Linear can answer that
read with the issue as it was before the write. When it did, a
projection that had landed was reported as
`Linear assignee projection verification failed`, and the row stayed
pending for the next recovery boundary.

Evidence for INFRA-426 (read-only: the live `state.db`, Linear issue
history, and the events table):

- The corrections effect was journaled at 2026-09-22T20:25:24.
- At 20:39:01–14 the INFRA-479 `submit-review` ran `resume_settlements`
  (the recovery boundary). That run replayed INFRA-426's return-to-lead
  projection. The issue was `In Progress` (the configured
  `In Development` id) with no assignee, so the replay wrote the
  assignee only.
- Linear's history shows one assignee change, None to operator, at
  20:39:04.114 by the token actor. It was never reverted.
- The read-back still returned the old assignee, and the run logged the
  failure.
- The next boundary (the daemon restart at 20:42:59) found the target
  already held. It completed the row with `changed_fields: []` and
  `response_revision` 20:39:04.210Z, which is the write's own revision.
- The configured ids are correct. The operator id is the viewer, and
  the status ids match the team's states. 251 other assignee
  projections verified cleanly, so this is intermittent staleness, not
  an id or format mismatch.

Answers to the issue's questions:

1. **Is the projection wrong, or does the verification read the wrong
   thing?** The verification read the wrong thing: a follow-up read
   that could be stale, not the write's result.
2. **Can the recovery-boundary retry ever succeed?** For INFRA-426, yes.
   It did, through the "target already holds" path. For INFRA-284 (a
   `Done -> In Development` return), no. INFRA-415
   (`_terminal_transition_refusal`) already retires those rows, and
   every such row in the live db was retired at 2026-09-23T08:46. The
   remaining never-succeeds case was a real accepted-but-unapplied
   write. The old code retried it forever.
3. **Do the two cases share a cause?** No. INFRA-284 was the Done-walk
   refusal fixed by INFRA-415. INFRA-426 was the stale read-back fixed
   here.

## The fix

- `_ISSUE_UPDATE_MUTATION` now selects `issue { id updatedAt state { id }
  assignee { id } }`. `project()` verifies the state and assignee from
  Linear's answer to the write itself, and takes `response_revision`
  from that answer. The follow-up `Issue` read is gone, so a projection
  is `Issue` then `IssueUpdate`.
- If that answer does not hold the target, `project()` raises
  `LinearProjectionNotApplied`, a `RuntimeError` subclass. The message
  names the state or assignee Linear actually left.
- At `ReviewService._execute_projection_under_claim`, a
  `LinearProjectionNotApplied` retires the effect with a durable reason
  and prints a single stderr line naming the effect id. A retired row
  short-circuits at every later boundary, so the line is never repeated
  and the write is never replayed. The retire and the stderr line are
  joined by one durable `issue.linear_projection_not_applied` event
  (effect id, target, and the value Linear actually left), journaled on
  the SAME connection as the retire so the two can never split.
- `_apply_after_merge_target`'s intermediate-hop walk retires its own
  `:via:` effect row on `LinearProjectionNotApplied` (no event at that
  level) and re-raises, so the parent's own handler above retires the
  parent AND journals the one event. Before this, a hop's own failure
  left the `:via:` row pending forever with nothing to ever claim or
  retire it again.
- `LinearQueueReconciler.project_completed` (`linear_reconcile.py`)
  treats `LinearProjectionNotApplied` the same way: one retire, one
  event, no repeat. It also short-circuits an already-retired effect
  before ever calling the writer again -- the writer's ordinary replay
  path rehydrates a completed effect's own recorded `ProjectionResult`,
  which a retired row's response (`{"retired": ..., "reason": ...}`)
  does not have the shape of, so without the short-circuit a later pass
  would raise trying to rehydrate one and mistake it for the generic,
  transient `issue.linear_unavailable` case -- re-journaling that event
  every pass, forever.

### Recovery path for a retired not-applied effect

Linear is a projection of durable local state here, never its source
of truth. Once `issue.linear_projection_not_applied` is journaled, an
operator sets the field by hand in Linear; no supported CLI command
re-projects or clears a retired lifecycle effect (checked against
`cli.py`: no subcommand re-drives `LinearClient.project` for an
already-completed/retired effect id). This is the same manual recovery
precedent INFRA-415's terminal-transition retirement already
established.

## Review-contract section 1 entries

### `LinearClient.project` write verification

- **Entry point.** `LinearClient.project(issue_id, target, effect_id)`.
  It is reached from every projection caller: recovery-boundary sweeps
  under `resume_settlements`, `merger-turn`, `submit-review`, and
  activation.
- **State change and side effects.** Unchanged: at most one
  `IssueUpdate`, and the effect is completed in `external_effects`. The
  post-write `Issue` read is removed.
- **Identity and revision checks.** The same pre-write `Issue` read
  checks the team and the legal transition. After the write, the state
  and assignee ids come from the mutation's own answer, and
  `response_revision` is that answer's `updatedAt`. If the state or the
  assignee field is missing, `ValueError` is raised.
- **Retry and recovery.** A lost response still leaves the row pending.
  The replay reads, sees the target held, and completes without writing
  (unchanged).
- **Refusal behavior.** An accepted update that does not hold the target
  raises `LinearProjectionNotApplied`. The row stays pending for the
  caller to settle.

### `ReviewService._execute_projection_under_claim`: retire when not applied

- **Entry point.** Every projection run under the per-issue claim
  (returned, after-merge and approved projections, fail-soft or not).
  Recovery runs it through `resume_settlements` on `merger-turn` and
  `submit-review`.
- **State change and side effects.** On `LinearProjectionNotApplied`,
  the effect row is marked completed with
  `{"retired": true, "reason": ...}`, and one stderr line is printed:
  `<operation> for '<effect_id>' retired: <reason>`.
- **Identity and revision checks.** None beyond the existing claim and
  lifecycle-disposition checks. Retirement is keyed by `effect_id`.
- **Retry and recovery.** No retry. A retired row short-circuits at
  every later boundary, which is the same precedent as the INFRA-415
  terminal-transition retirement. All other errors keep the existing
  "will retry at the next recovery boundary" behavior.
- **Refusal behavior.** It returns `"retired"` rather than raising, even
  when `fail_soft` is false, which matches the INFRA-415 path.

### `_apply_after_merge_target`: hop retirement on not-applied

- **Entry point.** The after-merge target walk, reached from
  `_execute_projection_under_claim`'s `apply=` callback when a direct
  write is refused as an illegal transition and `_legal_status_path`
  finds a multi-hop route.
- **State change and side effects.** Each intermediate hop projects
  under its own `f"{effect_id}:via:{hop}"` effect id. On
  `LinearProjectionNotApplied`, that hop's own effect row is retired
  (no event journaled at this level) and the exception is re-raised.
- **Identity and revision checks.** None beyond the hop's own
  `LinearClient.project` call.
- **Retry and recovery.** The re-raise propagates to the parent's
  `_execute_projection_under_claim`, whose own handler retires the
  parent effect and journals the one durable event. Before this fix,
  only the parent retired; the hop's `:via:` row stayed `pending`
  forever with no claim path left to ever revisit it.
- **Refusal behavior.** Same terminal outcome as a direct not-applied
  write: no retry, one event, for the whole walk.

### `LinearQueueReconciler.project_completed`: retire when not applied

- **Entry point.** The `merge-settled-done` reconciliation pass,
  reached from the reconciler's own periodic sweep.
- **State change and side effects.** On `LinearProjectionNotApplied`
  from `self._linear_writer.project(...)`, the row retires (one
  `issue.linear_projection_not_applied` event, one `"retired"` outcome)
  instead of the generic `issue.linear_unavailable` event every other
  exception still gets.
- **Identity and revision checks.** Before even attempting a
  claim/write, an existing effect already `completed` with
  `response["retired"]` short-circuits straight to the same
  `"retired"` outcome -- no second write attempt, no second event.
  Without this, the fallthrough after a failed `claim()` did not
  distinguish a retired row from a live concurrent claim, and would
  re-invoke the writer on an already-retired effect every pass.
- **Retry and recovery.** No retry; matches the claim-seam precedent
  above. A `LinearReadPort` still reporting the issue as non-terminal
  (since Linear never actually applied the write) never causes a
  second write or a second event on a later pass.
- **Refusal behavior.** `report.retired` counts these outcomes
  separately from `report.completed` and `report.unavailable`.

## Tests

`tests/test_infra487_projection_verification.py` drives the real
`MergerTurnService.handle_turn` recovery boundary over the real
`LinearClient` and a fake Linear with a lagging read replica. The effect
is journaled by a real `submit_review` with a `corrections_required`
verdict.

- **Clean turn.** The replica is stale for one read. The turn logs no
  verification failure, makes one write, and completes the row with the
  write's revision. A second turn is a silent no-op.
- **Real mismatch.** Linear accepts the write and ignores the assignee.
  Exactly one stderr line is printed, the row is retired, and two
  further turns make no second write and print no second log line.
- **Real status mismatch (finding 5a).**
  `test_real_status_mismatch_logs_once_and_never_retries` is the status
  half of the mismatch above, on the identical fail-soft return-to-lead
  sweep: one stderr line, one retired row, one durable
  `issue.linear_projection_not_applied` event, no repeat over two
  further turns.
- **Post-merge, direct target (finding 5b).**
  `test_post_merge_status_mismatch_retires_without_raising` drives a
  real merge (`_merge_with_linear`) whose after-merge target is a legal
  single hop from the issue's current status, so the non-fail-soft
  post-merge path (`fail_soft=False`) still returns `"retired"` instead
  of raising. No `:via:` row is ever opened.
- **Post-merge, hop target (finding 5c).**
  `test_post_merge_hop_mismatch_retires_the_hop_and_the_parent_once`
  starts the issue in `In Development`, so the merge's `Done` target is
  unreachable in one hop and the walk goes through `Review`. The hop
  effect and the parent effect both retire; exactly one durable event
  is journaled for the after-merge effect id specifically (the
  assertions are scoped to that effect id, since the same lagging
  switch also fails the pre-merge approval's own, separate `Review`
  projection along the way -- a different effect, correctly retired
  and journaled on its own, not the bug this test proves).
- **Reconciler (finding 5d).**
  `tests/test_linear_reconcile.py::test_projection_not_applied_retires_once_and_never_repeats`
  drives `LinearQueueReconciler.project_completed` against a real
  `LinearClient` over the same lagging fake: one retire, one event, and
  a second pass makes no second write and journals no second event,
  even though the scripted `LinearReadPort` still reports the issue as
  non-terminal.

`_LaggingLinear` (in `test_infra487_projection_verification.py`, reused
by finding 5d) gained an `applies_status` switch symmetric with the
existing `applies_assignee`, plus `initial_state_id` to seed which
Linear status a scenario starts from.

## Finding 4: test fakes must answer no-assignee as `None`

`RecordingLinearTransport` (`tests/test_linear.py`) and
`_MultiIssueTransport` (`tests/test_reviews.py`) answered
`"assignee": {"id": None}` for an unassigned issue. Real Linear (and
the cells transports already in this codebase) answers `"assignee":
null` -- `None`, not an object with a `None` id. Both fakes now match
that shape.

## Caveats

- A permanent not-applied mismatch now drops the obligation, with its
  reason kept on the effect row. Nothing re-attempts it automatically.
- Callers that use `LinearClient.project` directly (for example
  activation `cells._project_in_development`) now receive
  `LinearProjectionNotApplied`. It is still a `RuntimeError`, as before,
  but they do not retire the row. Only the claim seam does.
- Out of scope: `_apply_after_merge_target` still prints "has no legal
  Linear status walk ... left pending" at every boundary for an
  after-merge target it cannot reach. No such row exists in the live db
  today.
