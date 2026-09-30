# INFRA-317: reconcile a completed admitted Reviewer turn to stalled for exact retry

## Blocker

After INFRA-316 binds the already-executed Desktop turn to INFRA-314's wake,
the wake is correctly `delivered`, but the exact Sol turn had completed
before that transition and no provider completion notification can be
replayed. `merger-turn` truthfully reports `awaiting_submission`, the existing
`retry` accepts only `stalled`, and verdict synthesis, UI or task injection,
duplicate Candidate input and raw state mutation are forbidden.

## Transition (`completed_turn_stall.py`, CLI `wake-stall-completed-turn`)

One owner-scoped, transcript-proven transition for exactly that shape. Given
`--project --event --candidate --issue --lease --thread --generation
--dispatch-key --input-digest --turn --item` it:

1. re-proves, with zero writes, the row (`delivered`, unclaimed, bound to
   the thread and generation, carrying exactly that dispatch receipt with an
   interpretable dispatch time and a canonically valid `turn_item` admission
   proof -- `admission_proof_defect` plus project, issue, candidate, receipt
   fields, `dispatched_at` equal to the row's and `admitted_at` equal to the
   row's -- naming exactly that turn and item), the absence of any submitted
   verdict, Review or merge settlement for the wake, the lease (live, for the
   project and issue, bound to the candidate, Sol-owned by exactly the
   asserted Reviewer task and generation through `writer_role`/`writer_ref`,
   with its `writer_generation` captured), the ready reviewer channel and the
   registered immutable manifest (content digest AND stored
   `ManifestIdentity`), and re-derives the rendered input whose digest and
   dispatch key must equal the receipt's (`NOT_DELIVERED`,
   `IDENTITY_MISMATCH`, `RECEIPT_MISMATCH`, `PROOF_MISMATCH`,
   `VERDICT_EXISTS`, `LEASE_MISMATCH`, `REVIEWER_MISMATCH`,
   `DIGEST_MISMATCH`, `PAYLOAD_MISMATCH:<field>`; Sol a22a76f5 C01, C02,
   C06);
2. reads the exact preserved task through the managed Desktop-owner adapter
   (`OwnerTurnStarter.thread_transcript`, which now also carries the snapshot's
   runtime status and queued requests): the newer edge must be exhausted, the
   named turn must be present on this thread with status `completed` and a
   start at or after the receipt, its named `userMessage` item must be unique
   and carry the complete rendered input, the task must be idle (runtime
   status `idle`, no turn in progress), the queue listing must be EXPLICITLY
   readable (a missing or null listing is uncertainty, never an empty queue),
   and no queued request or non-ended turn may carry the immutable
   Candidate/event identity tokens -- `event=<id>` / `candidate=<sha>` --
   under any wrapper or contract prefix (`NO_OWNER_ADAPTER`,
   `SCAN_UNCERTAIN`, `TURN_NOT_FOUND`, `TURN_MISMATCH`,
   `TURN_NOT_COMPLETED`, `PRE_RECEIPT`, `ITEM_NOT_FOUND`, `ITEM_AMBIGUOUS`,
   `INPUT_MISMATCH`, `TASK_ACTIVE`, `INPUT_CONFLICT`; C07);
3. in one immediate compare-and-set transaction re-runs every durable
   predicate against the row, lease, channel, manifest and verdict tables as
   they are NOW -- requiring the receipt time, the proof bytes, the row's
   `updated_at`, the lease writer epoch and the manifest path/digest/identity
   and `status`/`base_sha`/`branch` it bound, and re-reading the artifact on
   disk -- moves only that wake `delivered -> stalled`, RETIRES the consumed
   receipt and proof from the row (every generation-9 field set to NULL; they
   are preserved in the marker), and appends the ordinary
   `merger.turn_stalled` event plus the `wake.completed_turn_stalled` marker
   naming the identity, the lease and epoch, the consumed receipt/proof, and
   a fresh `continuation_id` -- the durable exact-attempt custody that
   authorizes exactly one strict continuation for this wake (`CAS_DRIFT`
   with zero writes on any race, including a lease transfer, re-issue or
   reclaim, a manifest or payload change, a same-byte replacement, a receipt
   time or proof change, a claim, or a verdict inserted during the read);
