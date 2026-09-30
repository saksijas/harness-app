# INFRA-376 candidate notes

Standardize atomic event transitions and replay-safe outbox handling.

## Summary

The transaction-and-retry contract the issue asks for already existed in
two shapes -- journal-is-the-aggregate CAS (`account_switch`,
`response_watchdog`) and row-state outbox CAS (`control_operations`,
`lead_assignments`, `lead_outbox`, `lead_wakes`, `lead_intake`). What was
missing was one shared per-aggregate journal reader and revision helper
(three copies of row -> `EventRecord`, two independent CAS bodies over the
same idea), two-connection proofs for the watchdog's `switch_intended`/
`capacity_wait` transitions and the correction outbox's ack path, and the
standard written down. No new table, no new state field, no broker, no
rename of the watchdog's ~90 `known_count` sites.

## Slices

* **Slice A** (`src/hermes_orchestrator/events.py`, `tests/test_events.py`;
  commit `3502be26` on
  `hermes-orchestrator-issue-INFRA-376`/`feature/infra-376`) -- adds
  `record_from_row`, `EventStore.for_aggregate`, `EventStore.revision`,
  `AggregateRevisionConflict`, `EventStore.require_revision`. `list_after`
  now uses `record_from_row` too. Read-only reader plus a check; no writes
  of its own.
* **Slice B** (`src/hermes_orchestrator/account_switch.py`,
  `src/hermes_orchestrator/response_watchdog.py`,
  `tests/test_response_watchdog.py`; commit `f8144cf2` on
  `feature/infra-376`) -- `account_switch._cas_switch_revision` now calls
  `EventStore.require_revision` and maps `AggregateRevisionConflict` to
  `account_switch._SwitchSettled` (terminal) or
  `AccountSwitchRefused("stale_phase")` (otherwise), same outcomes as
  before. `response_watchdog.ResponseWatchdog._watchdog_events` and
  `_remediation_events_on` now read through `self._events.for_aggregate`;
  `_row_to_event` is deleted. `_snapshot_stale` keeps comparing
  `known_count` (decision D1) -- only its reader moved.
* **Slice C** (`src/hermes_orchestrator/lead_outbox.py`,
  `src/hermes_orchestrator/cli.py`,
  `tests/test_lead_outbox_ack_transitions.py`; commit `3d9b8c0e` on
  `feature/infra-376`) -- `LeadCorrectionOutbox.acknowledge_in(connection,
  correction_id, *, observed_count, payload_sha256) -> bool` reads the
  identity (declared count, payload digest) on the caller's own
  `BEGIN IMMEDIATE` connection, so the row a confirmation is checked
  against is the row the CAS updates; returns `True` only when this call
  moved `pending -> acknowledged` and appended
  `lead_correction.acknowledged`. `acknowledge_with_outcome` wraps it in
  `transaction()` and returns `(LeadCorrection, acknowledged_now)`.
  `acknowledge` is unchanged in signature, now backed by
  `acknowledge_with_outcome`. `hermes-command ack_correction`
  (`cli.py:12533`) gains `"acknowledged_now": bool` in its JSON response
  (`cli.py:12537-12542`).
* **Slice D** (`docs/atomic-transitions.md`, `docs/review-contract.md`,
  this file; commit `d413a648` on `feature/infra-376`, corrected by the
  pre-submission critique fixes on top) -- `docs/atomic-transitions.md`
  plus a one-sentence pointer to it in `docs/review-contract.md`'s
  preamble (not section 1: see D4).

## Decisions (D1-D5)

* **D1 -- watchdog revision representation.** Kept `known_count` (an event
  count) as the watchdog's expected revision; documented as equivalent to
  a sequence-based revision for an append-only aggregate the writer wholly
  owns. Renaming the ~90 `known_count` sites to a sequence-based
  `known_revision` was rejected: a large mechanical diff with no
  behavioural gain in this issue.
