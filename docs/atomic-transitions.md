# Atomic event transitions and replay-safe outbox handling

The standard behind [INFRA-376](https://linear.app/jo-solutions/issue/INFRA-376).
Two existing shapes already implement it; this document names them and the
shared reader factored out of them, so a new handler copies a reference
rather than reinventing the compare-and-set. It is not a new mechanism: no
broker, no generic "transition" function, no new table.

Some names below exist only on `feature/infra-376`, not yet on `main`.

## 1. Identity and expected revision

Every transition needs a stable identity and the revision the caller's
decision was derived from, checked against durable state at write time.

* **Journal-is-the-aggregate CAS.** The aggregate has no row of its own;
  its event journal IS the aggregate, and its revision is the newest
  `events.sequence` among its own events (`0` with no events yet).
  `EventStore.revision` (`src/hermes_orchestrator/events.py`, added on the
  Slice A branch, commit `3502be26`) computes it from a list of
  `EventRecord`; `EventStore.for_aggregate` (same commit) is the reader.
  Two callers hold this shape today: `account_switch._cas_switch_revision`
  (revision = `events[-1].sequence`, `0` if none) and
  `response_watchdog.ResponseWatchdog._snapshot_stale` (revision =
  `known_count`, an event count -- see the D1 note below).
* **Row-state outbox CAS.** The row itself carries state (`pending`,
  `acknowledged`, ...); identity is the row's primary key plus whatever the
  caller must confirm before transitioning it (a declared count, a payload
  digest). `LeadCorrectionOutbox.acknowledge_in`
  (`src/hermes_orchestrator/lead_outbox.py:550`) is the reference: it reads
  the correction's `declared_count`/`payload_sha256` and compares them to
  the caller-supplied `observed_count`/`payload_sha256` before touching the
  row.

Pick the shape that matches what already owns the data: an append-only
journal with no row of its own uses the first; a row with explicit state
uses the second. Do not add a third shape without a new demonstrated
duplication.

## 2. The transition

Re-read the current state and check it, inside `Database.transaction()`,
in the same `BEGIN IMMEDIATE` that appends the event or advances the row.
The loser -- the second writer to reach this transaction after the first
committed -- returns the recorded outcome (if the transition is now
terminal or already applied) or raises/returns a typed conflict, never a
generic exception and never a second write.

* **Journal shape.** `EventStore.require_revision(connection,
  aggregate_type, aggregate_id, expected)` (`events.py`, Slice A) re-reads
  `for_aggregate` on the caller's own open connection -- so it must be
  called after `BEGIN IMMEDIATE` has taken the write lock, inside the same
  `with database.transaction()` block the caller's own write happens in --
  and raises `AggregateRevisionConflict` (carrying the fresh `current`
  read) if the revision moved. `account_switch._cas_switch_revision`
  (Slice B, `feature/infra-376`) is the reference caller: it calls
  `require_revision`, and on `AggregateRevisionConflict` maps to
  `account_switch._SwitchSettled` when the fresh read is terminal (a
  zero-write replay outcome) or to `AccountSwitchRefused("stale_phase")`
  otherwise. `response_watchdog.ResponseWatchdog._watchdog_events` and
  `_remediation_events_on` (Slice B, same branch) now read through
  `EventStore.for_aggregate` too, but the watchdog does not call
  `require_revision`: `_snapshot_stale` keeps comparing `known_count`
  (decision D1, see section 6) -- an event count is an equivalent revision
  for an append-only aggregate the writer wholly owns, and renaming the
  watchdog's ~90 `known_count` sites was rejected as a large mechanical
  diff with no behavioural gain.
* **Row shape.** `LeadCorrectionOutbox.acknowledge_in` reads the identity
  row on the caller's connection, checks it, then issues `UPDATE
  lead_corrections SET state = 'acknowledged', ... WHERE correction_id = ?
  AND state = 'pending'` and checks `cursor.rowcount == 1` before appending
  `lead_correction.acknowledged` in the same transaction
  (`lead_outbox.py:550-620`, Slice C, commit `3d9b8c0e`).
  `rowcount != 1` returns `False` with zero further writes -- this is the
  same eight-line idiom `control_operations.acknowledge`,
  `lead_assignments.acknowledge_in` and `lead_wakes.mark_signaled` /
  `mark_delivered` already use; see section 6 on why it was not wrapped in
  a shared helper.

State and event (or row-state and event) commit together, in the one
transaction. There is never a window where one is durable and the other is
not.

## 3. Deliver after commit

Listeners are a signal, not the durable record. `LeadCorrectionOutbox`
calls `notify` (`lead_outbox.py:494`) after the transaction that changed
the row has already committed, and swallows listener exceptions: a
listener crashing after commit must never look like the transition itself
failed. The durable row is what a restart, a sweep, or another connection
trusts.

* `LeadCorrectionOutbox.pending()` is the durable sweep a fresh connection
  reads to find work a crashed or slow listener never got to.
  `LeadIntakeRouter.tick` re-announces `CORRECTION_READY` from that sweep,
  not from the notification.
* A transport receipt is not a semantic acknowledgment. The correction
  outbox's own `ack_correction` path is the proof: the lead can lose the
  response to its own `ack_correction` call, replay it, and get back the
  already-acknowledged record with zero new writes (section 5, "Duplicate
  or replay").

## 4. External effects

Persist intent first -- durably, as a claim the identity check above can
find on replay -- then perform the external effect, then reconcile the
observed receipt against that intent. Never hold a database transaction
open across external I/O: the transaction that records intent commits
before the external call starts.

The worked example is `response_watchdog.ResponseWatchdog._maybe_nudge`
(present on `main`; confirmed with `grep -n "def _maybe_nudge"
src/hermes_orchestrator/response_watchdog.py`), paired with
`_settle_nudge_attempt`. `_maybe_nudge` commits a `nudge_intended` outcome
-- carrying a stable `nudge_claim_id` (a sha256 digest of the correlation
id and attempt number) -- in one transaction, and only then calls
`ManualIntakeSignal.send`, outside any open transaction.
`ManualIntakeSignal.send` itself dedups a replay against its own durable
`lead_intake_deliveries` row for that claim id, so re-entering
`_maybe_nudge` after a crash -- before the send, mid-flight, or after a
confirmed receipt -- converges on exactly one external envelope rather
than assuming the send did or did not happen. `_settle_nudge_attempt`
reads the receipt back (`_intake_receipt`) rather than trusting the call's
return value, and a transport error after the liveness check is settled
`retry_nudged` with `receipt_observed=False` -- never re-sent
speculatively.

## 5. Test shapes a new handler owes

Per `docs/review-contract.md` section 2, drive every case through the
production entry point (the CLI command or the tick that composes the real
types), not the bare method:

* **Normal success.** The entry point produces exactly the stated row/event
  changes.
* **Duplicate or replay.** The identical input a second time is a no-op:
  same result, zero new writes. `LeadCorrectionOutbox.acknowledge_in`
  returns `False`; the caller (`acknowledge_with_outcome`,
  `lead_outbox.py:627`) still returns the durable record.
* **Competing mutation.** Two independent `Database.open` connections (not
  two threads sharing one `Database`), released by a `threading.Barrier` so
  both reach `BEGIN IMMEDIATE` at once: exactly one commits the transition
  and its event; the loser gets the typed refusal/`False`/
  `AggregateRevisionConflict` with zero writes on its own connection. See
  `tests/test_events.py::test_two_connections_racing_require_revision_exactly_one_writer_wins`
  (Slice A) and
  `tests/test_lead_outbox_ack_transitions.py::test_two_connections_acknowledging_one_correction_commit_one_event`
  (Slice C) for the pattern;
  `tests/test_control_operations.py::test_permanent_dedup_survives_concurrent_recorders_across_connections`
  is the pre-INFRA-376 precedent it mirrors.
* **Interrupted external action / crash before commit.** Force an
  exception between the row/event write and COMMIT (monkeypatch the
  write, or raise from inside `EventStore.append`): after rollback,
  neither the row nor the event exists; a following call performs the
  transition exactly once. See
  `tests/test_lead_outbox_ack_transitions.py::test_crash_between_ack_update_and_event_leaves_the_correction_pending`.
* **Crash after commit, before notification.** Commit the transition, then
  raise from the listener: a fresh `Database` still finds the committed
  row/event, and the durable sweep (`pending()`, the intake router's own
  tick) still delivers it. See
  `tests/test_lead_outbox_ack_transitions.py::test_delivery_committed_before_a_crashed_notification_is_still_offered`.
* **Lost delivery response / replay returns the recorded outcome.** The
  caller never learns whether its own write committed (crash, timeout);
  replaying the same call returns the already-recorded outcome with zero
  new writes, not a second attempt. See
  `tests/test_lead_outbox_ack_transitions.py::test_lost_ack_response_replay_returns_the_acknowledged_record_unwritten`.

## 6. Why the row-state idiom was not wrapped

`Database.transaction()` + `EventStore.append` + the `UPDATE ... WHERE
state = ?` / `rowcount` idiom already is the standard for row-state
outboxes. The eight-line body is byte-alike across
`control_operations.acknowledge`, `lead_assignments.acknowledge_in`,
`lead_outbox.py`'s `acknowledge_in`, and `lead_wakes.mark_signaled` /
`mark_delivered`, but each differs only in table, state names, and the
event it appends -- wrapping it would add a layer and hide the exact SQL
the review contract asks reviewers to see. `EventStore.for_aggregate` is
the one genuinely shared mechanic: it replaces three separate
row-to-`EventRecord` mappers (`EventStore.list_after`'s inline mapper,
`account_switch._switch_events_on`'s inline mapper, and
`response_watchdog._row_to_event`, deleted on the Slice B branch) with one,
via `record_from_row` (`events.py`, Slice A).
