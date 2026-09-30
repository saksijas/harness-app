# INFRA-302 reviewer corrections

> Historical correction evidence. Checked items below retain their original meaning. Future architectural refactoring follows the [agent-centered migration plan](2026-09-12-agent-centered-harness-migration.md); this checklist is not acceptance evidence for that migration and must not trigger a replay of completed corrections.

Goal: finish the interrupted correction while preserving existing work.
Spec: the eight packets in infra-302-review-0d1f5f468e7c-g3.json.

- [x] Add regression tests for malformed and ambiguous reset clocks and contradictory probe output; repair bounded parsing (`parse_limit_reset` fails closed on a malformed, ambiguous or unrelated-family clock; `parse_fable_capacity` refuses a cap on either stream next to `CAPACITY_OK` and accepts only the known permission diagnostics).
- [x] Bind ingestion to a code-owned observation and revalidate the managed seat inside the mutation transaction: `report_provider_limit` accepts only a `SeatCapacityObservation`, re-proves the durable authority inside the transaction, and consults the sweep's own `reprove` re-freeze (live `claude` root included) there; the caller-text `hermes-command` intent is gone. Forged, stale and rebound observations are refused through the real sweep and service.
- [x] Reconcile committed cap transitions independently of mutable terminal state: replay is keyed on the observation's `evidence_key`, completes crash-interrupted cooldown/handoff/rotation-request work, never duplicates, and a newer healthy observation makes a stale replay a no-op; the committed cap enqueues the cell in `rotation_queue` (`ON CONFLICT DO NOTHING`).
- [x] Repair FIFO ownership and recovery without concurrent reservations: only a proven terminal disposition releases the head item, a duplicate is refused at phase `claim` with zero effects, a refused commit and every retryable failure retain the same item and pace the retry, and completion recovery releases exactly the completed item. The visible takeover stages the replacement seat beside the incumbent, swaps the seats inside the transfer transaction, and closes the incumbent's panel only after `project_cell.rotated`.
- [x] Run targeted and full regression suites, inspect the diff, and prepare the corrected candidate (`tests/test_profile_rotation.py` ported to `prepare_takeover` + `rotate`; the headless replacement turn has no counterpart).

## Second review round (correction 9c9f9386, reviewed 6d87b60)

- [x] Packet 1/2: whole-seat proof (trusted executable, launch pid, cwd, profile dir, route, model) and positive native-outcome parsing.
- [x] Packet 3: crash reconciliation from durable state on the maintenance tick; evidence identity excludes the resolved reset.
- [x] Packet 4: every resumption claims; a yielded owner is taken over atomically; markers per owner.
- [x] Packet 5: a superseded queue item is rebound in place to the newest handoff and released by its completion.
- [x] Packet 6: the live assignment is rebound to the replacement inside the transfer; work-context carries the handoff.
- [x] Packet 7: the replacement package is frozen at preflight and carried through launch, evidence and the committed binding.
- [x] Packet 8: expired staged permits are renewed atomically for the same identities or refused into the fresh-handoff path.

## Third review round (correction 28fdca75, reviewed d0560da)

- [x] Packet 1: channel registration associates the managed launch with the exact live root, so an ordinary seat's first cap is ingestible without a rotation.
- [x] Packet 2: a blank line or rule never closes a transcript block; only real content or a completed prompt does.
- [x] Packet 3: post-transfer seating and completion take the claim; a newer handoff is admitted only when the queue item was rebound to it; the staged seat is keyed on the newest acknowledged handoff.
- [x] Packet 4: the transfer recomposes the assignment's profile, generation and package for the replacement and validates it against the intake rules before commit.
- [x] Packet 5: freeze-once launch package with drift refusal after launch, the frozen snapshot proven stored before the transfer, bound and the staged provider receipt re-attributed before the incumbent is retired.

## Fourth review round (correction fd958696, reviewed 89ee92c)

- [x] Packet 1: registration-time association requires the registration's own proven seat pid, an exactly matching session root, and the full shared seat-root proof; a foreign probe leaves the launch unassociated for a later genuine proof.
- [x] Packet 2: a composer or assistant block closes only at the next positive marker; unmarked continuation lines never close it; a cap after an unmarked reply is ambiguous and refuses.
- [x] Packet 3: package binding and receipt attribution commit inside the transfer transaction; incumbent retirement is journaled pending/retired and completed idempotently on recovery.