* **D2 -- outbox path.** `LeadCorrectionOutbox`, not `LeadAssignments`: it
  is the outbox the INFRA-370 live scenario retries, it is named in the
  issue, and its `acknowledge` was the demonstrated duplicate of
  `control_operations.acknowledge`/`lead_assignments.acknowledge_in` with
  no existing two-connection ack/deliver proof.
* **D3 -- `ack_correction` response shape.** Added `acknowledge_in -> bool`
  (mirroring `lead_assignments.acknowledge_in`) plus an `acknowledged_now`
  field in the CLI JSON, instead of changing the frozen `LeadCorrection`
  record. The MCP tool contract and `LeadCorrection` are unchanged; only
  the CLI response gained a field.
* **D4 -- where the standard lives.** `docs/atomic-transitions.md`, plus
  one pointer sentence in `docs/review-contract.md`'s preamble. The
  pointer sentence cannot live inside section 1 itself: section 1 is
  packaged verbatim into `prompts/review-contract.md`
  (`tests/test_review_contract.py::test_packaged_contract_asset_stays_in_sync_with_the_docs_sections`),
  and `prompts/review-contract.md` is deliberately left untouched by this
  slice, so no INFRA-304 packaging regeneration is triggered.
* **D5 -- helper placement.** Methods on `EventStore` in `events.py`
  (`for_aggregate`, `revision`, `require_revision`), not free module-level
  functions taking an executor. `account_switch`'s call sites keep their
  existing module-level wrapper names (`_switch_events_on`,
  `_switch_revision`, `_cas_switch_revision`), now one-line delegations to
  the `EventStore` methods.

## Review contract section 1, changed operations

### `account_switch._cas_switch_revision`

* **Entry point.** Every one of the 23 call sites inside
  `with self._database.transaction()` across `account_switch.py`
  (unchanged by this slice; verified with
  `grep -n '_cas_switch_revision(' src/hermes_orchestrator/account_switch.py`,
  which also matches the `def _cas_switch_revision(` line itself).
* **State change.** Unchanged: state + `account_switch.*` event committed
  together in the caller's transaction.
* **Identity/revision.** `events[-1].sequence` (`0` if none) --
  `EventStore.revision`, checked via `EventStore.require_revision` on the
  connection already holding `BEGIN IMMEDIATE`.
* **Retry/recovery.** Equal revision -> returns the (identical) current
  events, caller proceeds. Moved to a terminal event ->
  `account_switch._SwitchSettled` (zero-write replay/loser outcome). Moved
  otherwise -> `AccountSwitchRefused("stale_phase")`, zero writes. Both
  outcomes are unchanged from before Slice B; only the re-read/compare
  mechanics moved into the shared helper.
* **Refusal.** `AccountSwitchRefused("stale_phase")`, zero writes.

### `response_watchdog.ResponseWatchdog._record_switch_intent`,
`_record_capacity_wait`, `_record_limit`

* **Entry point.** `cli._response_watchdog_tick` (`cli.py:6815`) ->
  `response_watchdog.build_response_watchdog(...).tick()` (production
  composition; `build_response_watchdog` and `ResponseWatchdog.tick` in
  `response_watchdog.py`).
* **State change.** One `response_watchdog.inspected` event (plus a
  remediation intent event for `_record_switch_intent`, or a capacity row
  for `_record_limit`) in one `BEGIN IMMEDIATE`, via
  `ResponseWatchdog._append_in` (unchanged).
* **Identity/revision.** Correlation id, `known_count` (D1), the seat's
  account epoch (`_seat_snapshot_on`), `open_switch_for_cell_in`, the
  remediation id. `_snapshot_stale` still compares `known_count` to
  `len(self._watchdog_events(correlation_id))`, but that reader is now
  `self._events.for_aggregate(self._database, "response_watchdog",
  correlation_id)` instead of the deleted `_row_to_event` inline mapper.
* **Retry/recovery.** Zero writes and `None` on a stale snapshot; the next
  tick re-reads and retries. `_record_capacity_wait` re-checks
  `open_switch_for_cell_in` inside its own transaction so a competing
  switch committed between the snapshot and the write is never
  misrecorded as capacity-unavailable.
