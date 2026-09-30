# INFRA-332 candidate notes: restore the channel after a same-boot cmux crash

## Mechanism ownership

INFRA-475 and INFRA-534 already deliver the actual restore/replay
mechanism this issue asks for:

- **INFRA-475** (`channel_hub.py`): the exact-once delivery guarantee.
  `ChannelHub._replay` unconditionally resends every event still in
  state `pending`/`published` to a freshly re-registered connection
  (intentional at-least-once, since the client may never have received
  bytes on its old, dropped connection), while `ChannelHub.publish`'s
  own dedup check (`channel_events.state == 'published'` -> return
  `"deduplicated"` without sending) is what keeps a routine
  `publish_pending()` repair pass, run right after that replay, from
  re-sending the same event a second time.
- **INFRA-534** (`unmanaged_resume.py`): `UnmanagedResumeSweep` is the
  daemon maintenance-tick mechanism that notices a seat cmux resumed
  without its harness channel (a "same-boot crash" leaves exactly this
  shape: a managed launch with `--mcp-config`, a closed/`hub_lost`
  registration, and a live process without the flag) and restores it
  via `RestoreChannel`, naturally per-seat: `_builder_seats()` scans
  every active `role='lead'` binding, independently, over the one
  shared database.

This slice adds no new mechanism. It exists to **prove** the two claims
above hold together, end to end, and to close the one gap a same-boot
*crash* specifically exercises that the existing suites did not yet
pin down: a re-registration replay immediately followed by a routine
`publish_pending()` pass, and two seats recovering from the *same*
incident without crossing wires.

## What this slice's tests prove

1. **`tests/test_channel_hub.py::TestCloseReasons::test_re_registration_replay_then_publish_pending_delivers_exactly_once`**
   Seeds one pending correction, publishes it, drops the connection and
   re-registers (the same-boot crash's re-registration replay), then
   runs a `publish_pending()` derivation pass immediately after. Asserts
   no second copy of the event crosses the new connection (a 0.3s read
   times out) and that the event's `attempts` counter reads exactly 2
   (the original publish plus the one reconnect resend) — proving
   `publish`'s `published`-state dedup check is what holds the line
   against `publish_pending()`'s own less strict `lead_corrections.state
   = 'pending'` selection, which keeps re-surfacing an undelivered
   correction until it is acked at the source. It then acks and
   confirms the one durable event settles cleanly. No source change was
   needed — the existing mechanism already holds.

2. **`tests/test_unmanaged_resume.py::test_two_builder_seats_in_one_boot_incident_are_isolated_end_to_end`**
   Reproduces the 2026-09-24 incident shape with two Builders (the
   `AGENT` and `PR2` shapes `test_channel_restore.py` already names,
   giving each seat its own real, distinct project/cell/session ids)
   seeded side by side into ONE shared database, each with its own
   `hub_lost` registration and `--mcp-config` managed launch. Drives
   the real `unmanaged_resume()` detector and the real
   `UnmanagedResumeSweep.tick()` over both seats at once, with a
   restore double that raises `KeyError` if the sweep ever dispatches
   the wrong seat's cell_id, and asserts: each seat's outcome, notice
   (`role`/`cell_id`/`session_id`/`pid`) and post-restore active
   registration land on its own identity only. It then brings up a
   real `ChannelHub` over the same database, registers one sidecar
   connection per seat, and publishes one pending correction per seat
   (two distinct packet ids) — proving each sidecar receives only its
   own packet, with nothing further crossing either connection. No
   source change was needed here either.

## Review-contract section 1

**Tests only.** Nothing under `src/` changed in this slice; no
operation's entry point, state change, identity check, retry/recovery
behavior, or refusal behavior was modified. Section 1 therefore has no
entry to state beyond this one.

## Left for the lead

Live acceptance — actually crashing cmux in the same boot against a
running daemon and watching both mechanisms recover a real seat — is
for the lead to run post-merge. This slice's scope is proving the
existing INFRA-475/534 mechanism against schema-shaped fixtures, not
exercising the live cmux/OS boundary.
