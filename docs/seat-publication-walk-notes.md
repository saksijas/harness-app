# The seat tick's publication walk

Companion to `docs/infra-404-candidate-notes.md` (which introduced the
walk) and `docs/operations/candidate-queue.md`. This page is the
contract of the change, what it reused, what it costs, and the half of
the defect that no code change can fix.

## The defect

INFRA-404 gave the candidate queue a publication-only retry:
`MergerTurnService.publication_still_waits` (`merger_turns.py:2052`),
the same bounded walk `release_next_candidate` uses, running the
delivery adapter's `publish_pending` step -- GitHub and SQLite under the
ordinary reviewer claim, no reviewer runtime at all.

Its only PERIODIC caller was `MergerSession._admission_catchup`
(`merger_session.py:1146`), and the daemon builds a `MergerSession` only
when an App Server is configured (`cli.py:4311`, `merge_flow.rpc is not
None`). A seat-driven project is driven by `SeatReviewDriver` instead
(`merger_session.py:2445`, ticked from the maintenance tick at
`cli.py:3980-3985`), and reached the walk only through
`_head_step` -> `release_next_candidate`, which sits BELOW two early
returns: `channel_not_ready` and `seat_unbound`.

So on a seat-driven project with an unbound Reviewer seat, a candidate
queued behind an open pull request was never re-published after the slot
freed. Observed live: candidates `pending` for hours with the slot free,
while a fresh `candidate submit` published itself inline (publication is
part of emission's own delivery) and took the slot ahead of them.

Separately, both walks stepped over a slot-occupied HEAD but ENDED the
whole pass on a HEAD that could not be attempted at all, so one
graph-blocked candidate starved everything behind it for as long as its
blocker lasted.

## Contract

1. `SeatReviewDriver._publication_first` (`merger_session.py:2719`) runs
   `self.flow.turns.publication_still_waits(project_key)` before either
   of the two waits (`channel_not_ready`, `seat_unbound`) is reported,
   and reports `waiting: publication_pending` while every queued
   candidate is still waiting for the slot (or is graph-blocked). The
   existing wait is reported otherwise -- including right after a
   successful publish, because a published pull request still needs a
   bound seat before anything is dispatched.
2. Both PERIODIC callers are PACED, at most one walk a minute:
   the seat tick with the driver's existing `_due(project_key,
   "publication", event_id)` (`merger_session.py:2797`), per head
   candidate; the Codex-routed `MergerSession._admission_catchup`
   (`merger_session.py:1160`) with its own `_catchup_interval`, per
   project, whichever way the walk answers (see Corrections -- until
   that fix only the "still waiting" answer was paced there). Neither
   runs once per daemon tick. A paced tick reports the plain wait. A
   head that was already DISPATCHED (a wake a rotated-away seat or a
   Codex thread still holds) is left alone with zero writes: it was
   published before it was dispatched and its own open pull request
   holds the slot.
   Pinned by `test_a_wake_held_by_a_codex_thread_survives_the_flip_to_a_
   claude_seat[dispatched]`, which failed without it.
3. Nothing is published twice and a second pull request is never opened
   while one is open: publication itself refuses to create one while
   another is open, and the walk ends at the first answer that is
   neither `publication_pending:open_pull_request_occupied` nor
   `graph_blocked`.
4. A graph-blocked candidate is stepped over in BOTH walks
   (`publication_still_waits`, `merger_turns.py:2052`, and
   `release_next_candidate`, `:1942`). `register_wake` refuses it before
   any claim, so it keeps its row, its state, its `attempts` and its
   place, and is tried first again on the next pass. A pending
   coordinator decision is per-event and is stepped over by the release
   walk the same way. A system hold is GLOBAL: the release walk returns
   at the head (one `merger.release_held_system` event, not one per
   queued candidate) and `publication_still_waits` does not start.
5. No guard of its own. A GitHub failure inside publication never raises
   (`reviewer_delivery_preflight._publication_refusal` turns it into
   `publication_pending:<error>` and hands the claim back). If the walk
   itself raises, `_tick_project` (`merger_session.py:2559`) isolates the
   step and `_failed` (`:2810`) reports `review:<ExceptionType>` -- stderr
   every time, one `merger.seat_tick_failed` event per error type per
   process. The settlement step of the same tick has already run.
6. Ordering is unchanged and oldest-first
   (`codex_merger.next_releasable_candidate`, `ORDER BY created_at ASC,
   rowid ASC`); the per-pass skip list keys on `event_id` and is
   durable-free. Bounded by `RELEASE_WALK_LIMIT = 10`.
7. A same-issue pair (a candidate and its descendant resubmission) is two
   `event_id` rows over ONE branch and therefore one pull request. The
   walk never chooses between them: the tick's descendant-supersession
   scan (INFRA-389, `outstanding_wake`) retires the obsolete older wake
   to `completed`, and the branch is published once, for the newer wake.

## Critique C1: the first version was a no-op in production

`publication_still_waits` returns `False` at once when the delivery
adapter has no `publish_pending`. The production seat stack's adapter is
`ClaudeMergerDelivery`, which had none; the Codex stack's is
`ContractAwareDelivery`, which did not forward it. So the walk did
nothing on every real seat-driven project, and INFRA-404's own
`_admission_catchup` publication step was equally inert on a
Codex-routed one.

The first tests missed it because they wired `SeatReviewDriver` over a
bare `CodexQueueDelivery` -- a pairing production never builds. The
entry point was real, the collaborator was not.

Fix: the method body is shared, not copied --
`reviewer_delivery_preflight.PublishesPending` (`:501`), inherited by
`CodexQueueDelivery` and `ClaudeMergerDelivery` (both are built from the
same five values) -- plus an explicit forward on `ContractAwareDelivery`
(`codex_merger.py:8328`). `RoutedDelivery.publish_pending`
(`merge_flow.py:2287`) already routed per project and now reaches a real
method for both stacks.

Every seat test now runs on the production-shaped flow
(`tests/integration/test_seat_publication_walk.py`, over
`ProductionShapedFlow`), through the daemon tick, with the Reviewer seat
never bound: a pure seat project, a Codex project through
`ContractAwareDelivery`, a mixed topology through `RoutedDelivery`, a
head blocked by a real work-graph prerequisite edge (bound and unbound),
a system hold, a same-issue pair, pacing, a raising walk, an empty queue.

Making the walk real broke three existing zero-write proofs, and each
was kept rather than relaxed:

- `test_seat_daemon_dispatches_a_pending_wake_once_its_seat_is_bound`
  and `test_rotate_resolves_the_seat_unbound_action_and_the_next_tick_
  delivers` (harnesses with NO publisher wired): `PublishesPending.
  publish_pending` returns before any claim when there is no publisher
  -- nothing to publish, nothing to claim.
- `test_a_wake_held_by_a_codex_thread_survives_the_flip_to_a_claude_
  seat[dispatched]` (production-shaped, publisher wired): an
  already-dispatched head is left alone (contract 2).

What remains, and is NOT zero-write, is a READY channel whose seat went
away with an undispatched head and a publisher wired: the paced retry
claims the wake and hands it straight back (see Cost).

## What was reused, and what was added

Reused: `publication_still_waits`, `next_releasable_candidate`'s skip
list, `RELEASE_WALK_LIMIT`, the reviewer claim, the publication journal,
`SeatTickOutcome`'s existing `waiting` action, the driver's `_due`
pacing and its `_tick_project`/`_failed` step isolation.

Added: one private method (`_publication_first`), one shared mixin that
REPLACES `CodexQueueDelivery`'s copy of the method, one forward, two
reasons the walks step over. No new table, column, command, config key
or state.

## Cost

Per `SeatReviewDriver.tick()` for one project:

- **Empty queue: nothing added.** `_head_step` returns on
  `next_releasable_candidate` being `None` first; zero row changes, zero
  GitHub calls (`test_an_empty_queue_never_reaches_the_walk_and_writes_
  nothing`).
- **Queued candidate, seat bound and channel ready: nothing added.** The
  step runs only on the two early-return branches.
- **Queued candidate, seat unbound or channel not ready:** one walk per
  `retry_interval`. Per candidate the walk tries (at most
  `RELEASE_WALK_LIMIT`), one attempt costs:
  - **2 GitHub calls** (`discover_pull_request` and `list_open_pulls`,
    `pull_request_publication.py`);
  - with a READY channel (a seat that was bound and went away), about
    **6 write transactions**: the queue read, the `register_wake` claim,
    the publication journal's claim, its `mark_attempted` and release,
    and `record_wake_attempt_failed`, which also does `attempts + 1`.
    Measured on the production-shaped flow with the publisher doubled
    (so without the journal's own): 6 `BEGIN`s and 3 row changes for the
    whole tick;
  - with a channel that was NEVER bound, `register_wake` hands out no
    claim: same GitHub calls, 5 `BEGIN`s, **zero** row changes and
    `attempts` stays 0.

The Codex-routed caller costs the same walk, paced per project by
`_catchup_interval` rather than per head candidate, and it runs BEFORE
the App Server is opened -- so it keeps costing that while the App
Server is unreachable, which is why its pacing had to hold on both
answers (see Corrections).

Rate: one walk a minute is 120 GitHub calls per hour per waiter -- 600/h
for the live shape of 5 waiters (12 % of the 5000/h REST budget), 1200/h
at the walk limit of 10, per project. Unpaced at the live `--interval 30`
it was double that, and the first version of this page ("1 + 1
transaction and 1 GitHub call") understated it about sixfold.

`attempts` grows by one per paced attempt for as long as a ready-channel
wait lasts; the column has no cap. Nothing ACTS on a high count: there
is no stall detector or coordinator-action threshold over it. Its
consumers are `candidate-withdraw`'s `attempts = 0` precondition (already
lost at the inline submit's own occupied attempt on a ready channel,
before any tick -- unchanged by this branch), `--list-pending`'s display,
and the scorecard's descriptive `wake_delivery_redeliveries` sum, which
such a wait inflates.

## Bounded starvation (M2)

Ten or more PERMANENTLY blocked wakes ahead of a publishable one (a
graph block on `ISSUE_TERMINAL`/`NODE_TERMINAL` never clears) exhaust
`RELEASE_WALK_LIMIT` on every pass, and the publishable candidate is
never reached. The queue is already more than twice the limit deep,
nearly all of it in `agent-orchestration` (read read-only on
2026-09-21; the exact count moves by the hour, the margin does not),
against `RELEASE_WALK_LIMIT = 10` (`merger_turns.py:527`).
What has not been observed is ten PERMANENTLY blocked wakes ahead of a
publishable one, which is what the starvation needs; the depth alone is
survivable, but it leaves no margin. Clearing: take
the dead wakes out of the queue with `hermes-orchestrator
candidate-withdraw --project P --issue ISSUE ...` -- it takes a `pending`
wake with `attempts = 0`, which a never-attempted graph-blocked wake is
(`register_wake` refuses it before any claim; pinned by
`test_a_graph_blocked_head_is_stepped_over[unbound]`).

## The clearing text

`administrative_wake_delivery.publication_pending_clearing` (`:240`) now
says one thing for both routings, and it is true for both: **nothing to
run** -- the daemon publishes the queued candidate once the slot frees,
a seat-driven project on its seat tick (paced, seat bound or not), a
Codex-routed one on `MergerSession._admission_catchup` (before the App
Server is opened). It names `candidate submit <ISSUE>` from the issue
worktree as the manual retry: resubmitting the IDENTICAL head is an
idempotent publication re-attempt (the journal row is keyed on
repository, head_ref and head_sha; `CandidateEmitter.emit` replays the
same wake event id, so the queue place is never rewritten).

The earlier version's Codex branch -- "the daemon builds NO merger
driver for it" -- was false: `build_codex_merger_stack` always sets
`rpc`, so `cli.py` always builds `MergerSession` for such a project. The
real reason nothing retried publication there was C1's missing forward.

## The operational half no code change can fix

A project is seat-driven only when its `merger` role runtime resolves to
a factory outside `_OWNER_DRIVEN_MERGER_FACTORIES`
(`cli.py:3659`; `_seat_driven_merger_projects`, `cli.py:3667`). The
merger template in the DAEMON'S config root still says `runtime: codex`
(this repo's own `config/roles.yaml:111` is the same), and
`role_runtime_adapters.resolve("merger", "codex").factory_hook ==
"build_codex_merger_stack"` -- so such a project is excluded from
`seat_projects`, `SeatReviewDriver` never ticks it, and this change
cannot reach it.

Flipping it to `runtime: claude-code` is the INFRA-393 runbook,
`docs/operations/role-runtime-switch.md`. Both halves are needed: the
config makes the project seat-driven, this change makes the seat tick
publish while the seat is unbound.

## Lanes and conflicts

Re-measured at this branch's head with `git merge-tree --write-tree HEAD
<branch> | grep CONFLICT`:

- `origin/feature/infra-403` (7cc6abe5): **no conflict**.
- `origin/prep/stale-settlement-outcome` (056b69ec): **no conflict**.

Both lanes edit `merger_session.py` and one edits `merger_turns.py`, so
textual proximity is still likely once they move. The regions edited
here are `SeatReviewDriver._head_step`/`_publication_first`, the two
walks' loop bodies, `CodexQueueDelivery.publish_pending` (deleted in
favour of the shared mixin) and one method on `ContractAwareDelivery`.

## Corrections after review (07c388b2)

**Packet 1 -- the Codex catch-up publication step wrote on every tick.**
`_admission_catchup` stamped `_last_catchup_at` only when
`publication_still_waits` answered `True`. On `False` the project fell
through to `open()`, which raises at `rpc.start()` while the Codex App
Server is unreachable -- the steady state on this host -- so the method
returned without stamping and the walk re-ran on every 30 s maintenance
tick: one claim, one `publisher.ensure` GitHub read and one `attempts`
write per tick. This was inert before this branch; `ContractAwareDelivery.
publish_pending` (C1's forward) is what activated it.

* Change: the stamp is now the FIRST statement of the loop
  (`merger_session.py:1160`), so both answers are paced. The `True`
  answer's pacing is unchanged -- it stamped the same `now` one branch
  later -- and the post-open loop's own stamp (`:1184`) is simply
  redundant for a project that came through here.
* Test: `tests/test_merger_session.py:5909`
  `test_admission_catchup_paces_the_publication_step_on_both_answers`,
  which drives `_admission_catchup` itself (the entry point that owns
  the pacing) with `rpc.start` raising: six ticks 30 s apart, on each
  answer in turn. It fails without the change with `assert 6 == 3`.
* Reviewer probe `test_probe_414.py -k f1`, `(ensure, rpc.start,
  attempts+)` over six ticks: before `occupied (3, 0, 3)` / `freed
  (6, 6, 6)`; after `occupied (3, 0, 3)` / `freed (3, 3, 3)`.

**Packet 2 -- acceptance criteria 4 and 1 had no committed test.** The
behaviour was already right; nothing pinned it.
`test_a_graph_blocked_head_is_stepped_over` frees the slot, where the
walk stops at the first candidate it publishes, so it never shows the
waiters behind the head; and every test here used a never-bound channel,
where `register_wake` hands out no claim and `attempts` stays 0.

* Tests (no source change):
  `tests/integration/test_seat_publication_walk.py:410`
  `test_every_waiter_behind_a_graph_blocked_head_is_attempted_in_one_tick`
  -- five pending wakes, a real work-graph prerequisite edge on the head,
  channel not ready, slot OCCUPIED: one daemon tick attempts publication
  for all four waiters behind the head and opens nothing; and `:447`
  `test_a_ready_channel_whose_seat_died_claims_publishes_and_hands_back`
  -- the live shape, a READY channel whose cell lost its active
  `worker_bindings` row (`_retire_the_seat`, `:395`, the durable state
  `seat_ref_from_active_binding` reads as `seat_unbound`): each wake's
  `attempts` increments on the occupied tick, the head publishes exactly
  once when the slot frees, and three further ticks publish nothing more.
* Failing-first: both were run against base `0ec82b5f` with
  `git archive 0ec82b5f src` on `PYTHONPATH`. The first fails
  `assert [] == ['feature/alp-102', ... 'feature/alp-105']` (nothing
  behind the blocked head is attempted); the second fails on
  `('waiting', 'publication_pending')`, getting `[('recovered', None),
  ('waiting', 'seat_unbound')]` -- no publication attempt at all.
* Reviewer probes `test_probe_414.py -k 'not f1'`: 3 passed before and
  after (the behaviour never changed, only its coverage).

## Corrections after critique 3 (`6bdaec53`)

Doc/test truth only; no source change, no behaviour change.

* DOC-UNTRUE-1 -- `_retire_the_seat` said it wrote the row "the way
  `ClaudeSeatAdapter.rotate` writes it". That class does not exist
  (`ClaudeCodeSeatAdapter`, `claude_seat_adapter.py:118`) and its
  `rotate` (`:686`) inserts a successor `active` row at `generation + 1`
  (`:738`), so it can never leave a cell without an active binding.
  Change: the docstring now cites the real producer of this shape,
  `WorkerBindings.retire_in` (`work_claims.py:538-590`), reached from
  `cells.py:4890` `_fail_unconfirmed_start` and
  `project_decommission._retire_binding` (`:1043-1055`), and says
  explicitly that a rotation cannot produce it
  (`tests/integration/test_seat_publication_walk.py:395`).
* MINOR-1 -- `assert rpc.start_calls == 0` could never fail:
  `FakeRpc.start` raises before incrementing when `fail_start=True`.
  Change: the line is deleted from the tail of
  `test_admission_catchup_paces_the_publication_step_on_both_answers`
  (`tests/test_merger_session.py:5909`).
  Deleted rather than made meaningful by moving the increment ahead of
  the raise: `start_calls` is a counter on the shared `FakeRpc` that
  many tests in this file read, so changing its meaning to fix one
  vacuous line is the larger change. The walk count above it is the
  real pin, and the surviving `turns.release_calls == []` can still
  fail.
* MINOR-2 -- the helper reached `flow.database._connection.commit()`,
  the only private-connection reach in `tests/integration/`. Change:
  the public `Database.transaction()` (`db.py:1795`)
  (`tests/integration/test_seat_publication_walk.py:413`).
* MINOR-3 -- the criterion-4 test made "the channel not ready" a
  premise but never asserted it, so a fixture change that bound the
  channel would have left it passing for the wrong reason. Change:
  `assert flow.merger.read_channel("alpha") is None` beside the setup
  (`tests/integration/test_seat_publication_walk.py:441`).
* MINOR-4 -- the M2 section's live figures (22 pending / 21 in
  `agent-orchestration`) had drifted to 25/23 the same day. Change: the
  claim no longer rests on an exact count, only on the load-bearing
  fact that the queue is already more than twice `RELEASE_WALK_LIMIT`
  (`docs/seat-publication-walk-notes.md:201`).