* **Refusal.** Silent zero-write `None` (not a typed exception) -- the
  watchdog's own idiom, unchanged by this slice.

### `LeadCorrectionOutbox.acknowledge` (via `acknowledge_in` /
`acknowledge_with_outcome`)

* **Entry point.** `hermes-command ack_correction` (`cli.py:12533`).
* **State change.** `lead_corrections.state` `pending -> acknowledged` plus
  `lead_correction.acknowledged` (payload: `project_key`, `issue_id`), in
  one transaction (`lead_outbox.py:550-620`).
* **Identity/revision.** Correction id (row lookup), declared packet
  count, payload sha256 -- read on the caller's own `BEGIN IMMEDIATE`
  connection inside `acknowledge_in`, then `UPDATE ... WHERE
  correction_id = ? AND state = 'pending'` with `rowcount == 1` as the
  CAS.
* **Retry/recovery.** A same-identity replay (already acknowledged) or a
  losing connection in a two-writer race returns `False` from
  `acknowledge_in` with zero further writes; `acknowledge_with_outcome`
  still returns the current durable `LeadCorrection`, and
  `ack_correction`'s JSON reports `acknowledged_now: false`.
* **Refusal.** Unknown id -> `KeyError`. Count or digest mismatch ->
  `CorrectionConfirmationRefused`. Both raised before any write.

## Tests

* **Slice A** (`tests/test_events.py`; commit `3502be26` on
  `feature/infra-376`):
  `test_record_from_row_matches_the_real_events_projection`,
  `test_for_aggregate_returns_only_that_aggregates_events_in_sequence_order`,
  `test_for_aggregate_sees_writes_made_earlier_in_the_same_open_transaction`,
  `test_revision_of_an_aggregate_with_no_events_is_zero`,
  `test_revision_is_the_newest_events_sequence`,
  `test_require_revision_passes_on_a_same_revision_replay`,
  `test_require_revision_raises_when_the_aggregate_moved`,
  `test_two_connections_racing_require_revision_exactly_one_writer_wins`.
  `uv run pytest tests/test_events.py -q`: 25 passed (the whole file).
* **Slice B** (`tests/test_response_watchdog.py`; commit `f8144cf2` on
  `feature/infra-376`):
  `test_two_connections_racing_switch_intent_commit_one_intent`,
  `test_competing_switch_on_second_connection_never_records_capacity_wait`,
  `test_crash_inside_record_limit_leaves_no_capacity_row_and_no_event`.
  `uv run pytest tests/test_response_watchdog.py -q`: 103 passed (the
  whole file, including these three; `test_merger_prompt.py::
  test_prompt_is_one_operational_paragraph` is the only pre-existing
  failure elsewhere in the suite and is unrelated to this file).
* **Slice C** (`tests/test_lead_outbox_ack_transitions.py`; commit
  `3d9b8c0e` on `feature/infra-376`; all six tests drive the production
  `hermes-command ack_correction` entry point on independent
  `Database.open` connections):
  `test_two_connections_acknowledging_one_correction_commit_one_event`,
  `test_ack_started_while_a_winner_holds_the_write_lock_reports_its_outcome`,
  `test_same_identity_replay_is_harmless_and_reports_not_acknowledged_now`,
  `test_crash_between_ack_update_and_event_leaves_the_correction_pending`,
  `test_delivery_committed_before_a_crashed_notification_is_still_offered`,
  `test_lost_ack_response_replay_returns_the_acknowledged_record_unwritten`.
  `uv run pytest tests/test_lead_outbox_ack_transitions.py -q`: 6 passed
  (the whole file; 31 passed combined with `tests/test_events.py` in one
  run).

## Search record (review contract section 5)

