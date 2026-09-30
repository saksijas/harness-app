# INFRA-466 - a hand-back newer than the switch intent supersedes its pending rollback

Candidate notes for INFRA-466 (operator priority 1), an INFRA-413
follow-up on top of `main` `1b8c19d9` (PR #381). The model is
`docs/infra-406-seat-stores.md`; INFRA-413's own notes are
`docs/infra-406-durable-candidate-notes.md` (corrections `2f9d56fb` and
`1d541f3b`, whose hand-back this builds on).

## The defect, exactly as the Reviewer's probe found it

`tests/test_probe_413d5b.py` (AO Reviewer, delta-5 probe of PR #381),
reproduced verbatim on `1b8c19d9`:

```
PH6c max-a->max-c REFUSED: rollback_restore_failed | the preserved credential could not be restored (OSError) ...
PH6c hand-back: seeded True seat-access-token-FAKE-0001
PH6c abandon #1 refused: rollback_restore_failed | ... (no seat-store seed names the stored login this rollback re-mirrors as the account the seat mirrors) ...
PH6c abandon #2 refused: rollback_restore_failed | ... (same) ...
PH6c open switch now: True | seat token: seat-access-token-FAKE-0001 | rolled_back events: 0
PH6c fresh max-a->max-d REFUSED: switch_in_progress | cell 'cell-demo' already has an open account switch ...
```

The control without the hand-back (`PH6d`) abandons cleanly, so the
hand-back is what strands the cell.

**Cause.** A switch away from a seat that already ran another account
resolves its full-credential source through rule 3b
(`stored_login:<destination>`), and its rollback re-mirrors the seat
ACCESS-ONLY from that destination's stored login. Both the resolution
and the rollback's positive proof derive the slot from
`_stored_login_slot_for_seat`, which reads the seat's newest
`account_switch.bound` row. The documented hand-back
(`seat-store reseed --alias max-a --replace-login`) journals
`account_switch.handed_back`, which ENDS that binding by design
(correction `1d541f3b` packet 2) -- so after it the lookup answers the
seat's OWN slot, whose seed names max-a, never the max-b the pending
rollback resolved. `_prove_canonical_mirror_owner` therefore raised
`_RestoreUnverified` for ever, `_complete_rollback` journaled
`rollback_restore_failed` and refused, and `abandon` -- which runs
`_complete_rollback` first -- could never reach its own terminal write.
Every new switch on the cell was then refused `switch_in_progress`.

Fixing the slot lookup would NOT have cleared it: the seat store by then
holds max-a's own mirror, which is neither the version the rollback
intent expects nor the one it would restore, so the next refusal would
have been `seat_store_changed` -- equally with no exit. The hand-back is
not a broken rollback; it is a rollback that has been **countermanded**.

## The one predicate

```python
_hand_back_superseding(executor, seat_alias, events) -> (event_id, payload) | None
```

"An `account_switch.handed_back` for this seat journaled AFTER the newest
mirror THIS switch wrote into the seat store" (`store_adopted` /
`mirror_refreshed`, `_SEAT_MIRROR_WRITES`; the switch's own
sequence-ordered aggregate is the anchor, the events table's `sequence`
is the ordering). The seed journals the hand-back in the same
transaction as the `seat_store.seeded` that wrote the slot's OWN
stored-login mirror over the seat store -- only `replace_login=True`
reaches it -- so once one is newer than this switch's write, the store
provably no longer holds this switch's mirror: its adoption cannot be
continued and its rollback has nothing to restore.

It is asked in exactly three places, and nowhere else:

| caller | what it does with the answer |
| --- | --- |
| `AccountSwitch._advance` (`resume`) | refuses `superseded_by_hand_back` BEFORE either reconciliation (a pending mirror-refresh intent is equally superseded), naming `abandon` |
| `AccountSwitch._abandon_open` (`abandon`) | skips the live reconciliations and never opens a NEW rollback intent over a store the seed owns; calls `_complete_rollback(closing=True)` for a PENDING one |
| `AccountSwitch._complete_rollback` | `closing=True` journals the superseded receipt; every other caller (the barrier's `_roll_back`) refuses `superseded_by_hand_back` |

One refusal builder (`_superseded_by_hand_back`) and one journaling
method (`_journal_rollback_superseded`) -- no second spelling of either.
The refusal reason string and the `rolled_back` receipt's `reason` are
the SAME constant, `_SUPERSEDED_BY_HAND_BACK = "superseded_by_hand_back"`.

**Searched first for an existing superseding shape**, as the brief
requires: the module has `account_switch.superseded_by_login`
(`_SUPERSEDED_BY_LOGIN`), which is a DIFFERENT event -- it rebinds the
seat alias to a freshly verified manual login and abandons the switch in
one transaction. A hand-back rebinds nothing (the seed already owns the
store and the alias binding was ended by the hand-back itself) and must
not abandon a switch the operator may still want to inspect. The
rollback's own terminator already exists -- `account_switch.rolled_back`,
which `_pending_rollback` honors -- so the superseded receipt is that
event with `reason = superseded_by_hand_back`, `restored_credential_
version = null`, `already_restored = false` and the hand-back it yields
to named (`superseding_hand_back_event_id`, `hand_back_account_alias`,
`hand_back_seed_event_id`). No new event type, no new table, no new
column.

## The minor item: the rotated-destination refusal

`_stored_login_source`'s rotated-stored-login refusal named
`seat-store reseed --alias <seat>` and `--replace-login`. For the seat's
OWN slot (nothing binds the seat) that is right and is unchanged (F5b).
For a bound DESTINATION's slot -- the seat runs that account because a
completed switch moved it there, and the destination's stored login
rotated before the seat's mirror was refreshed -- neither command
clears it: a plain reseed answers `switched` (a completed switch owns
that store) and `--replace-login` HANDS THE SEAT BACK instead of
refreshing it, which is how a cell reached this issue's state in the
first place. `_rotated_stored_login_clearing` now names what actually
clears it, derived from the seat's newest `bound` row:

```
hermes-orchestrator account-switch refresh-mirror --switch-id <owner>
  (the completed switch that OWNS this seat's mirror; it re-mirrors the
   seat from the destination's current credential),
then hermes-orchestrator account-switch abandon --switch-id <this one>
  and begin a new switch -- this one froze the pre-rotation version at
  its own verification
```

`test_a_rotated_destination_names_the_owners_refresh_mirror` runs that
sequence end to end and asserts the refusal names neither `seat-store
reseed` nor `--replace-login`.

## Review-contract statement (`docs/review-contract.md` sections 1-2)

| | `abandon` | `resume` | `_complete_rollback` |
| --- | --- | --- | --- |
| **Entry point** | `AccountSwitch.abandon` -> `_abandon_open` (`hermes-orchestrator account-switch abandon --switch-id X`, the response watchdog's own settle path) | `AccountSwitch.resume` -> `_advance_honouring_logins` -> `_advance` (`account-switch resume`, the watchdog's retry, `execute`'s own continuation) | `_abandon_open` (`closing=True`), `_advance`, and the barrier's `_roll_back` |
| **State change** | When the predicate answers: NO credential-store call at all -- no reconciliation read, no rollback intent, no restore. One `account_switch.rolled_back` (superseded) for a PENDING intent, then the ordinary `account_switch.abandoned`; with nothing pending, the abandonment alone, carrying `rollback_superseded_by_hand_back_event_id`. Both under the linkage proof + revision CAS every terminal transition takes | **NOTHING** -- the refusal is raised before `_reconcile_mirror_refresh` and `_complete_rollback` run, so no store is read or written and no event is appended | `closing=True`: the one superseded `rolled_back`, in its own transaction (linkage proof + CAS). Otherwise nothing: it refuses before the restore protocol starts. No schema change anywhere |
| **Identity checks** | `seat_alias` (the hand-back's payload) must equal the switch's own source alias; the hand-back's `sequence` must be GREATER than this switch's newest `store_adopted`/`mirror_refreshed` -- an older hand-back (one this switch's own adoption already overwrote) is not superseding and the ordinary rollback runs. Then the usual linkage proof and revision CAS | the same predicate on the same two facts | the same, plus the existing `_mutation_still_pending(intent.event_id)` guard, which is checked FIRST: a restore still running in its worker thread refuses `credential_write_pending` before anything is superseded |
| **Retry / recovery** | Idempotent: the superseded `rolled_back` ends `_pending_rollback`, so a second abandon is the existing zero-write replay (`already abandoned`). A crash between the receipt and the abandonment leaves an ordinary rolled-back-but-open switch, which the next abandon closes | Nothing is written, so there is nothing to make idempotent; every later resume refuses identically until the operator's abandon moves the switch | Replay-safe by the same receipt; a competing terminal transition raises `_SwitchSettled` inside the CAS and abandon reports the settled state |
| **Refusal** | none new (this is the clearing command; it still refuses `already_completed` for a bound switch) | `superseded_by_hand_back`, zero writes, naming `account-switch abandon --switch-id X` as the clearing command and the `--replace-login` that got the cell here | `superseded_by_hand_back` for every caller that is not closing the switch (the barrier's own rollback), zero writes |
| **Cases tested** | the probe's exact state: hand-back over a PENDING rollback -> abandon succeeds, journals the superseded receipt naming the hand-back event, every store byte-identical before/after (`store._stores`, `write_calls`, `preserve_calls`, `restore_calls`), the switch closes, a second abandon replays, and a NEW switch on the cell completes | the same state: `resume` refuses `superseded_by_hand_back`, writes nothing, leaves the switch open, and the named `abandon` then clears it | exercised through both of the above; the rotated-destination text has its own end-to-end test; INFRA-413's six-head set is unchanged and green |
| **Cases skipped** | A hand-back racing a LIVE barrier (the seed would have to run between `store_adopted` and the barrier's rollback in one test process): the same predicate answers on the same rows, and the only difference is which caller refuses. Not tested: the credential store's own failure modes, which this path no longer calls at all | A hand-back over a switch that never adopted the seat store (no anchor, predicate silent): unchanged behaviour -- verification refuses `source_account_changed`, which already names "abandon and begin a new switch" | Competing mutation is the existing revision CAS, unchanged |

## Consequences, stated as decisions

- **`abandon` after a hand-back writes nothing and restores nothing.**
  The seat keeps the account the operator handed it back to. That is the
  point: `--replace-login` is a deliberate instruction about what the
  seat runs, and a rollback that re-mirrored the previous destination
  would undo it silently. The superseded receipt records that the
  rollback was ended rather than performed.
- **`resume` refuses instead of clearing.** A resume that closed the
  rollback itself would walk straight on to re-adopt the destination's
  mirror over the hand-back. The refusal names the one command
  (`abandon`) that ends the switch, which is what the operator wants
  here; the response watchdog treats the new reason as a HELD cell
  (`_HELD_REFUSAL_REASONS`), so it is never retried automatically until
  the switch's durable state moves -- which only that abandon does.
- **The predicate is anchored on the switch's own mirror WRITE, not on
  the rollback intent.** "Newer than this intent" is the case the issue
  reports; anchoring one event earlier also covers the state where the
  hand-back lands on an adopted switch that has no rollback intent yet
  (abandon would otherwise journal an intent expecting a version the
  store provably no longer holds, and refuse `seat_store_changed` for
  ever). One predicate, two orderings, no second spelling.
- **INFRA-406 / INFRA-388 fences are untouched.** Nothing here writes a
  canonical store, a stored login or a seat store; the superseded path
  is the only rollback outcome that performs no credential-store call at
  all, so `_assert_writable_seat_store` has no new call site and no
  grant gains a second holder.

## Where the tests live

`tests/test_seat_store.py`, beside correction `1d541f3b`'s hand-back and
rollback tests, because the state needs the REAL seed and the REAL
switch in one world (`switch_world` + `_seeded_switch_world`):
`test_a_hand_back_over_a_pending_rollback_is_cleared_by_abandon`
(the probe, as a permanent test),
`test_resume_over_a_hand_back_names_abandon_as_the_clearing_command`,
`test_a_rotated_destination_names_the_owners_refresh_mirror`. The shared
builder `_a_pending_rollback_over_a_hand_back` constructs the probe's
state (a->b completes, a->c adopts then fails its barrier with a raising
restore write, then the hand-back).
