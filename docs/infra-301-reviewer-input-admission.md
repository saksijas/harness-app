# INFRA-301: prove exact Reviewer input admission before recording wake delivery

## Incident

On 2026-09-10 the then-supported `wake-reattest` (deleted since, INFRA-411) redelivered the existing PR2
OLD-3151 wake and the delivery adapter recorded `owner_started` / `delivered`
before any post-request admission receipt existed. The Reviewer did admit and
process that candidate (the review reached `corrections_required` and the
correction was semantically acknowledged), so this issue is bounded hardening
only: a successful desktop `start_turn` return proves transport acceptance,
never that the requested wake input was durably admitted to the exact task.
The healthy PR2 Reviewer task, its candidate, wake, lease, and generation are
not touched, and OLD-3151 is never replayed as evidence.

## Durable layer (`codex_merger.py`, migration 0091)

`wake_deliveries` carries a **dispatch receipt** (`dispatch_key`,
`dispatch_thread_id`, `dispatch_generation`, `dispatched_at`, `input_digest`)
written under the live delivery claim BEFORE any external call, and an
**admission proof** (`admission_kind`, `admission_proof_json`, `admitted_at`)
persisted atomically with the claimed -> delivered transition. The commit
(`record_wake_delivery_success(admission=)`) fails closed with zero writes
unless the proof binds to the row on EVERY receipt field (`dispatch_key`,
`input_digest`, `dispatch_thread_id`, `dispatch_generation`,
`dispatched_at`) and to the row's own `candidate_sha` and `issue_id`, carries
the downstream identity its kind requires (`turn_id` + `item_id` for
`turn_item`/`steer_receipt`, `queue_item_id` for `queue_receipt`), and names
an authoritative, parseable, timezone-aware `admitted_at` at or after
`dispatched_at` -- a matching dispatch key alone is never trusted, and a row
with no receipt has nothing to prove against (Sol C01/C02). `admitted_at` on
the row is that downstream timestamp, never the commit clock. The receipt
survives requeue and failed attempts and is cleared only by an explicit
definitive refusal at send time, a receipt naming a retired binding or a
different input digest, or a stale delivered row reopened for a new thread.
Events: `wake_admission.dispatched`, `wake_admission.committed` (with
`input_digest` and `admitted_at`), `wake_admission.receipt_cleared`.

## Delivery layer (`codex_queue.py`)

For a candidate wake the adapter: refuses to send without an App Server
connection (`admission_unprovable`); reconciles an existing receipt first
(proof found -> commit without a second send, `wake_admission.reconciled`;
nothing post-dispatch visible yet -> `admission_pending`, the receipt is
RETAINED and nothing is resent, because an empty listing is never
authoritative refusal (Sol C05); uncertain -> no send,
`wake_admission.retry_pending`; a receipt naming a retired binding or a
different input digest is cleared); classifies the newest turn -- `idle`,
`stale`, or `active` (everything unproven, fail-closed); records the receipt
(`wake_admission.requested`); then either owner-starts an idle task, recovers
a proven-stale turn through `turn/interrupt` on exactly that turn id and
queues the wake into the same task (`wake_admission.stale_turn_recovered`),
or queues behind an active turn without interruption
(`wake_admission.queued`).

**Exact input (Sol C01).** A downstream match is a queue item or
`userMessage` turn item whose COMPLETE text equals the dispatched input
(contract prefix included); a substring carrying the event id, a quoted or
partial envelope, or a different candidate/generation never matches. The
proof's `input_digest` is computed from the observed text and must equal the
receipt's.

**Temporal evidence (Sol C02).** A match counts only with a parseable,
timezone-aware admission timestamp at or after the dispatch receipt: the
item's own timestamp, or -- when the item carries none -- its turn's creation
time, only when that turn was itself created at or after the dispatch (an
item steered into an older turn can only be proven by its own timestamp).
An exact-text item dated before the dispatch is an earlier attempt's; a
missing, malformed, or naive timestamp is uncertainty, never proof. A
temporal field that is present but not a usable string (a number, an
object, null) is present-but-invalid evidence about that item and never
falls back to the turn's creation time; and because steering can admit a
later item into an older turn, turn creation order never ends the
history scan early (Sol 1eab7d17 C01).

