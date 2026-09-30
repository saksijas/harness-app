# INFRA-320: reconcile a terminal Reviewer transcript against stale owner activity

## Blocker

The Sol Reviewer task's generation-1 turn ended terminally (provider status
`cyber_policy`) after admitting a cumulative Candidate, but no `submit-review`
ever ran. The durable transcript is complete and proves the turn is over, but
the managed owner snapshot's own coarse runtime status still reads active, so
every strict retry path that consults it (`codex_queue` admission, `retry`)
keeps returning `task_active`: no provider notification can ever arrive to
correct a status that was never wrong about a *current* turn, only stale
about one that has already ended. The next legal queue head stays pending and
unbound while later Candidates remain correctly blocked by queue order.

## Transition (`terminal_turn_reconcile.py`, CLI `wake-reconcile-terminal-turn`)

One owner-scoped, transcript-proven transition for exactly that shape. Given
`--project --event --thread --generation --turn` (the thread/generation pair
is both the Reviewer task binding and the current reviewer-channel identity)
it:

1. re-proves, with zero writes, that the durable `reviewer_channels` row
   names exactly this thread/generation and is `ready` (never a channel
   mid-replacement or otherwise ambiguous), that no `submitted_verdicts` row
   already resolves this exact thread/generation, and that no
   `wake_deliveries` row is currently `delivered`/`admitted` against this
   exact thread/generation -- any of those already owns the Reviewer, so
   reconciling underneath it would double-deliver rather than repair
   anything (`IDENTITY_MISMATCH`, `CHANNEL_NOT_READY`, `VERDICT_EXISTS`,
   `WAKE_OWNS_REVIEWER`);
2. reads the exact preserved task through the managed Desktop-owner
   adapter's transcript surface: the transcript must be complete at its
   newer edge and its queue listing must be explicitly readable (a missing
   or unreadable listing is uncertainty, never proof -- `PARTIAL_SCAN`), the
   named turn must be present with a status of `completed`, `failed` or
   `interrupted` (anything else is a genuinely active or ambiguous task,
   never stale -- `TURN_NOT_FOUND`, `TURN_NOT_TERMINAL`), no turn started
   after the named one may exist (`NEWER_TURN` -- the Reviewer has moved on
   for real), and the queue must carry no queued request text
   (`QUEUED_INPUT` -- real, unconsumed input also owns the Reviewer). An
   owner read failure or a missing owner adapter refuses `SCAN_UNCERTAIN` /
   `NO_OWNER_ADAPTER` before any effect;
3. in one immediate compare-and-set transaction -- re-running every
   predicate above against the channel, verdict and wake tables as they are
   NOW -- appends the first-class, owner-scoped
   `reviewer.terminal_turn_superseded` marker naming the identity. This
   event is the only effect that ever supersedes the stale activity; nothing
   here ever issues a raw `UPDATE` against provider state or an existing
   row. Any predicate failing at this point means the world drifted since
   the earlier read outside a lock, and is reported uniformly as
   `CAS_DRIFT` with zero writes;
4. redelivers only the project-wide NEXT `pending` wake in release order
   (INFRA-442 `transport_state.next_pending_wake_id`: an identity-ambiguous
   wake first, then `admitted_issues.priority`, then `created_at`, then
   registration order -- across every issue in the project, not issue-scoped)
   through the caller-supplied ordinary delivery adapter -- in production,
   `MergerTurnService.release_next_candidate`, the identical
   one-candidate-at-a-time selection (`CodexMerger.next_releasable_
   candidate`) and `WakeDeliverer.deliver` claim compare-and-set every
   other delivery path in this codebase uses. This never creates a
   duplicate input, Candidate, wake, Review, task, generation or lease, and
   never touches any Sol-owned Candidate: it only ever hands the *existing*
   next pending row to the *existing* adapter;
5. journals a `wake.terminal_turn_reconciled` receipt naming the outcome
   (`kind`, whether a wake was redelivered, the delivery adapter's own
   `delivered`/`reason`, and which wake, if any, was targeted).

