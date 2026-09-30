# INFRA-314: requeue a legacy delivered Reviewer wake for normal delivery

## Blocker

Runtime generation 9 (INFRA-301) marks a candidate wake `delivered` only once
the exact rendered input is proven admitted to the exact Reviewer task: a
dispatch receipt written before the external call and an admission proof bound
to it. The preserved PR2 Candidate `2536f4c131e786d86606ce495b1643e85097079b`
was delivered by an earlier generation: its `wake_deliveries` row is
`delivered` with no dispatch key, input digest, admission kind, admission
timestamp or proof, and it has no Review. `wake-reattest` (since deleted,
INFRA-411) refused a non-pending row and `merger-turn` truthfully reports
`awaiting_submission`.

## Design (Sol correction 14d69f7e)

There is no second admission pipeline and no manufactured receipt. The
transition does exactly one thing: after a complete Reviewer absence proof it
moves the one proofless pre-schema row `delivered -> pending`, and then the
ordinary generation-9 delivery (`MergerTurnService.redeliver_pending_wake_event`,
`CodexQueueDelivery.deliver`) owns the real dispatch receipt, timestamps,
admission proof, queued start and crash reconciliation for that same wake,
exactly as it does for every other wake.

## Transition (`legacy_wake_requeue.py`, CLI `wake-legacy-requeue`)

Given `--project --event --candidate --issue --lease --thread --generation`
(`--no-retry` cuts over without redelivering; `--json` for machine output),
`LegacyWakeRequeues.requeue`:

1. **replays** an identical earlier cutover (`already_requeued`, zero writes)
   from the `wake.legacy_requeued` audit event; a differently-identified retry
   refuses (`IDENTITY_MISMATCH`) and a row that already carries proof is never
   reinterpreted;
2. **binds with zero writes**: the row is `delivered`, unclaimed, bound to the
   expected thread/generation, candidate and issue; every generation-9
   dispatch/admission field (`dispatch_key`, `dispatch_thread_id`,
   `dispatch_generation`, `dispatched_at`, `input_digest`, `admission_kind`,
   `admission_proof_json`, `admitted_at`) is NULL (`NOT_LEGACY:<field>`
   otherwise); no `reviews`, `submitted_verdicts` or `merge_settlements` row
   exists for the wake (`VERDICT_EXISTS`); the worktree lease is
   active/checkpointed for the project and issue, Sol-owned, bound by
   `writer_ref` to exactly `<thread>:<generation>` and by
   `submitted_candidate_sha` to the candidate (`LEASE_MISMATCH`; a
   Fable-owned, reclaimed or differently-bound lease refuses), and its
   current `writer_generation` -- the lease authority epoch, distinct from
   the reviewer channel generation -- is captured for the cutover; the live
   reviewer channel is the ready expected thread/generation
   (`REVIEWER_MISMATCH`); the immutable manifest still matches the row
   (`DIGEST_MISMATCH`, `PAYLOAD_MISMATCH:<field>`);
3. **proves absence** through the supported Reviewer RPC under the single
   admission deadline (`CodexQueueDelivery.prove_legacy_absence`): every
   advertised page of the queue, of the turn list and of each turn's items is
   exhausted looking for the immutable identity tokens `event=<id>` /
   `candidate=<sha>` that every rendering of the wake carries, under any
   contract prefix and at any timestamp (no predating short-circuit), and
   every listed turn's own activity status is read inside that same bounded
   scan: any in-progress turn anywhere in the listing -- not only the newest
   -- refuses `TASK_ACTIVE`, and a missing or unrecognized status is
   uncertainty. Existing input refuses `INPUT_EXISTS`; no RPC surface, a
   refused connection, a malformed, cyclic, capped or truncated scan, an
   unclassifiable status, or an activity read outliving the deadline refuses
   `SCAN_UNCERTAIN`. No separate newest-turn classifier is consulted and no
   connection is opened outside the deadline. Nothing is sent;
4. **cuts over in one transaction**: every predicate from step 2 is re-run
   against the row, lease, channel and verdict tables as they are now, then a
   single compare-and-set `UPDATE` keyed on state, thread, generation, empty
   claim, `updated_at` and every NULL generation-9 field moves only that row to
   `pending` with its stale binding cleared, and the `wake.legacy_requeued`
   audit event is appended. A lease transfer or reclaim -- including a
   transfer away and back to the identical Sol task/ref/candidate, which
   advances the writer epoch -- a channel rebinding, a Review or verdict
   inserted during the scan, a claim, or any row change loses the CAS
   (`CAS_DRIFT`) with no partial write and no send.

The CLI then calls `MergerTurnService.recover_exact_wake_delivery` once, so
the redelivery goes through the normal claim, receipt and proof machinery:
two concurrent callers produce exactly one send (`delivered` /
`delivery_in_flight`), an accepted but invisible send is retained as
`admission_pending` and never repeated, and later visibility reconciles the
same receipt. A replay of the command after the cutover hands the SAME row
back to that machinery whatever it has since become: an unbound pending row
is redelivered, while a row already bound to a receipt or already `delivered`
with its proof is handed straight to the delivery adapter, whose receipt
reconciliation and duplicate-delivery branch retry a failed or crashed queued
start under the same receipt and identity without a second enqueue
(`duplicate_delivered`); a terminal row owes nothing. A pending-only selector
returning nothing is never read as "recovery completed". The handoff is
confined to the asserted Reviewer thread and generation: a row bound
elsewhere refuses `binding_mismatch` before any delivery, and the delivery
registration enforces the same pin inside its own transaction (the live
ready channel and the row's binding must both equal it), so a channel
replaced at any point -- even between the recovery's preflight and the
registration -- loses atomically with the row's receipt and proof intact and
nothing sent or started on the replacement task; the ordinary stale-delivery
reopen that clears a receipt to redirect a wake is never reached for this
command.

## Tests

`tests/test_legacy_wake_requeue.py` runs the real service over the real
`CodexMerger`, `CodexQueueDelivery` and SQLite database, with the Reviewer RPC
and the `codex queue` subprocess as the only doubles: each generation-9 field
independently populated, every ownership/verdict mismatch, each state race
during the scan, existing input in every rendering and on a later advertised
page, every partial/unavailable/active scan (an older in-progress turn
behind a completed one, activity or an unknown status on a later page, and an
activity read past the deadline), the lease epoch advanced during the scan,
two barriered concurrent cutovers followed by concurrent normal deliveries,
the unproven send, and -- through the supported CLI handler composition --
the failed idle start and the crash before the start, each completed on
replay under the same receipt without a second enqueue.