4. records `wake.completed_turn_retry_attempted` for that continuation, runs
   the existing strict retry (`MergerTurnService.retry_stalled_wake`) once,
   and records the result as `wake.completed_turn_retried`. Because the
   consumed receipt was retired and the consumed turn is named durably
   (`CodexMerger.consumed_turn_ids`), the ordinary delivery mints a NEW
   receipt and proves a NEW provider turn on the same Sol task and
   generation -- through the App Server path, or on this host through the
   owner-only path (INFRA-318) -- never by re-reading the consumed turn. The
   preserved wake then accepts Sol's real structured `submit-review`
   verdict. Only a PROVEN continuation (`delivered`) is success: a blocked,
   unproven, pending or unrecorded outcome is non-success and the CLI exits
   non-zero for it (C04, C05).

Replay distinguishes three durable states (C05): a completed recorded result
is returned again (`already_stalled`) with zero writes and no owner read,
success only when the continuation was proven; an attempted continuation
with no recorded result is reconciled from the exact durable row -- the owed
retry runs (`retry_completed`) only while the row is still `stalled`, a row
already `delivered` records that result without a second continuation only
when its proof is canonically valid, bound to the current receipt and
identity on every field, admitted at or after that receipt, of a `turn_item`
kind (queue-only evidence is delivered-but-not-started) and names a NEW
turn that is neither the consumed one nor any turn a stall marker retired
(Sol 8a318b17 C06) -- validated and recorded under ONE transaction, on the
same connection, so nothing can drift between inspection and the terminal
insert (Sol e240d5d0 C06) -- and anything else refuses `RETRY_UNRESOLVED`
rather than guessing or resending; a stall with no attempt runs the owed
retry only while the row is still `stalled`. Before any owed continuation is
attempted, custody is claimed by re-proving the recorded lease authority and
epoch (`STALE_AUTHORITY` otherwise), the immutable manifest/payload binding
the stall marker persisted (path, digest, stored identity,
`status`/`base_sha`/`branch`, re-read on disk), the exact stalled row, the
ready channel and the absence of any verdict; the same guard then runs
AGAIN inside the transaction that consumes stalled custody
(`MergerTurnService.retry_stalled_wake(guard=)` runs it on the requeue's own
connection before the CAS), so drift landing after the attempt marker and
before the retry refuses with no requeue, start or result -- the attempt
marker is audit, never the state claim (e240d5d0 C01, C02). Each
continuation has exactly one terminal result and only a caller whose retry
actually consumed the row seals it: a blocked caller (no owner endpoint)
records nothing and leaves the continuation owed, a caller whose retry finds
the row already taken (`not_stalled`) reconciles against the recorded result
or the atomically validated durable row or reports `continuation_in_flight`
without writing, and the result record itself is compare-and-set
(8a318b17/e240d5d0 C05). A replay under a different
identity or a different/nonexistent lease refuses. No Candidate, wake, task,
generation, lease, Review or input identity is created or replaced.

## Verification

`tests/test_completed_turn_stall.py` runs the real transition over the
production-shaped merge flow (real merger, delivery adapter, turn service and
database; the delivered wake and its proof come from a real owner-started
delivery; the retry is the real strict retry; every owner start leaves its
own new turn behind): exact success with a NEW continuation turn, the
owner-only continuation on this host reaching a real `submit_review`
result, old proof alone never satisfying the continuation, idempotent replay
and replays under another identity or lease, twenty-four partial/ambiguous/
conflicting transcript refusals (missing/null queue listing, older contract
prefix, identity wrappers, queued turns carrying the identity), identity,
lease writer, manifest identity, same-byte replacement, proof and receipt
drift refusals that never read the owner, ten races during the scan with no
partial writes and the receipt never retired, a blocked retry recorded and
replayed as non-success (and re-run when its result marker is missing), the
crash before the retry, the crash before the result record, the unresolved
attempted continuation, fourteen authority/payload/custody drifts refused
before an owed continuation is attempted, two concurrent owed replays
settling one authoritative result, seven invalid durable proofs (malformed,
foreign, receipt-mismatched, consumed-turn, queue-only, pre-receipt) never
recorded as success, unknown or missing queued part types as uncertainty,
and the CLI exit semantics.

## Live acceptance

Use the transition once on INFRA-314's reconciled wake with its exact identity
so the same Sol submits its real structured verdict through `submit-review`;
then, if needed, on INFRA-316's own review.