Replay is idempotent: a call with the same `(project_key, event_id)` and the
same expected identity returns the recorded receipt again with zero further
writes, without reading the owner or redelivering a second time. The same
`event_id` replayed under a *different* expected identity refuses
(`REPLAY_MISMATCH`) rather than silently reinterpreting an already-settled
receipt. Nothing here synthesizes a Sol verdict, replaces or archives Sol,
or modifies or withdraws any existing Candidate.

## Scope note: how "stale activity" is represented, and where it is consulted

There is no durable "owner snapshot" row in this schema to flip from
`task_active` to superseded -- the provider's runtime status is read live,
on demand, from the managed Desktop-owner adapter each time a caller asks.
"Superseding" it therefore cannot be a raw `UPDATE` against a status column
(the acceptance criteria forbid exactly that shape of fix, and there is no
such column to update in any case). Instead, this transition adds a
first-class *event-sourced* marker -- `reviewer.terminal_turn_superseded`,
appended through the same `EventStore`/`Database.transaction()` machinery
every other owner-scoped transition in this codebase uses (see
`completed_turn_stall.py`'s `STALL_MARKER_EVENT`) -- that durably records
"this exact identity's activity was proven terminal and stale as of this
transaction." The compare-and-set is the transaction itself: every predicate
is re-read and re-checked on the same connection immediately before the
event is appended, so a verdict, wake, or channel change landing between the
initial proof and the write is caught and refused (`CAS_DRIFT`) rather than
raced past.

A durable marker that nothing ever reads would not actually unblock
anything: the production symptom is that `codex_queue.CodexQueueDelivery`'s
owner-eligibility step (`_deliver_owner_only`, "3. Eligibility for a FRESH
start") returns `task_active` from the SAME live, non-idle transcript
reading forever, so redelivering the next pending wake (release order) through the
ordinary adapter would immediately hit `task_active` again unless that step
itself is marker-aware. It IS consulted, narrowly, through
`terminal_turn_reconcile.superseded_terminal_turn(database, project_key,
thread_id, generation)` -- a pure, read-only lookup of the most recent
marker for that exact identity, returning only a turn id or `None`. It is
injected into `CodexQueueDelivery` as an optional constructor collaborator
(`superseded_turn: Callable[[str, str, int], str | None] | None = None`,
wired in `merge_flow.py` to the helper bound to that flow's own database)
rather than imported directly, so `codex_queue.py` stays free of a
dependency on this module and every unwired composition (`superseded_turn`
left `None`) keeps today's behavior byte-for-byte.

The eligibility step never trusts the marker alone. When the transcript is
non-idle, `CodexQueueDelivery._stale_activity_superseded` treats it as
proven stale only when, on the CURRENT live transcript: the marker's turn
is present and its live status is terminal (`completed`/`failed`/
`interrupted`), no OTHER turn is `inProgress`, no turn is newer than the
marker's turn, and no request is queued. A marker for a different turn or
generation, a genuinely in-progress named turn, a newer or other
in-progress turn, or queued input all still refuse exactly as `task_active`
today -- the marker only ever answers "was this exact turn proven
superseded", never "is it safe to proceed"; every other predicate is
re-verified against live evidence on every single call.

## Verification

`tests/test_terminal_turn_reconcile.py` runs the real transition over a real
SQLite `Database` (the production `reviewer_channels`, `submitted_verdicts`
and `wake_deliveries` tables) with a fake managed Desktop-owner adapter and a
fake delivery adapter, per INFRA-320's own scope (no real provider process,
no real Desktop connection): the exact terminal-versus-active skew described
above (stale `runtime_status` cleared, next pending wake redelivered), a
genuinely active named turn, queued input, a partial scan (either the
transcript's newer edge or its queue listing unreadable), an unreadable
owner (hard read failure), wrong thread/generation/turn identity, a newer
turn on the thread, an existing submitted verdict, an existing
delivered/admitted wake already owning the Reviewer, a compare-and-set race
(a verdict landing during the owner read), project-wide queue ordering
across three pending wakes, superseding with no pending wake to redeliver,
and identical retry (replay returns the recorded receipt with zero new
reads, writes, or redeliveries) plus replay under a different identity
refusing rather than reinterpreting. One end-to-end test in that same file
runs `reconcile` and then hands the next pending wake to a REAL
`CodexQueueDelivery` (wired with `superseded_terminal_turn`, exactly as
`merge_flow.py` wires it) and asserts it is proven delivered -- closing the
loop from the durable marker to an actual completed start.

`tests/test_codex_queue.py` covers the eligibility-step consultation
itself, using the same owner/transcript fakes (`_Owner`, `_snapshot`,
`_idle_history`, `_turn`, `_user_item` from
`tests/test_wake_admission_owner_only.py`) the existing `task_active` and
`reconciled_admitted` owner-only tests use: the exact terminal-versus-active
skew allowing a fresh start, the identical transcript with no marker
staying `task_active` unchanged, a marker for a different turn or a
different generation staying `task_active`, a marker present alongside a
newer in-progress turn or queued text staying `task_active`, and a marker
naming a turn that is genuinely `inProgress` in the live read staying
`task_active`.

## CLI

```
hermes-command wake-reconcile-terminal-turn \
    --project <project_key> \
    --event <idempotency_key> \
    --thread <reviewer_thread_id> \
    --generation <reviewer_generation> \
    --turn <terminal_turn_id> \
    [--json]
```

Exit 0 when the stale activity was superseded and either no wake was
pending (`reconciled_no_pending`) or the redelivered wake was proven
delivered; exit 1 (with `{"refused": <reason_code>, "detail": ...}` on
`--json`) for any refusal, when a redelivery was attempted but not
proven delivered, and for the retryable `in_progress` result (Sol
e65233b3/faaeae92 C02d: another request may still genuinely be
finishing this exact target -- the `{"reconcile": {...}}` payload still
names `kind: "in_progress"` and the pinned `target_event_id` on
`--json`, so the outstanding target stays visible and actionable; simply
retry the same command later).

## Second correction round

Sol's review of the merged candidate (`9452b885`) returned correction
`c5b2c717` with three Important findings, all in
`terminal_turn_reconcile.py`.

**C01 -- the verdict guard was unscoped to settlement state.** The guard
queried every `submitted_verdicts` row for the Reviewer generation
regardless of `state`, so a single historical `settled` verdict refused
`VERDICT_EXISTS` forever -- production has 43 settled verdicts for the
preserved Agent Orchestration generation, so the repair could never run
there at all. Fixed by adding `AND state = 'submitted'` to the guard's
query: only an unresolved verdict (or another current owner --
`WAKE_OWNS_REVIEWER`, unchanged) blocks; resolved history never does, and
no verdict row is ever deleted or rewritten. Tests: a settled historical
verdict now permits reconciliation, an unsettled/current verdict still
refuses before any effect, and a mix of old-settled plus current-submitted
stays blocked.

**C02 -- delivery and its receipt were not one fenced operation.** The
supersession marker committed, delivery ran, and the replay receipt was
written in a *second*, later transaction. A crash between the marker and
delivery, or between delivery and the receipt, left no durable record of
which wake this request owned: a fresh call would either re-run the proof
phase against a target it had already delivered (misreading its own
`delivered` row, now bound to the exact Reviewer thread/generation, as a
foreign `WAKE_OWNS_REVIEWER` owner) or re-select the next pending wake
independently, which could name a *different* wake than the one the
original request had already committed to. Fixed by adding a fenced,
request-keyed **intent** -- `wake.terminal_turn_reconcile_intent` --
naming the exact target wake's `event_id` (or `None`), appended in the
SAME compare-and-set transaction as the supersession marker, BEFORE any
delivery ever runs. `reconcile()` now checks for a prior intent (keyed by
`event_id`, exactly like the receipt) before doing any proof work; when
one exists, `_resume_intent` re-validates the intent's identity against
the caller's `expected` and the CURRENT reviewer-channel row (refusing
drift), then hands off to `_finish`, the single shared path (fresh or
resumed) that inspects the target row's live state: `pending` runs the
ordinary delivery for the first time; a state already in
`{delivered, admitted}` *bound to this exact thread/generation* is
recognized as this request's OWN prior effect (never a foreign owner,
never a resend); anything else (the row vanished, or moved to an
unrelated terminal state such as `rejected`) refuses `CAS_DRIFT`. This
mirrors how `completed_turn_stall.py` records a `continuation_id` and
re-proves custody inside the transaction that consumes it, adapted here
to a two-phase intent because delivery is an external async call that
cannot itself run inside a SQLite transaction. Tests: a crash after the
marker/intent commit but before delivery resumes the exact pinned target
(proven against a newer, unpinned pending wake that a fresh scan would
otherwise have picked instead); a crash after delivery actually succeeded
but before the receipt completes the replay with zero resends; two
identical calls share one target, one intent, and one receipt; and
identity mismatch, reviewer-channel drift, and target-state drift after
an intent was recorded all refuse safely (`REPLAY_MISMATCH` /
`CAS_DRIFT`).

**C03 -- the transcript proof never bound the thread identity.** Neither
`transcript.thread_id` nor the named turn's own `thread_id` was ever
compared against `expected.thread_id`, so a foreign-thread transcript
that happened to carry a turn with the requested id was accepted as proof
-- `codex_queue._read_owner_transcript` already refuses exactly this
shape (a foreign snapshot), but this direct reader bypassed that
boundary entirely. Fixed by validating, at the top of `_prove_transcript`,
that the transcript's own `thread_id` is present and equals
`expected.thread_id` (else `SCAN_UNCERTAIN`), and, once the named turn is
found, that its own `thread_id` is present and equals `expected.thread_id`
too (else `SCAN_UNCERTAIN`) -- both checks run before anything is ever
journaled. Tests: a foreign transcript-level thread id refuses with zero
events and zero delivery calls; a foreign or missing named-turn thread id
refuses; and the exact matching identity still succeeds.

Verification for this round: `tests/test_terminal_turn_reconcile.py`
grew from 19 to 34 collected tests (10 new test functions, two of them
parametrized) covering all three findings (see the file's "Second
correction round" section, mirroring the correction's own required-test
lists); the full existing suite for this module and its siblings
(`test_codex_queue.py`, `test_completed_turn_stall.py`,
`test_pending_wake_admission.py`, `test_merger_turns.py`, `test_cli.py`,
`test_merge_flow.py`) stayed green throughout, run in two foreground,
pgrep-guarded batches.

## Third correction round

Sol's review of `b4b1fe83` returned correction `e65233b3` with two
remaining Important findings, both still shaped around C02 (the fenced
intent): the intent itself was durable, but nothing yet made it safe
under REAL concurrency (C02a), and production never actually delivered
to the intent's own target at all (C02b).

**C02a -- the intent transaction never rechecked for a concurrent
writer, and finalization was never fenced.** The prior receipt/intent
check ran only once, before the (awaited) owner read; the write
transaction always appended a fresh intent unconditionally, and
`_finish`/`_record_receipt` always ran to completion for every caller.
A barrier-based `asyncio.gather` reproduction of two identical requests
produced two delivery invocations, two intent events, and two receipts
-- the existing `test_concurrent_identical_calls_share_one_target_and_
one_receipt` used sequential `asyncio.run()` calls and never actually
exercised genuine overlap.

Fixed with two changes to `reconcile()`:

1. The optimistic, pre-transaction intent/receipt checks are now purely
   an optimization (skip the proof phase when an intent is already
   visible) -- the REAL decision of "does an intent exist for this
   request key" is made exactly once more, INSIDE the write transaction,
   with no `await` anywhere in that transaction's body. Because SQLite's
   own transaction serialization (`BEGIN IMMEDIATE`) is what orders two
   genuinely concurrent writers -- not anything in-process -- this fence
   is sufficient even across separate processes: at most one caller ever
   sees "no existing intent" and creates one; every other caller,
   whenever its own transaction runs, finds it and adopts it instead.
2. Only the creator (`created_here`) proceeds directly to `_finish`.
   Every adopter -- whether it found the intent before ever touching the
   owner (ordinary crash replay) or only inside the transaction (a
   genuine race) -- runs `_adopt_and_finish`: re-check the reviewer
   channel for drift, then cooperatively wait (a bounded, zero-delay
   `asyncio.sleep(0)` loop re-checking `_prior_receipt` each time) for
   the creator's own receipt, returning it the moment it appears. Only
   once that bounded wait is exhausted -- meaning the creator crashed, or
   was never running concurrently at all -- does the adopter take the
   delivery over itself, using the SAME `_finish` path. A mismatched
   identity on either the intent or a since-drifted reviewer channel
   still refuses (`REPLAY_MISMATCH` / `CAS_DRIFT`) with zero duplicate
   markers.

Tests, all built on real overlap (an `asyncio.Barrier` releasing both
owner reads together, or explicit `asyncio.Event`s pinning a delivery
call open) under `asyncio.gather`, never sequential `asyncio.run()`
calls: two identical requests whose owner reads genuinely overlap yield
exactly one marker, one intent, one delivery call, and one receipt; a
second request arriving while the first is genuinely still inside
delivery waits for and returns that receipt rather than invoking a
second continuation; and two concurrent requests sharing an `event_id`
but asserting different identities leave exactly one marker/intent
committed while the mismatched one refuses `REPLAY_MISMATCH`.

**C02b -- production redelivery discarded the intent's target and
resold the outcome on the callback's own claim.** `cli.py`'s
`_wake_reconcile_terminal_turn` handler's `_redeliver` closure explicitly
discarded the target `_finish` handed it and called
`flow.turns.release_next_candidate(project_key)`, which reselects the
project's next pending wake under its OWN queue-order logic. A
disposable-DB reproduction through the actual CLI handler, a real
`MergerTurnService`, and the real `CodexMerger` selector, with an older
pending `'other'` wake ahead of the pinned target, produced a receipt
reporting `target_event_id='pinned', delivered=true` while the delivery
adapter had actually rendered `'other'` into the reviewer thread.

Fixed in two places:

1. `cli.py`'s `_redeliver` closure now calls
   `flow.turns.recover_exact_wake_delivery(project_key, event["event_id"],
   thread_id=expectation.thread_id, generation=expectation.generation)`
   -- the same guarded exact-candidate/claim boundary INFRA-314/316/317
   already redeliver a specific wake through (`releasable_exact_
   candidate`/`redeliver_pending_wake_event`, or a pinned retry of an
   already-dispatched receipt), which checks the reviewer is free for
   THIS exact wake and never reselects by queue order. If the exact
   target is ineligible right now (the reviewer is held, or -- per the
   correction's note -- a newer legal head exists and queue order would
   otherwise skip the pin), this returns a non-delivered result rather
   than silently substituting a different wake; no other wake is ever
   delivered in its place. Replay and normal execution share this exact
   same closure (there is only the one `_redeliver` callback,
   independent of whether `reconcile()` reaches it via `created_here` or
   `_adopt_and_finish`).
2. `TerminalTurnReconcile._finish` no longer trusts the delivery
   callback's own `delivered`/`reason` claim at all for the "attempt a
   fresh delivery" branch: after calling it, the target row is re-read
   fresh, and `delivered` is set only when that row's OWN state is
   `delivered`/`admitted` AND bound to the EXACT expected
   thread/generation -- the real admission evidence, never the
   callback's self-report. When a delivery was attempted but the row
   does not show it landed here (queue ordering or current ownership
   made the exact target ineligible right now), **no receipt is written
   at all**: the intent stays open, so a later call retries the SAME
   exact target rather than the outcome freezing into a permanent false
   non-delivery. A receipt is only ever written for a genuine success or
   for the (already-existing) "no pending wake at all" case.

Tests: a CLI production-composition test
(`tests/test_cli.py::test_wake_reconcile_terminal_turn_honors_the_
pinned_exact_target`) drives the real `cli._wake_reconcile_terminal_turn`
handler over a real `MergerTurnService`, `CodexMerger`, and owner-only
`CodexQueueDelivery` with an intent pre-pinned to one wake while an
older pending wake exists, asserting the pinned wake alone is delivered
and the older one is never touched; two unit tests in
`tests/test_terminal_turn_reconcile.py` prove `_finish` derives
`delivered` from the row's actual state rather than a callback's claim,
and that an ineligible target writes no receipt and is retried
successfully on a later call once conditions improve.

Verification for this round: `tests/test_terminal_turn_reconcile.py`
grew from 34 to 40 collected tests; `tests/test_cli.py` gained one new
test exercising the real CLI handler. Final foreground, pgrep-guarded
sequential runs: `tests/test_terminal_turn_reconcile.py`
`tests/test_completed_turn_stall.py` `tests/test_pending_wake_admission.py`
`tests/test_merger_turns.py` `tests/test_cli.py` -- 847 passed; then
`tests/test_codex_queue.py` `tests/test_legacy_wake_requeue.py` -- 172
passed.

## Fourth correction round

Sol's review of `c82d482` found the intent-creation fence, the
exact-target production path, and the actual-row-derived receipt all
correct, but identified two remaining gaps in the C02a fence itself
(correction `e65233b3`, continued).

**Gap 1 -- the receipt write itself was not fenced.** `_record_receipt`
always appended unconditionally. With a creator that is merely SLOW
(not crashed) and an adopter whose bounded cooperative wait had already
expired, both could reach `_finish` and both would append a receipt --
exactly the "2 receipt events" the correction counted. Fixed by making
`_record_receipt` first-writer-wins: it now re-checks for an existing
receipt on the SAME connection, with no intervening `await`, immediately
before the append -- the identical `BEGIN IMMEDIATE` fence already used
for the intent itself. A second finisher that loses this race appends
nothing and returns the FIRST receipt's own outcome (re-derived from
the durable row, not its own locally computed result) rather than its
own. `_finish` now returns whatever `_record_receipt` actually settled
on, so both callers converge on one answer.

