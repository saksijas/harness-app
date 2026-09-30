# INFRA-238: coalesce channel confirmation with fallback Stop-hook offer

## The race (Part 1)

A packet (wake, correction, assignment, or control op) can reach a
lead through two independent paths: the dedicated `hermes-control`
channel (ack via MCP `hermes_acknowledge_intake` ->
`channel_hub.ChannelHub._acknowledge`) and the Stop-hook fallback poll
(`hermes-orchestrator intake-poll` -> `lead_intake.LeadIntakePoll.next_offer`).
Confirming the channel delivery settled the assignment/control-op
ledgers and (for `HERMES_WORK_READY`) the wake row, but two gaps let
the SAME packet surface again through the fallback before the daemon's
next repair tick:

- `LeadIntakePoll.next_offer` selected every `lead_terminal_wakes` row
  for the session with no filter on `state`, unlike the
  correction/assignment/control-op queries, which already filtered on
  `pending`/`published`.
- `ChannelHub._acknowledge` settled the source ledger but never
  touched the matching `lead_intake_deliveries` row, so an
  already-leased (`offered`) or not-yet-leased offer for the same
  `(kind, packet_id, session)` stayed live until `LeadIntakeRouter.tick()`'s
  low-frequency repair pass caught up.

## The two fixes

1. `lead_intake.py::LeadIntakePoll.next_offer` now filters
   `lead_terminal_wakes` on `state = 'pending'`, exactly like the other
   three candidate kinds.
2. `channel_hub.py::ChannelHub._acknowledge` now supersedes, in the
   SAME transaction that settles the source row, any
   `lead_intake_deliveries` row for the exact `(kind, packet_id,
   session_id)` that is not already `delivered` or `superseded`. The
   reverse order (offer acknowledged first, channel confirms later) is
   a guarded no-op: the supersede `UPDATE` only touches non-terminal
   rows, so it never overwrites an already-`delivered` row and never
   errors.

Together: whichever path confirms a packet first, the other path's
next look finds nothing to offer.

## Part 2: the unconfirmed-channel-event fallback

Incident: a correction was published to the exact active session
after the lead reported idle; the channel event reached `published`,
but Claude Code never surfaced or acted on it, and the passive cmux
metadata announcement (`set-status`/`notify`) went unnoticed too. The
lead stayed idle until a human ran `intake-signal` by hand.

