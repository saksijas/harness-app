# INFRA-318: prove owner-only Reviewer admission from the Desktop transcript

## Blocker

`CodexQueueDelivery.deliver` refused every candidate wake with
`admission_unprovable` whenever no App Server proof surface (`rpc_factory`,
the owner-control proxy socket) existed, even though the managed
`OwnerTurnStarter` was wired and, since INFRA-316, can both start the turn and
read the owning window's transcript. On this host the proxy socket is absent,
so generation 15's INFRA-317 stall-and-retry of the INFRA-314 wake ended in
`admission_unprovable` with the wake left `pending`.

## Repair (`codex_queue.py`, owner-only branch)

When `rpc_factory` is absent and the owner adapter exposes
`thread_transcript`, delivery takes an owner-only branch; with neither
proof-capable surface the existing `admission_unprovable` refusal is
unchanged, and every RPC-backed behavior is untouched.

1. **Reconcile first.** A receipt naming another thread, generation or input
   digest is cleared. The owner transcript is read under the single admission
   deadline; no snapshot, another thread's snapshot, an open newer edge, an
   unreadable queue or a failed read is `admission_uncertain` (claim released,
   receipt kept, no start). A single live (`inProgress`) turn whose
   `userMessage` carries the complete rendered input and started at or after
   the receipt is reconciled as `reconciled_admitted` with no second start;
   two such turns, or one this attempt cannot bind to, are uncertain.
2. **Eligibility.** The task must be idle right now: runtime status `idle`, no
   turn in progress and no queued request; otherwise `task_active` (no start,
   no receipt written).
3. **Receipt semantics (Sol 44fdc2ba C04).** A retained receipt with no
   live exact turn is reconciled from an ENDED exact turn that started at or
   after the receipt -- that turn IS this receipt's admission (a lost start
   response whose turn has since finished), committed as
   `reconciled_admitted` with no further start: one total start per receipt,
   ever. Completed evidence never authorizes a fresh start; with no visible
   landing the wake stays `admission_pending`, never a resend. The only
   supported continuation is the explicitly authorized strict one
   (INFRA-317's `wake-stall-completed-turn`), which retires the consumed
   receipt durably and records the consumed turn; turns named by those
   markers (`CodexMerger.consumed_turn_ids`) are never reconciled again on
   either path and never count as a fresh start's new turn.
4. **Evidence (C06, C07).** Every relevant exact match is counted TOGETHER
   before any proof is selected: all live exact matches plus, under a
   retained receipt, every ended exact match started at or after that
   receipt. An exact `userMessage` without an item id, or one the native
   snapshot attributes to another task (`params.threadId`), anywhere in
   that set, or more than one match, is uncertainty -- `admission_uncertain`,
   receipt retained -- never filtered away to manufacture uniqueness, never
   "the live one wins", and never stamped with the requested task's
   identity. A missing or null queue listing is unverifiable, and so is any
   queued input part whose type is missing or not the supported `text`
   form; only an explicit listing of proven representations is evidence.
5. **Start (C08).** Before any start the single admission deadline must still
   have budget; the receipt is recorded (idempotent under the same key), the
   pre-start set of turn ids is remembered, and the turn is started only
   through `OwnerTurnStarter.start` with the complete rendered wake, awaited
   under the REMAINING deadline. A timeout or cancellation is a possible
   admission: the receipt is retained (`owner_start_timeout`) and the next
   retry reconciles exactly. An authoritative owner refusal ALSO retains the
   receipt (`owner_start_refused`): a refusal is not proof nothing was
   admitted, and an ordinary retry without new proof never starts again.
6. **Proof.** The transcript is polled under the same deadline for ONE new
   turn (absent from the pre-start set and never a consumed one) whose
   `userMessage` carries the complete rendered input and started at or after
   the receipt; that yields the `turn_item` proof committed as
   `owner_started`. Nothing found is `admission_unproven`; an unverifiable
   last read or deadline expiry is `admission_uncertain`; either keeps the
   receipt and leaves the wake retryable, and the next retry reconciles the
   live or ended turn without a second start.

No Candidate, wake, task, generation, lease, Review or input identity is ever
duplicated; a standalone stdio App Server is never used as the owner.

## Verification

`tests/test_wake_admission_owner_only.py` (real delivery adapter, real merger
and database, transcript parsed by the real snapshot parser): owner-only
success with the whole row and proof, lost-response reconciliation within the
attempt and on retry without a second start, missing/partial/unreadable
transcripts never starting, wrong or partial input and a pre-dispatch item
never proving, ambiguous live turns, active tasks (in-progress turn, active
runtime, queued request), the single-deadline bound with slow transcript reads
and with a hanging owner start (retained receipt, later reconciliation
without another start), the neither-adapter refusal, owner refusal retaining
the receipt with no unproven second start, a lost response followed by a
completed exact turn reconciled with one total start, a consumed turn never
authorizing further starts, a foreign-task exact turn refused after the start
and during retained-receipt reconciliation, and an id-less exact item in one
or two fresh turns counted as uncertainty.

## Live acceptance

Retry the preserved INFRA-314 wake once through the supported path: the same
Sol task admits the exact input in a new turn and submits its real structured
verdict.

## Correction lineage

This candidate is the cumulative corrected INFRA-316 -> INFRA-317 -> INFRA-318
lineage: Sol corrections a9fc693f and 6713bfdd (INFRA-316: Sol writer
authority, manifest identity and exact-row custody bound into the pending
reconciliation CAS; replay authority from the atomic commit record), a22a76f5
(INFRA-317: the same bindings in the stall transition, one authorized
continuation, honest crash/replay states, full proof/receipt binding,
identity-token conflict detection) and 44fdc2ba (INFRA-318: the owner-only
path's continuation custody, observed task identity, id-less match ambiguity
and the owner-start deadline) are applied together, because each later
transition inherits the earlier module byte-for-byte and Sol reported the
inherited findings on every issue. The INFRA-317 candidate carries the same
implementation; this document is the INFRA-318-specific record.