**Gap 2 -- the adopter's takeover bound was iteration count, not durable
time.** An adopter took the delivery over itself once a fixed 1000 x
`asyncio.sleep(0)` loop was exhausted -- purely a same-process, cadence
-based bound with no meaning across processes, and no protection against
racing a creator that is simply slow rather than gone. Fixed by giving
the intent its own recorded instant (`recorded_at`, stamped when it is
created) and a module constant, `_INTENT_STALE_SECONDS = 60.0`,
generously above any bounded delivery call. The short cooperative
`asyncio.sleep(0)` loop remains as a same-process courtesy (a genuine
race still resolves within a handful of iterations without ever
touching wall-clock time), but the DECISION to take the delivery over is
now `_intent_is_stale`: true only once the intent's own `recorded_at` is
at least `_INTENT_STALE_SECONDS` old (or missing/unparseable, which
matches every pre-existing crash-replay test's "an intent recorded
before this field existed" shape and correctly keeps their immediate
-takeover behavior). Short of that horizon, once the cooperative wait
ends with no receipt, the adopter returns a new, explicitly non-terminal
result -- `ReconcileOutcome(kind="in_progress", delivered=False,
redelivered=False, ...)` -- and **writes no receipt at all**: a later
call replays this exact same decision, either observing the creator's
own receipt by then or, once the horizon has since passed, taking over.
The delivery adapter's own claim CAS remains the last line of defence
against a genuinely-crossed race, but the journal itself no longer
depends on it: two independent finishers of a provably stale intent may
both legitimately call the delivery adapter (each attempt is safe and
idempotent through that adapter's own CAS), but gap 1's fence still
guarantees exactly one receipt and one shared final answer between them.

Tests, all built on real overlap (`asyncio.Event`/`asyncio.Barrier`
under `asyncio.gather`, never sequential `asyncio.run()` calls where a
genuine race is being asserted):

- `test_slow_creator_within_horizon_yields_in_progress_then_replay_
  returns_receipt`: the creator is genuinely still inside delivery, well
  within the horizon, when a second call adopts -- that call gets
  `"in_progress"`, exactly one intent and one delivery call exist, the
  creator alone writes the one receipt, and a later replay call returns
  that same receipt.
- `test_stale_intent_past_horizon_is_taken_over_and_delivers`: an intent
  recorded past the horizon with no receipt (the ordinary crash shape)
  is taken over and delivered exactly once.
- `test_two_finishers_racing_the_receipt_write_converge_on_one_receipt`:
  two callers, both provably entitled to finish a stale intent, race
  their delivery calls under a shared barrier; exactly one receipt event
  is ever recorded and both callers return the identical outcome.
- The three existing C02a tests from the third correction round
  (overlapping owner reads, overlap during delivery, concurrent
  different-identity requests) still pass unchanged.

`_seed_intent` (the test helper simulating a crashed intent) gained an
optional `recorded_at` parameter for tests that need to control
staleness explicitly; omitted, it keeps its original "no timestamp
recorded" shape, which `_intent_is_stale` still treats as immediately
stale.

Verification for this round: `tests/test_terminal_turn_reconcile.py`
grew from 40 to 43 collected tests (all passing, including five
consecutive reruns of the concurrency-specific tests to check for
flakiness -- none observed). Final foreground, pgrep-guarded sequential
runs unchanged in shape: `tests/test_terminal_turn_reconcile.py`
`tests/test_completed_turn_stall.py` `tests/test_pending_wake_admission.py`
`tests/test_merger_turns.py` `tests/test_cli.py`, then
`tests/test_codex_queue.py` `tests/test_legacy_wake_requeue.py`.

## Fifth correction round

Sol's review of `134fbffc` returned correction `faaeae92` with two
Important findings.

**C02c -- a completed target after a proven crash-then-settle sequence
was refused as CAS_DRIFT.** `_finish` recognized only `pending` and a
`delivered`/`admitted` state bound to the exact identity; every other
state -- including a target that progressed all the way to `completed`
via an ordinary, unrelated review settlement while this operation was
mid-flight (made likelier by the new 60-second adoption horizon) --
fell into the catch-all `CAS_DRIFT` refusal. That treats genuine forward
progress as conflicting ownership: no receipt is ever produced, and the
idempotent operation is stuck permanently unfinished despite the
underlying work having actually succeeded.

Fixed by adding one new branch to `_finish`, for exactly `state ==
"completed"`, which never trusts the terminal state alone. **The
"applicable proof" this project now accepts is two immutable facts,
both required, mirroring exactly how `completed_turn_stall.py` and
`legacy_wake_requeue.py` already read exact-identity dispatch/admission
and settled-verdict evidence:**

1. The wake row's OWN historical binding -- its current `thread_id`/
   `generation`, falling back to the receipt-time `dispatch_thread_id`/
   `dispatch_generation` when the current binding was never set -- equals
   `expected.thread_id`/`expected.generation` exactly. This is the same
   binding proof `legacy_wake_requeue.py` requires before treating a row
   as this exact request's own.
2. A `submitted_verdicts` row exists for `event_id = target_event_id`
   (never any other event or candidate), `reviewed_thread_id =
   expected.thread_id`, `reviewed_generation = expected.generation`, and
   `state = 'settled'` -- a genuinely concluded review for this EXACT
   wake under this EXACT reviewer identity, not merely "some settled
   verdict exists somewhere." (The `reviews` table carries no
   thread/generation columns in this schema, so it cannot independently
   prove the exact-identity binding half of this evidence and is not
   used as a standalone proof source here.)