* **Analogous mechanism search.** `EventStore.for_aggregate` /
  `record_from_row` replaces three separate row -> `EventRecord` mappers:
  `EventStore.list_after`'s inline mapper, `account_switch
  ._switch_events_on`'s inline mapper, and `response_watchdog
  ._row_to_event` (deleted on the Slice B branch). All three selected the
  identical column projection (`sequence, event_id, occurred_at,
  event_type, aggregate_type, aggregate_id, correlation_id, actor,
  payload_json`) and built the same `EventRecord`.
* **What was deliberately NOT wrapped.** The row-state outbox
  "`UPDATE ... WHERE id = ? AND state = <expected>`, check `rowcount`,
  append the event in the same transaction" idiom is byte-alike across
  `control_operations.acknowledge`, `lead_assignments.acknowledge_in`,
  `lead_outbox.acknowledge_in` (new home of the body previously inline in
  `acknowledge`), and `lead_wakes.mark_signaled`/`mark_delivered`. It was
  not extracted into a shared helper: each differs only in table, state
  names, and the event appended, and wrapping it would hide the exact SQL
  the review contract asks reviewers to see. `docs/atomic-transitions.md`
  section 6 records this explicitly so a future reviewer does not
  re-propose the wrapper.

## Caveats

* Slices A-D are all committed on `feature/infra-376` in this worktree
  (`3502be26`, `f8144cf2`, `3d9b8c0e`, `d413a648`, plus the pre-submission
  critique fixes on top). `docs/atomic-transitions.md` and this file cite
  `response_watchdog.py` reference implementations by function name, not
  by line number, since line numbers drift across slices; names are
  verified with `grep` against this worktree's working tree, and each is
  marked where it exists only on `feature/infra-376`, not yet on `main`.
* `docs/atomic-transitions.md` plus the one-sentence pointer in
  `docs/review-contract.md`'s preamble are the durable Slice D additions;
  `prompts/review-contract.md` was intentionally left untouched (D4) --
  the pointer had to move out of `docs/review-contract.md` section 1
  because that section is packaged verbatim into
  `prompts/review-contract.md`, and the pointer sentence is not part of
  the packaged operative contract.
* `EventStore.require_revision` currently has exactly one caller,
  `account_switch._cas_switch_revision` (verified with
  `grep -rn 'require_revision(' src/hermes_orchestrator/*.py`). It is the
  standard for a new journal-is-the-aggregate handler to adopt, not a
  pattern already spread across multiple callers.
* `LeadCorrectionOutbox.acknowledge` has no caller left under `src/`
  after Slice C (verified with `grep -rn 'outbox\.acknowledge(' src/`
  and `grep -rn '\backnowledge(' src/hermes_orchestrator/*.py`); every
  production path now goes through `acknowledge_with_outcome` /
  `acknowledge_in`. It is kept, unchanged, as the compatibility entry
  point several existing tests (`tests/test_lead_outbox.py`,
  `tests/test_orientation.py`, `tests/test_ci_settlement.py`,
  `tests/test_cli.py`, `tests/test_execution_occupancy.py`) still call
  directly. No code change.
* `tests/test_response_watchdog.py::
  test_two_connections_racing_switch_intent_commit_one_intent` still
  calls `ResponseWatchdog._record_switch_intent` directly on two
  `Database.open` connections synchronized with a `threading.Barrier`,
  rather than racing through the production `tick()` entry point.
  Reworking it to race through `tick()` was evaluated and rejected:
  `tick()` (`response_watchdog.py`) takes no per-delivery scope -- one
  call processes every outstanding row it finds, in `published_at`
  order, inside a single connection. Two connections racing via `tick()`
  would therefore both attempt the SAME earlier-published delivery
  first, which reproduces the existing race but through a noisier call
  site, and whichever connection's `tick()` reaches the later delivery
  second would take `_record_switch_intent`'s sibling `_record_switch_join`
  path (the "next tick joins it instead" branch already commented in
  `_record_switch_intent`) rather than racing at all for that second
  delivery. Isolating one delivery per connection through `tick()` alone,
  without reaching back into the same private method to synchronize the
  barrier, was not achievable cleanly with the existing `_make_watchdog`
  seeding. The direct call already exercises the real compare-and-set
  body under a genuine two-connection, two-writer race, which is the
  property this test proves; kept as is.