Fix: `ChannelHub.fallback_stalled_channel_events()` (wired into the
daemon's existing maintenance tick, right after `publish_pending()` in
`cli.py::_run_daemon`'s `_maintenance()`) finds every `channel_events`
row still `published` after `fallback_after_seconds` (constant
`CHANNEL_EVENT_FALLBACK_SECONDS = 90.0`, injectable via the
`ChannelHub(..., fallback_after_seconds=...)` constructor argument for
tests) and, for each one whose session is an exact live, idle, bound
lead, invokes `lead_intake.ManualIntakeSignal.send()` -- the SAME code
path `hermes-orchestrator intake-signal` uses -- exactly once.

- **Idleness** reuses `lead_wakes.seat_is_idle` (extracted from the
  private `LeadTerminalWakes._seat_is_idle`, which now delegates to
  it) and `lead_children._bound_cell`, never a second definition. One
  addition: `seat_is_idle` gained an optional
  `exclude_channel_event_id` parameter (default `None`, so every
  existing caller is unchanged). Without it, the very channel event
  under evaluation -- still merely `published`, never confirmed --
  would count as its own "the seat already started a turn" evidence,
  and the fallback could never fire for the exact case it exists to
  catch. Excluding only that one row leaves every other channel event
  and assignment fully in evidence, including a genuinely newer
  turn-starting input that correctly keeps a busy seat closed.
- **The one-shot** is recorded durably as `events` rows keyed off the
  exact `channel_events.event_id` (see "Correction be58e3ca" below for
  the atomic claim/completion design as reworked). No new table,
  column, migration, or state value: the pre-existing `events` ledger
  already carries an open `event_type` vocabulary (every feature in
  this codebase adds its own label there, e.g. `channel.closed`,
  `lead_wake.committed`), so this reuses exactly that mechanism.
- **Coalescing with Part 1**: the fallback never marks the channel
  event itself confirmed on success (typing the envelope is not the
  lead's acknowledgement -- exactly like the operator's manual
  signal), so a later genuine channel confirmation still lands and
  settles the source packet through the existing `_acknowledge` path
  -- now additionally arbitrated against an in-flight fallback, see
  below.

## Correction be58e3ca: atomic claim, and ack-vs-fallback arbitration

Sol reviewed the first candidate (3a28a8f) and found the one-shot claim
was check-then-append across separate statements, with no
compare-and-swap against `channel_events.state`:

- (a) two overlapping `fallback_stalled_channel_events()` calls could
  each observe "not yet claimed" and both proceed to inject.
- (b) `_acknowledge` could ACK and settle a channel event's packet
  *after* the fallback's claim but *before* its awaited
  `ManualIntakeSignal.send()` actually reached the terminal -- the
  channel path would think the packet delivered while the typed
  injection was still about to land, i.e. two effective paths for one
  packet.

Reworked, using only existing durable state (still no new table,
column, state value, or protocol kind):

- **`ChannelHub._claim_fallback(event_id)`** now runs ONE
  `BEGIN IMMEDIATE` transaction (`Database.transaction()`) that (i)
  compare-and-swaps `channel_events.updated_at` under
  `WHERE event_id = ? AND state = 'published'` -- if a racing genuine
  ACK already moved the row away from `published`, `rowcount != 1` and
  the claim is refused outright, no injection follows; (ii) checks for
  a **deterministic claim id** (`f"fallback-claim:{event_id}"`, via
  `_fallback_claim_event_id`) inside that SAME transaction -- since
  `events.event_id` is `UNIQUE`, a second claimant's `INSERT` is
  refused by the existence check and, belt-and-braces, an
  `sqlite3.IntegrityError` on the insert itself is also treated as
  losing. Only a caller that wins both steps commits the claim and
  returns `True`; every other outcome touches nothing and returns
  `False`. Because this whole sequence runs inside one transaction on
  the single shared connection, no other writer (another overlapping
  scan, or `_acknowledge`) can act between the CAS and the claim
  insert.
- **`ChannelHub._record_fallback_done(event_id, refused=...)`** appends
  a second deterministic-id event (`f"fallback-done:{event_id}"`, via
  `_fallback_done_event_id`) once `send()` resolves either way:
  `event_type="channel_event.fallback_signalled"` on success,
  `"channel_event.fallback_refused"` on `IntakeRefused`. "In flight" is
  now precisely: the claim event exists and the done event does not.
- **`ChannelHub._acknowledge`** now checks
  `_fallback_in_flight(connection, event_id)` first thing inside its
  own transaction, before the `channel_events` CAS to `'acked'`. If
  in-flight, it returns
  `{"op": "ack_refused", "event_id": ..., "reason": "fallback_in_flight"}`
  and settles nothing. Once the completion marker exists, a
  resubmitted ACK proceeds and settles normally -- that is the lead
  consuming the one typed envelope, not a second winner. An ACK that
  arrives *before* any claim wins as before (Part 1's existing
  behavior); the fallback's own claim CAS then fails on its next scan,
  making the fallback a no-op.

Whichever of the two transactions (the fallback's claim, or an
incoming ACK) commits first is the sole durable arbiter; there is no
reliance on asyncio scheduling or an in-process lock for correctness
(the requirement text's optional in-process guard was judged
unnecessary given the durable arbitration above and was not added, to
avoid a second, redundant source of truth).

## Tests

- `tests/test_lead_intake.py::TestChannelConfirmationCoalescesWithTheFallbackOffer`
  - `test_channel_confirmed_packet_is_never_offered_by_the_next_stop_hook_poll`
  - `test_offer_acknowledged_then_a_later_channel_confirm_is_a_no_op`
  - `test_an_unconfirmed_work_ready_wake_is_still_offered_by_the_poll`
- `tests/test_channel_hub.py::TestStalledChannelEventFallback`
  - `test_no_fallback_before_the_bounded_interval`
  - `test_fires_exactly_once_then_never_again_including_after_a_restart`
  - `test_a_non_idle_seat_never_fires`
  - `test_a_later_channel_confirmation_after_fallback_yields_one_intake`
  - `test_a_dead_or_unclassic_surface_is_refused_and_stays_claimed`
  - `test_two_overlapping_scans_inject_exactly_once` (Correction be58e3ca)
  - `test_ack_during_in_flight_fallback_is_refused_then_settles_once`
    (Correction be58e3ca)
  - `test_ack_before_fallback_makes_the_fallback_a_no_op`
    (Correction be58e3ca)

The three Correction be58e3ca tests use a `SignalPort.gate:
asyncio.Event | None` that, when set, `deliver_intake_envelope` awaits
before recording the signal -- this parks one call genuinely inside
the awaited injection (its claim already durably committed, since the
claim transaction contains no `await`) so a second concurrent caller
(another scan, or a direct `_acknowledge` call) can be driven to
completion around it before the parked call is released.

`seed_packets` in `tests/test_lead_intake.py` seeded its `WORK_READY`
wake with `state = 'delivered'` (unrelated to intake-delivery
lifecycle, just stale seed data) -- Part 1a's new filter made that
wake permanently unofferable, breaking four pre-existing tests that
assumed it was a genuine candidate. Changed the seed to `'pending'`,
matching `test_channel_hub.py`'s own `seed_packets`; no test asserted
on the wake's own `state` staying `'delivered'`.

## Correction 61d157df: expired-orphan claim recovery

Sol (codex review of `0c33d8d`, Important): a daemon exit between the
durable `fallback-claim:<event_id>` write and the `fallback-done`
marker left the claim in flight forever -- every later scan refused to
re-claim and every replayed channel ACK was refused as
`fallback_in_flight`, so neither automatic path could settle the idle
lead.

Minimal fix, preserving the append-only events ledger and the existing
claim/done rows: the claim's lease is the `channel_events.updated_at`
stamp the claim CAS already writes
(`CHANNEL_EVENT_FALLBACK_LEASE_SECONDS`, 60s, above the two
adapter-bounded cmux calls a `send` makes; the claimant bounds its own
`send` to the same value). A claim that is not done and whose stamp is
older than the lease is an orphan: `_claim_fallback` advances that same
stamp with the same `BEGIN IMMEDIATE` CAS, now conditional on expiry,
and resumes the one shot; `_fallback_in_flight` no longer counts it, so
a channel ACK may settle. A still-leased claim is refused exactly as
before (not stolen). A repeated envelope is safe because an
already-delivered packet id is a no-op for the lead. No new tables,
event types, payload mutation, retry budget, or protocol states.

Regressions (`tests/test_channel_hub.py::TestStalledChannelEventFallback`):
`test_restart_from_expired_orphan_claim_recovers_the_fallback` and
`test_a_live_claim_is_not_stolen_before_its_lease_expires`. The
concurrent-scan and ACK-during-live-fallback tests are retained.