When both hold, `_finish` finalizes the ORIGINAL delivery result --
`delivered=True`, `redelivered=False`, `redeliver_reason =
"completed_with_settled_verdict"` -- with one receipt and no resend, via
the exact same `_record_receipt` fence as every other outcome. When
either fails -- no settled verdict at all, a settled verdict for a
*different* event, or one bound to a *different* thread/generation --
this refuses a new, distinct reason code, `COMPLETION_UNPROVEN`, with
zero writes: the intent stays open (no receipt), exactly like every
other unresolved outcome in this module. Every other unexpected state
still falls through to the pre-existing `CAS_DRIFT` catch-all unchanged.

Tests: a completed target with a matching settled verdict finalizes with
one receipt and zero delivery calls; a completed target with NO settled
verdict at all refuses `COMPLETION_UNPROVEN` with the intent preserved;
and a completed target whose only settled verdict belongs to a different
event, or to the right event under a different generation, still
refuses `COMPLETION_UNPROVEN` rather than satisfying replay.

**C02d -- the CLI treated `in_progress` as success.**
`_wake_reconcile_terminal_turn` exited 0 whenever `redelivered` was
false, which the new `in_progress` outcome (added while closing the
C02a gaps) satisfies by construction -- so a concurrent or recent-crash
retry that legitimately deferred to a still-live creator printed a
pending, unfinished state and still exited 0, letting shell automation
mistake it for a completed repair.