**One start gate (Sol C03).** Every start of a queued head -- a fresh
dispatch, an identical retry of a delivered/admitted wake, and a
queue-receipt reconciliation -- goes through `_start_head_if_safe`: an
active or unverifiable turn performs no external action at all (no
`thread/resume`, `thread/queue/start`, or `turn/interrupt`) and leaves the
head queued; a proven-stale turn is interrupted exactly once; only an idle
thread reaches the bounded start, which starts the owned head at most once.
Idle is authoritative only for a recognized ended turn status
(`completed`, `interrupted`, `failed`) or no turn at all; a missing, null,
non-string or unrecognized status is uncertainty and stays queued (Sol
1eab7d17 C02).

**One deadline (Sol C04).** `admission_wait_seconds` is one monotonic
deadline spanning every connect, scan, page, poll, and bounded cleanup of an
admission attempt (each call receives only the remaining budget; close gets a
fixed 0.5 s cleanup tolerance). Expiry reports `admission_uncertain`, releases
the claim, keeps the receipt, and never resends. With the production
`CodexRpcClient`, expiry mid-handshake and a close that overruns the
tolerance both go through the client's `abort` (SIGKILL of the whole
process group, reap, registry lease settlement) instead of a cancellation
that would spend the client's own termination grace or abandon a live
child (Sol 1eab7d17 C03). Teardown never settles group custody from the
leader's exit alone: `close`, `abort` and the failure-path terminate all
SIGKILL the whole owned process group (its id is the leader's pid, since the
child is launched in a new session) even when the leader has already exited,
verify within a short bounded window that no member survives, and release the
registry lease only once the group is gone and the leader's exit has been
observed; a repeat call re-verifies and re-kills a group that survived (Sol
bdad038c). The group is killed and verified BEFORE the leader is reaped, and
the reap is bounded: asyncio resolves a subprocess wait only once every
stdio pipe has disconnected, so a member forked at the instant of the first
signal that still holds a pipe would otherwise block an unbounded wait
forever. Once a group is conclusively gone its numeric id is retired for
that client: no later close, abort or terminate signals it again (the kernel
may have reused it for a foreign group), a group whose disappearance was
never established stays retryable, and a freshly spawned session reclaims
its id as owned (Sol 033eafc2).

**Definitive refusal (Sol C05).** Only an explicit refusal at send time makes
a resend provably safe and clears the receipt: the desktop owner discovery
proving no window owns the thread (`OwnerStartOutcome.refused`,
`owner_start_refused`), or the queue CLI process never spawning. A non-zero
or signalled CLI exit (a child killed after its queue write reports -9), a
lost response, a killed timeout, or a post-spawn registration failure keeps
the receipt for reconciliation (Sol 1eab7d17 C04).

**Stale classification (Sol C06).** An `inProgress` turn is stale only when
its own creation time is parseable, aware, and before the host boot; every
persisted progress entry is datable and none reaches the boot time; and the
owner-routed activity snapshot explicitly reports inactive. A post-boot turn
(even with an empty history), an undatable turn or entry, an unverifiable
scan, or an inconclusive owner snapshot is `active` and is never interrupted.

The production merge flow wires the journal sink to the durable event store.

## Regression coverage

`tests/test_codex_merger.py` (receipt and proof transitions in both project
keys, journaled events) and `tests/test_codex_queue.py` (the seven INFRA-301
regressions: reboot with a stale marker and no new item, stale-turn recovery
into the same task, an active turn queued without interruption, timeout
leaving the wake retryable, crash after external admission, identical
duplicate retry, conflicting retry and wrong task/generation/candidate), the
Sol 1ac287d8 correction suites `tests/test_wake_admission_exact_input.py`
(C01/C02: exact text, temporal evidence, real commit refusals),
`tests/test_wake_admission_turn_safety.py` (C03/C06: identical retries
against active/unverifiable/stale turns, stale-classification refusals) and
`tests/test_wake_admission_deadline.py` (C04/C05: one wall-clock deadline
under delayed transport and pagination, retained receipts across retries,
crash/expiry recovery, definitive-refusal controls), plus the merger-turn
production-shaped flow, merge-flow wiring, and process launcher suites.

## Live acceptance

Any later live canary uses a fresh ordinary candidate authorized separately.
