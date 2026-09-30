# INFRA-316: reconcile an already-admitted pending Reviewer wake without duplicate input

## Blocker

The INFRA-314 Reviewer input was admitted into preserved Sol task
`01a08ce9-9c18-7230-880a-cfe83aec0f13` (generation 1) and executed as turn
`01a096b8-0a7a-7052-a494-6e665d80f948`, but generation 9 could not prove the
admission through the App Server surface on this host (no owner-control
proxy), so wake `fable_ready-infra-314-083f05ff2746-20260912T172555` stays
`pending` with its deterministic dispatch receipt and no admission proof.
Every retry reconciles the same receipt, cannot prove it, and refuses to
resend; Sol correctly refuses to submit a verdict for a wake Harness does not
record as delivered.

## Transition (`pending_wake_admission.py`, CLI `wake-pending-reconcile`)

One owner-scoped, exact-identity transition for exactly such a row. Given
`--project --event --candidate --issue --lease --thread --generation
--dispatch-key --input-digest --turn --item` it:

1. re-proves the row (`pending`, unclaimed, carrying exactly that receipt and
   no proof), the worktree lease -- live (`active`/`checkpointed`), for the
   project and issue, bound to the candidate, and Sol-owned by exactly the
   asserted Reviewer task and generation (`writer_role = 'sol'`,
   `writer_ref = '<thread>:<generation>'`, with its current
   `writer_generation` captured) -- the ready reviewer channel and the
   registered immutable manifest (content digest AND complete stored
   `ManifestIdentity`: device, inode, size, mtime, mode), and re-derives the
   rendered input (contract prefix included when the channel would receive
   one) whose digest and dispatch key must equal the receipt's -- zero
   writes, refusing on any drift (`NOT_PENDING`, `IDENTITY_MISMATCH`,
   `RECEIPT_MISMATCH`, `LEASE_MISMATCH`, `REVIEWER_MISMATCH`,
   `DIGEST_MISMATCH`, `PAYLOAD_MISMATCH:<field>`). A Fable-owned lease, a
   lease bound to another task or generation, a wrong stored identity and a
   same-byte file replacement all refuse here;
2. reads the exact preserved task through the managed Desktop-owner adapter
   (`OwnerTurnStarter.thread_transcript`): the owning window's targeted
   conversation snapshot, parsed from `turnHistory.history.entitiesByKey`
   (turn records keyed `turn:<id>` for paginated history and
   `tail:<n>:local:<uuid>` for locally started turns, each with `turnId`,
   `status`, `turnStartedAtMs`, `params.threadId` and `items`). The read never
   registers or opens an unowned thread. The snapshot's newer edge must be
   exhausted, the named turn must be present on this thread with a usable
   status and start time, its named `userMessage` item must be unique and
   carry the COMPLETE rendered input, and the turn must have started at or
   after the receipt; anything less refuses before any effect
   (`NO_OWNER_ADAPTER`, `SCAN_UNCERTAIN`, `TURN_NOT_FOUND`, `TURN_MISMATCH`,
   `ITEM_NOT_FOUND`, `ITEM_AMBIGUOUS`, `INPUT_MISMATCH`, `PRE_RECEIPT`);
3. in one compare-and-set transaction (`CodexMerger.record_pending_wake_admission`,
   carrying the validated `PendingAdmissionBinding`) re-proves against
   durable state as it is NOW -- never the pre-read snapshot -- that the
   lease still carries the exact Sol writer authority (role, task:generation
   reference, writer generation, candidate, live state), that the row still
   names the same manifest path/digest/identity and immutable payload
   (`status`/`base_sha`/`branch`) and the file on disk still reads back as
   exactly that artifact, and that NO other wake of the project holds
   custody (`delivered`, `admitted`, or `claimed` under a live, expired or
   undated claim); then attaches the exact `turn_item` admission proof
   (admitted at the turn's own start time), binds the row to the
   thread/generation, moves only that wake `pending -> delivered` under a
   `WHERE` keyed on every receipt, identity, manifest and payload field,
   stamps the channel's last delivery and recomputes the heartbeat. A lease
   transfer, reclaim, re-issue or candidate change, a manifest or payload
   change, a same-byte replacement, a claim on this or any other wake, a
   reviewer takeover or a channel move between the read and the write loses
   the CAS (`CAS_DRIFT`) with zero writes. The repair never settles another
   row's claim (Sol a9fc693f C03): an expired competing claim refuses this
   repair unchanged and is left to its ordinary lifecycle, so a late success
   from that claimant can never race this reconciliation into two delivered
   candidates. Nothing is ever resent, and no Candidate, wake, task,
   generation, lease, Review or receipt is created or replaced.

An identical retry returns `already_reconciled` with zero writes and no
owner read; the replay is bound to the record the atomic reconciliation wrote
in the SAME transaction as the proof and delivery (the NEWEST
`wake_admission.committed` event of the wake, which must be the pending
reconciliation's own and carry `lease_id`, `lease_writer_ref`,
`lease_writer_generation`, thread, generation, dispatch key, input digest,
turn and item), never the later optional `wake_admission.pending_reconciled`
audit marker -- so a crash between the two leaves identical replay intact,
later routine lifecycle of that lease does not reopen the transition, a
replay naming a different or nonexistent lease, or any other identity,
refuses, and a NEWER ordinary admission (a channel replacement followed by
normal delivery attaching a T2/G2 proof) supersedes the historical record:
neither the later proof identity with the old lease nor the original identity
is ever adopted as this transition's replay (Sol 1ae19be1). The existing-proof branch of the commit
enforces the same recorded binding: a stale overlapping request whose lease
was reclaimed while another request reconciled the wake under a replacement
lease loses (`CAS_DRIFT`) without appending anything, and only the winning
lease remains the replay identity. Once delivered, the same Sol task
continues the existing review and submits its real structured verdict
through the ordinary `submit-review`.

Durable audit: `wake_admission.committed` (`pending_reconciled: true`) and
`wake_admission.pending_reconciled` events.

## Verification

`tests/test_pending_wake_admission.py`: exact admission (whole row, channel,
event totals; the contract-prefixed rendering), fourteen partial/ambiguous
evidence refusals before effects, pre-receipt input refusal, identity and
drifted-state refusals that never read the owner (including Fable writer,
wrong writer task/generation, each stored manifest identity member and a
same-byte replacement), idempotent replay, mismatched replay and replay
naming another/nonexistent lease, lease transfer/reclaim/re-issue/candidate
change, manifest digest/path/identity/replacement, payload change, another
wake's claim, and reviewer takeover during the scan (no partial writes),
an expired/undated/live competing claim left byte-for-byte untouched, the
late-success race that cannot double-deliver, the real
`OwnerTurnStarter.thread_transcript` against
the desktop-router double with the observed snapshot shape (and no
registration of an unowned thread), parser refusals for malformed history,
and the CLI parser.

## Bootstrap

After independent review of this Candidate, one operator-authorized temporary
activation may reconcile the stranded INFRA-314 receipt with its exact
identity; INFRA-314 must then receive a real Sol verdict, merge, and replace
the temporary runtime before its PR2 legacy transition is invoked.