Fixed with one explicit check before the existing exit-code logic:
`kind == "in_progress"` now always exits 1, regardless of
`redelivered`/`delivered` (both false by construction for this kind).
`reconciled_no_pending` and a proven delivery are unaffected and remain
exit 0; an attempted-but-unproven delivery remains exit 1. The `--json`
payload is unchanged for every kind, so `in_progress`'s `target_event_id`
stays visible for an operator or script deciding whether to retry (see
the CLI section above).

Tests in `tests/test_cli.py`, all through the real
`cli._wake_reconcile_terminal_turn` handler over a real
`MergerTurnService`/`CodexMerger`/owner-only `CodexQueueDelivery`:
`reconciled_no_pending` exits 0; a proven delivery exits 0; an attempted
delivery that is never actually proven (the owner accepts the start but
no matching new turn ever appears) exits nonzero; and a durably-fresh,
pre-seeded intent (simulating another process genuinely still working)
yields `in_progress`, exits nonzero, and writes no receipt.

Verification for this round: `tests/test_terminal_turn_reconcile.py`
grew from 43 to 47 collected tests; `tests/test_cli.py` gained four new
tests (five `wake_reconcile_terminal_turn` tests total, all passing).
Final foreground, pgrep-guarded sequential runs unchanged in shape.

## Activation compatibility: schema 93 -> 94 -> 95

Operator note on INFRA-320 (2026-09-13T21:10Z): the live managed database is
at schema 95 -- an emergency runtime applied migrations 94 (2026-09-13 05:15)
and 95 (13:22) plus, earlier, its own 0084 that added three nullable columns
to `handoff_execution_permits` (accepted lineage carries no 0084 at all) --
while accepted lineage stopped at 0093, and
`RuntimeActivator` refuses any checkout whose migration maximum differs from
the live schema (`activation.checkout_migration_max`).

This candidate carries exactly one compatible lineage, ordered 93 -> 94 -> 95:

- `0094_unavailable_sol_replacements.sql`: the `unavailable_sol_replacements`
  table and its partial unique index, byte-for-byte the shape production
  holds (INFRA-321's table; its behavior is not carried or accepted here).
- `0095_managed_writer_freezes.sql`: the `managed_writer_operations` and
  `managed_writer_freezes` tables and indexes (the INFRA-302 rotation
  follow-up's tables; its behavior is not carried or accepted here).
- The three permit columns (`adapter_name`, `enforcement_ready_at`,
  `first_action_class`) production already carries are converged by a
  code-owned compatibility step for version 95
  (`db._carry_handoff_permit_columns`, run by the migration runner
  immediately before the 0095 SQL; Sol correction 30cf7b7d). A supported
  predecessor may sit at accepted 93 or 94 WITH those columns (the
  emergency 84 applied earlier, its ledger row 84 preserved) or WITHOUT
  them: the step validates every existing column against the nullable,
  default-less `TEXT` shape production holds, adds only the missing ones
  inside one immediate transaction, refuses an incompatible definition with
  `MigrationIncompatible` before any write (ledger, table, data, and the
  already-committed 0094 objects untouched), and is a no-op on replay, so
  interrupted or repeated upgrades converge on one shape without duplicate
  columns or ledger manipulation.

No accepted runtime code reads or writes these objects. The migration runner
applies only versions above the ledger's maximum, so against the live
schema-95 database this lineage applies nothing; a fresh database builds the
same schema. Verified: a read-only backup of the live database opens under
this lineage at schema 95 with `integrity_check == ok`, zero migrations
applied, and zero writes; a fresh database built from this checkout shows no
object or DDL-text difference against the live schema; `checkout_migration_max`
reports 95, matching the live database, so the ordinary managed post-merge
activation boundary admits the artifact.
