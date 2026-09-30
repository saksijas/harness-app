# INFRA-397 candidate notes — slice A: the in-flight review across a seat rotation

Ticket: *"Switching a role's runtime is a topology edit plus one supported
reconcile, reversible, with in-flight work preserved by exact identity."*

Slice A's finding is that the first diagnosis was backwards, and that
what is genuinely missing is ONE dispatch. No table, column, command,
event, refusal or requeue arm is added; the arm the first attempt added
is removed again; neither settlement fence is touched and no wake state
ever changes. What is added is that a candidate whose settlement is
fenced because the seat that submitted it was replaced is **re-offered
to the seat that holds the channel now**, so the operator no longer has
to tell it.

## What the first diagnosis got wrong

The first attempt read `wake_deliveries.state = 'admitted'` as *"the
Reviewer has fetched the packet and is reading it"*, concluded that a
seat rotation stranded that reading, and added a fourth arm to
`SeatReviewerChannels._requeue_wakes_held_by` to hand the wake back.

That premise is false, and the chain is short enough to check by hand:

* `state = 'admitted'` has **exactly one** writer —
  `CodexMerger.admit_wake` (`src/hermes_orchestrator/codex_merger.py`,
  the `UPDATE wake_deliveries SET state = 'admitted', …` compare-and-swap).
  Every other occurrence in `src/` is a `WHERE`/`SELECT`.
* Its callers are `MergeFlow.admit_wake` (pure delegation) and
  `CandidateAdmission.admit` (`review_intake.py`).
* `CandidateAdmission.admit`'s only caller is
  `MergerTurnService._settle_wake` (`merger_turns.py`), which is reached
  only from `_settle_and_release`, which is reached only with a durable
  `submitted_verdicts` row already reserved under the event id.
  (`cli.py`'s `PacketAdmission.admit` is a different class; `hermes_
  tools.py`'s is the issue queue.)

So **`admitted` means: a verdict has already been submitted and its
settlement is in flight** — past the admission compare-and-swap and its
durable binding, before `ReviewService.complete_review` writes the
`reviews` and `merge_settlements` rows. `packet-fetch` admits nothing.

Requeueing such a wake would have raced a settlement that never re-reads
the wake state, re-offered a candidate `merge_approved` was about to
merge, silently lost `complete_admitted_wake`'s terminal compare-and-set,
and left the new seat's `submit-review` refused on the verdict row's
primary key with no clearing command. The fourth arm is reverted.

## The corrected meaning of each wake state

| State | What it means | Rotation does |
| --- | --- | --- |
| `pending`, no dispatch receipt | queued, never offered | nothing (ordinary delivery picks it up) |
| `pending` under a dispatch receipt | a packet was dispatched to the retired binding, never admitted | **requeued** (arm 3) |
| `claimed` | a delivery was in flight to the retired binding | **requeued** (arm 2) |
| `delivered` | the packet is the Reviewer's; it may have been fetched and read; **no verdict exists** | **requeued** (arm 1) — this is the real "Reviewer died mid-read" state |
| `admitted` | a verdict was submitted and its settlement is running | **nothing to the wake**; reported as `admitted_unsettled_event_ids`, and re-offered to the new seat for re-review while the stale settlement stays fenced |
| `completed` | terminal | nothing |

The state the plan called "F" — a Reviewer that fetched a packet and
went away mid-read — is `delivered`, and arm 1 has always requeued it.

## The inventory row for `admitted`: recovered, and by what

Recovered by **`MergerTurnService.submit_review` from the new binding**
(`merger_turns.py`), through `_supersede_submission` — and, since slice
A, reached automatically, because the driver re-offers the candidate to
the new seat so that submission actually happens (see *The one residue*
below).

The settlement the old seat started is never resumed. Two deliberate
fences refuse to let a **retired** reviewer's approval merge:

* `MergerTurnService._settle_wake` (Sol 743338e2) compares the persisted
  submission's `reviewed_thread_id`/`reviewed_generation` against the
  live ready `reviewer_channels` row and returns the non-settling
  `stale_submission` outcome. Nothing is written; the wake stays
  `admitted` and the verdict row stays `submitted`.
* behind it, `ReviewService._stale_settlement_reason` (`reviews.py`, Sol
  165f5ee6 packet 3) fences the durable `merge_settlements` row the same
  way, with the `stale_settlement` outcome.

Both name the same escape — *"until a fresh generation-bound submission
re-approves the candidate"* — and it is that escape the re-offer makes
reachable without an operator: `submit-review` at the new generation
finds the stale `submitted` row, rebinds it with `_supersede_submission`'s
UPDATE-if-stale compare-and-swap, and settles the same event to a real
merge. Proven end to end in
`tests/test_reviewer_seat_flip.py::
test_the_rotated_seat_is_re_offered_the_in_flight_candidate_and_settles_
it`, through `candidate-ready`, `reviewer-seat register|rotate`, the
daemon tick, `review-context`, `packet-fetch` and `submit-review` only.

**Do not "fix" either fence.** Relaxing the first one so an admitted wake
settles on whatever binding is live lets a retired reviewer's approval
merge, which is exactly what Sol 165f5ee6 packet 3 forbids (it breaks
`tests/test_merger_turns.py::
test_fresh_generation_submission_supersedes_the_stale_settlement`).
Binding the settlement to the submission's own generation instead trips
the second fence — which is not listed in
`MergerTurnService._is_settling_outcome`, so it terminally settles the
very row the escape has to supersede, and completes the wake with the
pull request unmerged. Both were tried and reverted.

### The one residue, and how it is closed

After a rotation the new seat was never **told** it holds the candidate.
`MergerTurnService.outstanding_wake` returns the admitted wake, so
`MergerSession._review_step` never reached `_head_step`, no packet was
dispatched, and the new seat's `review-context` carried no pending
packet at all. The only thing that named the event was `reviewer-seat
bind|rotate`'s and `start-lane --lane review`'s
`admitted_unsettled_event_ids`, and the `review_seat.relaunched`
payload's copy of it — to an operator, who then had to hand the identity
to `submit-review` by hand. That is the hand chore INFRA-397 exists to
remove, so slice A removes it.

**The contract.** On a `SeatReviewDriver` tick, when the outstanding
wake is `admitted` AND its durable `submitted_verdicts` row is bound to
a `(thread, generation)` that is not the live ready channel's, exactly
one review packet for that candidate is dispatched to the seat the
channel is bound to now. Nothing else happens: the wake stays
`admitted`, no fence is relaxed, nothing is requeued, and the stale
verdict row stays `submitted` until the new seat's own `submit-review`
supersedes it through the already-proven `_supersede_submission` route.

* **One shared predicate.** `merger_turns._submission_binding_is_live`
  is Sol correction 743338e2's comparison, extracted.
  `_settle_wake` refuses `stale_submission` on its negation and
  `MergerTurnService.reoffer_stale_admitted_wake` fires on exactly the
  same negation, so the fence and the re-offer can never disagree about
  which seat a submission belongs to. There is no second copy of the
  comparison anywhere.
* **A merely slow settlement is never re-offered.** While the submission
  is still bound to the CURRENT seat the predicate holds and the re-offer
  returns `None` with no write, however many ticks run.
* **A settlement that may still be running is not re-offered either.**
  The shared predicate is read at two different times by two different
  processes, so a rotation can flip it while the submitting process is
  still inside its own settlement: it is not by itself proof that that
  process is gone. So the re-offer arm sits **below**
  `SeatReviewDriver._submission_past_grace` (the newest `submitted`
  verdict must be older than `settle_grace`, 60s by default) — the same
  guard that already keeps this tick from racing a `submit-review`
  process that is still settling its own verdict. Inside the window the
  tick writes nothing at all. Proven by
  `tests/test_reviewer_seat_flip.py::test_a_settlement_still_running_
  elsewhere_waits_out_the_submission_grace`, which suspends a settlement
  INSIDE `ReviewService.complete_review` and rotates the seat from
  there.
* **Exactly once per (wake, channel generation).** The packet body is a
  pure function of the event, the live generation and the one re-review
  notice line, so `codex_merger.wake_dispatch_key(project, event, thread,
  generation, body-digest)` is a pure function of them too. A packet
  already recorded under that key (in any state) short-circuits the
  dispatch with zero writes, and `AgentSeatPort.deliver` dedups on the
  same key anyway. A second tick writes nothing and falls straight
  through to the (still fenced) settlement.
* **Why it says why.** The body carries one line — *"Re-review: the
  previous Reviewer's verdict was submitted at a retired generation;
  re-review this candidate and submit again."* — in the existing
  rendered packet body, beside the existing contract header. No new
  field, column or reason vocabulary. `review-context`'s existing
  `pending_packet` is what names the packet to fetch.
* **One journal event.** The existing `wake_admission.requested`, with
  the existing fields plus `re_review: true`, emitted only when a packet
  was actually created. It carries `redelivered_under_receipt: false`:
  this path writes no dispatch receipt, and the wake's existing one
  still names the RETIRED binding, so claiming a redelivery under it
  would be false; `re_review` is what tells the packet apart.
* **`wake_deliveries` is never written.** Not the state, not the
  dispatch receipt, not the `stack_aggregate_*` admission binding. So an
  aggregate (stacked) member is re-offered by the same rule with nothing
  aggregate-specific read or written, and the superseding settlement
  consumes exactly the durable binding the wake was admitted under
  (`CodexMerger.admitted_stack_binding` →
  `merge.consume_admitted_binding`). The one case that still refuses is
  the pre-existing one: an aggregate revision that moved on while the
  seat was down answers `stack_binding_unavailable`, retryable with no
  write, exactly as it does today without the re-offer. The tests assert
  the wake row byte-for-byte, which is the proof that no binding can be
  disturbed.
* **Runtime scope.** The re-offer is the seat runtime's. The Codex
  App-Server deliverer has no `redispatch_review_wake`, so
  `reoffer_stale_admitted_wake` answers `None` for it — that runtime's
  reviewer is a thread, not a seat, and has no packet to be offered.
  In a MIXED deployment the lookup is made on `RoutedDelivery`, which is
  explicit-methods-only, so it carries an explicit per-project
  `redispatch_review_wake` forward (`merge_flow.py`); without it the
  duck-typed lookup would answer `None` for every project the moment a
  second runtime exists, and the whole re-offer would be inert in its
  own target topology. Proven on the real two-runtime `build_merge_flow`
  composition in `tests/test_merge_flow_routing.py::test_the_stale_
  admitted_re_offer_reaches_the_claude_stack_with_both_runtimes`.

### Known limits (pre-existing on main, not closed by this slice)

Both need a follow-up issue of their own — **the Coordinator should file
one against `merger_turns._is_settling_outcome` and `reviews.py`'s
second fence**; neither is touched here, and no re-offer creates them.

1. **A settling process that outlives the grace can settle the verdict
   with the PR unmerged.** If the old process is still alive past
   `_settle_wake`'s single binding read, it can reach
   `ReviewService.complete_review`, which writes the `reviews` row
   (`reviews.py`, `record_verdict`) BEFORE `merge_approved`'s
   settlement-claim fence answers `STALE_SETTLEMENT` — so the second
   fence is not zero-write in this case. Back in `_settle_wake`,
   `complete_admitted_wake` then runs unconditionally, and
   `_is_settling_outcome` counts `stale_settlement` as settling (its
   non-settling tuple lists only `stale_submission`, `admission_race`
   and `coordinator_action_pending`). End state: verdict row `settled`,
   wake `completed`, pull request unmerged — and the new seat's
   `submit-review`, if a packet was already re-offered, is refused by
   the outstanding-wake gate. The grace makes this window small; it does
   not close it.
2. **An in-flight `merging` settlement is exempt from the second
   fence.** `reviews.py` deliberately lets a settlement row already in
   `merging` finish, so the retired seat's merge can still land while
   the new seat is re-reviewing. If the new seat then answers
   `corrections_required`, the issue goes back to the lead with the pull
   request already merged.

Code: `merger_turns._submission_binding_is_live` and
`MergerTurnService.reoffer_stale_admitted_wake`;
`ClaudeMergerDelivery.redispatch_review_wake` and `RE_REVIEW_NOTICE`
(`claude_merger_delivery.py`); the `reoffered` arm of
`SeatReviewDriver._review_step` (`merger_session.py`).

## What is kept from the first attempt

All of it is inert and correct:

* the four `stack_aggregate_*` columns in
  `_WAKE_DELIVERY_PROOF_FIELDS` — an admission binding must never survive
  a requeue and be consumed against a superseded aggregate revision. In
  practice they are always NULL for the three requeued shapes, because
  only `admit_wake` writes them, in the same statement that sets
  `state = 'admitted'`;
* the `bound = prior_state in ("delivered", "admitted")` payload fix in
  the `wake.requeued_for_seat_rotation` event — `delivered` and
  `admitted` hold the retired binding on the wake's own
  `thread_id`/`generation`, `claimed` and dispatched-`pending` hold it on
  the dispatch receipt;
* `ReviewSeatRecovery._install`'s `admitted_unsettled_event_ids` read,
  moved inside the transaction after the channel move, so the report and
  the `review_seat.relaunched` payload describe the state the rotation is
  leaving behind.

## Tests

Every test reaches its state through production entry points. None
fabricates `admitted` with a raw `UPDATE`; the four that did, and
asserted a requeue, are deleted.

`tests/test_reviewer_seat_flip.py`:

* `_admit_through_production` — `candidate-ready` → `reviewer-seat
  register|rotate` → daemon tick → `review-context` → `packet-fetch` →
  daemon tick → `submit-review` (approve) with the settlement's own
  `GitHub.discover_pull_request` failing once, which is the documented
  failure shape and the only way production reaches an `admitted` wake
  with an unsettled verdict.
* `test_rotate_never_touches_a_genuinely_admitted_wake_and_reports_it` —
  the ROTATION itself: whole row untouched, no
  `wake.requeued_for_seat_rotation`, `admitted_unsettled_event_ids`
  names it, `reviewer_seat.rotated`'s `requeued_event_ids` is empty.
* `test_the_rotated_seat_is_re_offered_the_in_flight_candidate_and_
  settles_it` — the new behaviour end to end. One tick dispatches
  exactly one packet to the NEW session; the wake row and the verdict
  row are byte-for-byte unchanged and the wake is still `admitted`; the
  only journal event is `wake_admission.requested`; `review-context`
  names the packet; a SECOND tick changes nothing at all; `packet-fetch`
  shows the re-review line, `event=<id>` and `generation=7`; then
  `submit-review` supersedes and merges, leaving exactly one `reviews`
  row, one `settled` merge settlement, a `completed` wake, one merge
  call — and the retired seat's late `submit-review` at generation 6
  refused with zero writes.
* `test_a_settlement_still_running_elsewhere_waits_out_the_submission_
  grace` — the ordering. `_settle_blocked_inside_the_merge`, the second
  production seam, suspends the settlement INSIDE
  `ReviewService.complete_review` — the process is alive on the stack,
  not raised out of it — and the seat is rotated from there. A tick
  inside the grace re-offers nothing and changes no row anywhere; the
  clock then moves past `settle_grace` with that process still
  unfinished and exactly one packet is dispatched to the new session,
  with the wake still `admitted` and the verdict row unchanged. Nothing
  merges and no `reviews` row is written.
* `test_a_merely_slow_settlement_is_never_re_offered_to_its_own_seat` —
  the double-review hazard. No rotation; the settlement's external step
  keeps failing across three ticks. No packet is ever dispatched, every
  durable row is byte-for-byte unchanged (only the driver's own repeated
  failure report is appended to `events`), `review-context` shows no
  pending packet, and `reoffer_stale_admitted_wake` asked directly
  answers `None` with no write.
* `test_the_managed_lane_relaunch_reaches_the_same_re_offer` — the
  automatic lane. The real `ReviewSeatRecovery` (only the liveness probe
  and the cmux seater doubled) relaunches the dead MANAGED seat, leaves
  the wake verbatim and names it in `admitted_unsettled_event_ids`; the
  very next driver tick re-offers the candidate to the relaunched
  session, with no operator step in between.
* `test_rotate_requeues_a_wake_the_dead_seat_had_only_fetched_and_the_
  new_seat_settles` — the real mid-read state (`delivered`, no verdict
  row anywhere): requeued exactly once, exactly one packet to the new
  seat however often the tick runs, then fetched, submitted and settled
  end to end.

`tests/test_merge_flow_routing.py`:

* `test_the_stale_admitted_re_offer_reaches_the_claude_stack_with_both_
  runtimes` — the mixed topology, on the real two-runtime
  `build_merge_flow` composition: the rotated Claude seat IS re-offered
  through `RoutedDelivery`, and the Codex-routed project answers `None`
  with zero writes and no `AttributeError`.

The managed lane's relaunch reads the same list from the same store and
leaves the same row alone:
`tests/test_review_seat_lane.py::test_an_admitted_wake_is_named_in_the_
relaunch_event`.

**Not covered by a test, and why.** A stacked/aggregate member's
re-offer is proved by construction rather than by its own scenario: the
re-offer path reads and writes no aggregate column, and the two rotation
tests assert the whole `wake_deliveries` row byte-for-byte across the
dispatch, so the `stack_aggregate_*` admission binding demonstrably
survives for the superseding settlement to consume. Building a genuinely
admitted aggregate member through production entry points needs an
aggregate designation harness this file does not have; if that ever
regresses it regresses in `consume_admitted_binding`, which has its own
proofs.

## Slice B — `roles status`' review-lane seat view

> **Corrected later.** Two rules recorded in this section and in
> "Slice B critique (on `e94ae307`)" below were superseded by the
> 2026-09-22 correction at the end of this file: the `stale`
> decision no longer reads `_SEAT_OFFERED_STATES` or a dispatch
> receipt's age, and the seat word for a moved binding is
> `seat_generation_stale`, not `channel_mismatch`. Read that
> section for what the code does now.

**The gap.** `role_reconcile._walk_merger` walks reviewer channel ->
package only, so a seat-routed project read `adopted` whatever had
happened to its seat: no worker binding, a re-registered session the
channel never rotated onto, or work waiting on a session that stopped
fetching.

**The change.** `role_reconcile._review_seat_view` builds a `seat`
object for the merger row of a project whose READY channel names
`reviewer-seat:<project>`, from rows the code base already reads,
through their existing readers — no new table, column or command:

* the seat cell's active `worker_bindings` row (session, worker
  generation, profile) — the lane's `_active_seat` read;
* `review_seat_lane.managed_seat_session` — INFRA-396's
  `managed_launches` proof, lifted out of
  `ReviewSeatRecovery._managed_session` unchanged so both share it;
* `reviewer_channel_store.seat_matches_channel` — the one staleness rule
  every delivery uses;
* `reviewer_channel_store.admitted_unsettled_event_ids` — lifted out of
  the store method unchanged;
* the sign of life: the bound session's newest
  `seat_packets.received_at`. Chosen because it is the one durable row
  the seat's OWN process writes (`packet-fetch`), keyed by the exact
  session id. `wake_admission.*` events are written by the daemon, and
  `submitted_verdicts` is keyed by thread and channel generation, which
  a replacement session shares — neither proves the bound session did
  anything. No heartbeat was added;
* the oldest wake still waiting on the seat (`pending`/`claimed`/
  `delivered`/`stalled` with `dispatch_thread_id` or `thread_id` = the
  seat cell), aged from `dispatched_at` — display only; see "Slice B
  critique" for what `stale` is decided on.

`seat.status` is one word — `adopted`, `seat_unbound`,
`channel_mismatch`, `stale` (30 minutes, `SEAT_STALE_AFTER`) — and each
non-`adopted` word carries the existing command that clears it
(`start-lane --lane review`, `reviewer-seat rotate` with the exact
session and generation, `wake-deliver-administrative
--requeue-stalled`). Meanings and the full table are in
`docs/operations/role-runtime-switch.md` section 4.

**Decisions.**

* *The row status stays in the existing vocabulary.* A non-`adopted`
  seat word turns a row that would have read `adopted` into `stale`,
  with the reason led by the word (`seat_unbound: …; clear with
  `…``) — the same shape INFRA-395 gave `binding_drift:`. A new row
  status would have fallen out of every counter (`ReconciliationView`,
  the dashboard's roles line, `test_counts_sum_to_the_number_of_
  reported_roles`), so the aggregate would have kept reading "all
  adopted". `drift`/`unproven` rows keep their reason; the `seat` object
  is still attached.
* *No probe.* `roles status` is a read and stays one: nothing is
  written, launched or probed, so no status says "alive" or "dead".
  The cost is stated in the runbook: a dead seat with nothing
  dispatched, or one that died mid-review, reads `adopted`. `stale`
  names `start-lane --lane review` (it probes, and leaves a live MANAGED
  seat alone) and never a rotation. (Corrected by the critique below:
  this bullet first accepted "a healthy review longer than 30 minutes
  reads `stale`" and said start-lane leaves any live seat alone.)
* *A channel that is not `ready` gets no seat view.* That row already
  reads `missing` / `no ready merger channel`, and `replacing`/
  `uncertain` are operator-owned recoveries with their own commands.
* *Codex/hermes rows are untouched.* `RoleDrift.seat` is `None` and
  `as_dict` then omits the key: the whole `--json` payload and the human
  output for a Codex-routed project were compared byte for byte between
  the base (`21d40cbb`) and this branch's source on one database, and
  `tests/test_roles_status_review_seat.py` pins the row's exact text.

**Where the plan was wrong.** It put `_walk_merger` at
`role_reconcile.py:400-458`; after INFRA-395 it is at `:422`. It
proposed reading the channel's journaled `BoundSeat` generation against
the active binding by hand — `seat_matches_channel` already is that
comparison (and also checks the session). It proposed the reason
`seat_binding_stale`; the three words above separate the three different
clearing commands instead.

**Proofs** (`tests/test_roles_status_review_seat.py`, all through
`cli.main roles status`, JSON and human forms, each with a
whole-database zero-write comparison): Codex row byte-identical;
hand-launched seat `adopted`/`managed: false`; managed seat `managed:
true` (and a managed launch of ANOTHER session does not count);
`seat_unbound`; `channel_mismatch`, then the printed command run and the
row back to `adopted`; `stale`; a recent fetch by the bound session (not
by another one) keeps `adopted`; work waiting under the constant keeps
`adopted`; a stalled wake names the requeue command; an admitted
unsettled wake is listed and changes no status.

## Slice B critique (on `e94ae307`)

Source: `artifacts/agent-orchestration/infra397b-critique-e94ae307.md`.
No Critical: nothing automatic acts on the row status — the only actor
is an agent reading `roles status --json` and running the printed
command. Two Important findings, one Too-defensive and one Minor were
applied; each behaviour change has a test that failed first.

* **I-1 — every healthy review longer than 30 minutes read `stale`.**
  `SeatReviewDriver` dispatches one wake at a time and a review fetches
  its packet once, at the start, so the waiting `delivered` wake IS the
  review in progress: its age plus "no fetch since" was true of every
  long review. `stale` is now decided only on work OFFERED AND NOT
  FETCHED — the oldest wake dispatched to the seat in `pending`,
  `claimed` or `stalled` (`_SEAT_OFFERED_STATES`), older than
  `SEAT_STALE_AFTER`, with no packet fetch by the bound session in that
  window. `delivered` stays in the `waiting_*` display fields (the
  in-review age) and never decides. **The cost, said plainly: a seat
  that died MID-REVIEW reads `adopted`, and keeps reading it** — the
  same class as "died with nothing dispatched". A large
  `waiting_age_seconds` on `waiting_state: delivered` is a hint to look
  at the terminal, not a status. Tests: a `delivered` wake dispatched 45
  minutes ago with its packet received 45 minutes ago reads `adopted`
  (row and seat), `waiting_state == "delivered"`, age ~2700 s; a
  `delivered` wake with no packet row at all reads `adopted`; a
  dispatched `pending` wake with a 45-minute-old unfetched packet reads
  `stale`; an offered `stalled` wake behind a two-hour `delivered` one
  reads `stale` and names the OFFERED wake while the display shows the
  `delivered` one.
* **I-2 — the printed command walked an agent into a second Reviewer.**
  `start-lane`'s process probe matches the session id in argv, which a
  hand-run `claude` lacks, so beside a live hand-launched Reviewer it
  relaunches and rotates the channel away mid-review; with no binding
  (`seat_unbound`) it cannot probe at all. For `managed: false` (`stale`,
  `channel_mismatch`) and for `seat_unbound` the detail — and so the
  row's reason — now says: confirm the hand-launched seat is gone or
  stop it first; `start-lane --project P --lane review` LAUNCHES a
  managed Reviewer and opts the project into managed recovery; the
  hand-run alternative is `reviewer-seat register` then `reviewer-seat
  rotate`. A MANAGED seat keeps the bare command plus "if start-lane
  reports seat_alive, nothing needs clearing". `clearing_command` itself
  is unchanged (one command string); the warning sits in `detail`, which
  the reason prints BEFORE the command. The runbook's false sentence
  ("leaves a live seat alone") now says MANAGED, with a paragraph on the
  hand-launched case. Tests: the hand-launched stale, `channel_mismatch`
  and `seat_unbound` fixtures pin the warning text exactly; a new
  managed stale fixture pins the bare command and the absence of the
  warning.
* **T-1 (deleted).** The `except sqlite3.OperationalError` around the
  `seat_packets` read, and `import sqlite3`. Unreachable
  (`Database.open` migrates; the read-only dashboard refuses a
  mismatched schema), untested, and harmful: it would have swallowed
  "database is locked" into "no sign of life".
* **M-2 (deleted).** `seat.channel_state`: the view exists only for a
  `ready` channel, so it never varied. The human line prints
  `channel_generation=N` where it printed `channel=ready/N`.
* **M-1 (known, NOT fixed here).** The dashboard
  (`dashboard_render.py:1641-1657`) and Photon
  (`remote/photon_status.py:118-131`) row trailers prefer `gen N` over
  the reason, so a seat-stale merger row renders `merger stale gen 6`
  with neither the seat word nor the command: the stale count goes up
  with no explanation outside `roles status`. A pre-existing trailer
  rule that every `stale` row shares; not slice B's to change.

## What slice C still owes

* **Slice C — the runbook.** `docs/operations/role-runtime-switch.md`'s
  flip/rollback rewrite. The rotation entries slice A proved are needed
  are already written there ("Rotating a Reviewer mid-review"); what
  slice C still owes is the flip/rollback rewrite around them, plus:
  * **"Do not rotate a live Reviewer that may still push a reviewer-fix
    commit."** `check_submission_gates` protects the verdict and the
    correction row, but nothing protects a `git push` to the candidate
    branch: it moves the remote head and the next settlement then fails
    the exact-remote-head admission gate
    (`CandidateAdmission._run_checks`), stranding the re-offered
    candidate. That is INFRA-398's Ponytail gate, not a mechanism to
    build here.
  * **"An `admitted_unsettled_event_ids` entry means an in-flight
    settlement the rotation walked past."** It is no longer a manual
    step: the next daemon tick re-offers that candidate to the new seat,
    which fetches the packet and submits its own verdict, superseding
    the fenced one. The runbook entry is now "expect one re-review, and
    do not hand-run `submit-review` for it"; the hand form
    (`submit-review --event <id> --candidate-sha <sha> --thread <seat>
    --generation <new>`) remains the fallback if the seat is not up.

## The merge up to main (2026-09-22)

This branch was 38 commits behind `origin/main` and carried INFRA-395 as
its own unsquashed commits (`589a234d..21d40cbb`). Main has since
squash-merged INFRA-395 itself (`354cd272`, PR #351) from
`prep/infra-395-coordinator` @ `831b41d7` — and `21d40cbb` is a strict
ANCESTOR of `831b41d7`, so every 395 file on this branch was an earlier
draft of work main now owns in its corrected form. Every conflict in a
395-only file was therefore resolved to main's side, not as a choice
between two behaviours but as dropping a superseded draft: the merged
tree's diff against `origin/main` is now exactly slice B's own seven
files (`role_reconcile.py`, `review_seat_lane.py`,
`reviewer_channel_store.py`, `cli.py`, `tests/test_roles_status_review_
seat.py`, this file and the runbook) and nothing else. The clearest
proof that it had to go this way: main's 395 correction `35a50008`
DELETED `OrchestratorWorkspaceRetirement`, the class this branch's 395
draft wired into the daemon — an auto-merge left the wiring in `cli.py`
against a class that no longer exists, and it was removed.

Three conflicts were genuine unions and were resolved hunk by hunk:

* `role_reconcile.reconcile_roles` — main added
  `_with_blocked_channel(reason, chain.session_id, blocked)` (the
  control-channel refusal clause) on the exact line slice B put its seat
  override on. Both are kept, with the seat override FIRST and the
  blocked-channel clause appended last, so the clause annotates whichever
  reason the row ends up with — the seat word's included.
* `review_seat_lane._managed_session` — main enriched the docstring of
  the inline query that slice B had lifted to the module-level
  `managed_seat_session`. The extraction is kept (`roles status` needs
  it) and main's explicit `SELECT 1 FROM managed_launches m JOIN
  cmux_surface_bindings b` parenthetical folded into the shared
  docstring.
* `docs/operations/role-runtime-switch.md`, "What is still not built" —
  slice B's correction (the seat view is built; only slice C is owed) is
  kept, and so is main's new INFRA-417 paragraph on `duo-check`'s Merger
  probe no longer being Codex-only, which replaced the stale
  "still reads the Merger task through the Codex App Server" sentence.

**The slice's behaviour still holds after the merge.** Everything
`_review_seat_view` reads is unchanged on main: `_Chain` keeps
`project_key`/`stage`/`generation`/`cell_or_seat_id` and `_LIVE_STAGES`
is still `{seat_unproven, ready}` (main's `_walk_lane` refactor changed
only how the surface binding row is selected); `reviewer_seats.
reviewer_seat_cell_id`, `reviewer_channel_store.seat_matches_channel`
and `review_seat_lane`'s managed-launch query are untouched by main
(`reviewer_channel_store.py` has no main change at all since this
branch's base, and `review_seat_lane.py`'s has no signature change);
`worker_bindings`, `seat_packets` and `wake_deliveries` keep every
column the view reads; and the `wake_deliveries` state vocabulary is the
same eight words it was when `_SEAT_WAITING_STATES` and
`_SEAT_OFFERED_STATES` were written — `publication_refused` and
`rejected` already existed at the base and are still deliberately
outside both tuples, because neither is a wake waiting on the seat.
`ReconciliationView.as_dict` still omits `seat` when it is `None`, so a
Codex-routed row's payload is byte-identical. Main's INFRA-417 seat
probe in `duo-check` reads some of the same rows but is a separate
command with its own vocabulary (`seat_generation_stale`); it neither
feeds nor is fed by this view.

One naming note from main's tip: INFRA-394 renamed the system to Harness
and made `harness` the launcher's first-class name, keeping
`hermes-orchestrator` as an alias on the same entry point until stage 5
retires it. Every command this view prints keeps the `hermes-orchestrator
...` spelling, which is what `review_seat_lane`'s own printed commands on
main still use — so the two stay consistent, and both move together when
stage 5 lands.

## Slice B correction (2026-09-22): two Reviewer packets on `d1989755`

### Packet 1 — the printed clearing command did not clear the status

**The Reviewer is right, and the reproduction is exact.** The seat view
aged its `stale` decision from `COALESCE(dispatched_at, updated_at)` over
`_SEAT_OFFERED_STATES`, which included `pending`. Every requeue path
leaves the dispatch receipt in place and writes only the state, the
claim and `updated_at`:

* `administrative_wake_delivery.AdministrativeWakeDeliveries.requeue_stalled`
  (`:783`) — `SET state = 'pending', claim_token = NULL, claim_expires_at
  = NULL, updated_at = ?`;
* `merger_turns._requeue_stalled_wake` and
  `codex_merger._requeue_expired_claims` (`:740`) — the same three
  columns.

and `codex_merger.CodexMerger.record_wake_dispatch` (`:5412`) reuses the
STORED `dispatched_at` whenever the redispatch carries an unchanged
dispatch key (it writes nothing at all in that branch). So a receipt's
age is the age of a possibly superseded offer, and running the printed
`wake-deliver-administrative … --requeue-stalled` left the row reading
`stale` off that receipt — with the clearing command then escalating to
`start-lane --lane review` against a healthy bound seat, the exact
launch the second acceptance bullet exists to prevent.

**What decides now.** `stale` is decided on what is durably true of the
SEAT, in exactly two shapes, and never on a receipt:

* a LIVE OFFER — a `pending` or `claimed` wake whose dispatch receipt
  names a `seat_packets` row that is still `published` — aged from that
  PACKET's `created_at`. The offer is looked up through
  `seat_packet_wakes.unfetched_packets`, the reader
  `wake-deliver-administrative --list-pending` already answers "offered
  and not fetched" with; the join is the receipt's own dispatch key,
  whose first 32 characters ARE the packet id
  (`claude_seat_adapter.deliver`, `PACKET_ID_LENGTH`);
* a `stalled` wake — a turn that ended with no verdict — aged from the
  row's own `updated_at`, which is the column `--requeue-stalled` writes.
  So running the printed command clears the status it was printed for.

`_SEAT_OFFERED_STATES` is gone. `_SEAT_UNFETCHED_STATES` is
`("pending", "claimed")` and decides nothing by itself — it only says
which states can still hold a live offer.

**Why `stalled` is NOT in the unfetched set.** Every writer of that
state moves the row from `delivered`/`admitted`: `merger_turns.
_mark_wake_stalled` (`:2592`), `merger_turns._retain_start_failure`
(`:3015`) and `completed_turn_stall` (`:1209`). A stalled wake's packet
was FETCHED, so it is never "offered and not fetched"; the candidate's
own words for it ("was offered … and is unfetched") were untrue. It now
has its own sentence.

**Two display fields were added** because conflating the display age
with the decision age is what hid this. `waiting_*` stays the oldest
waiting wake (display), and its age is now `MAX(dispatched_at,
updated_at)` — the row's own last movement, so a requeue resets it —
while `decided_event_id` / `decided_age_seconds` name the wake the
decision is actually made on and the age it compares. The human line
prints `decided_age_seconds` beside `waiting_age_seconds`.

### Packet 2 — the view was a fourth copy of readers main already extracted

**The Reviewer is right.** `role_reconcile._review_seat_view` re-inlined
the active `worker_bindings` query and the `seat_matches_channel` rule
that `claude_merger_delivery.active_seat_ref` (`:216`) and
`seat_not_ready_reason` (`:254`) already answer, and coined
`channel_mismatch` for the state INFRA-417 had already named
`seat_generation_stale`. This branch's own merge note even recorded the
divergence ("a separate command with its own vocabulary … it neither
feeds nor is fed by this view") instead of closing it.

**The second-mechanism search.** Every place that answers "is this the
exact seat the ready channel was bound to?", and what each one is now:

| Mechanism | Where | Now |
| --- | --- | --- |
| The deliverer's refusal | `claude_merger_delivery.ClaudeMergerDelivery._seat_refusal` → `active_seat_ref` + `seat_not_ready_reason` | THE derivation — unchanged |
| The deliverer's resolver | `claude_merger_delivery.seat_ref_from_active_binding` | calls `active_seat_ref` — unchanged |
| `duo-check`'s Merger probe | `duo_check.probe_merger_seat` (`:763`) | calls the same pair — unchanged |
| `roles status`' seat view | `role_reconcile._review_seat_view` | **was a fourth inline copy; now calls the same pair** |
| The remedy text | `duo_check.seat_not_bound_remedy` | **moved to `seat_remedies.seat_not_bound_remedy`; `duo_check` re-exports it** |
| The sign-of-life read | `duo_check.probe_merger_seat` and this view both read `MAX(seat_packets.received_at)` | see the divergence below |
| "Offered and not fetched" | `seat_packet_wakes.unfetched_packets` (`:518`), `codex_merger._seat_dispatch_holder` (`:603`) | the view now reads `unfetched_packets` instead of inferring it from a wake state |

`seat_remedies` is a new leaf module with no orchestrator imports,
rather than `role_reconcile` importing `duo_check`: `duo_check` pulls in
`codex_rpc` and `channel_hub` at module load, and this view deliberately
imports its seat readers only for a seat-routed project (`e94ae307`).
The text is byte-identical for `duo-check`; the only parameter is a
command `prefix`, so `roles status` can print
`hermes-orchestrator start-lane …` (a line an agent runs as-is) from the
same words `duo-check` prints bare inside its report. That is the one
divergence I kept, and it is a rendering difference, not a second
spelling.

**One divergence I kept deliberately, and why.** `duo-check`'s probe
reads `MAX(received_at)` scoped to `(project_key, seat_id)`; this view
scopes it to `(seat_id, session_id)` of the BOUND session. They are
answering different questions. The probe's is "has this seat ever
fetched anything" — evidence only, printed beside an `ok` result and
never used to decide it, so a rotated seat's predecessor counts
harmlessly. This view's is "has the session that is bound RIGHT NOW
shown a sign of life inside the last 30 minutes", and there a
predecessor session's fetch would suppress a genuine `stale` on the
replacement. Forcing sameness here would make the view wrong; the two
reads stay separate and each says what it is for.

**`roles status`' `stale` vs `--list-pending`'s `stale`.** They are
different words for different things, and that is right:

* `wake-deliver-administrative --list-pending` reports a WAKE STATE. Its
  `stale` is `wake_deliveries.state = 'stalled'`: this candidate's turn
  ended with no verdict and nothing moves it until it is requeued. It is
  true the instant it happens, with no age threshold, and it says
  nothing about any seat.
* `roles status`' seat `stale` is a statement about the SEAT: work has
  been sitting on it for over 30 minutes with no packet fetch by the
  bound session. It is "undeliverable as it stands" in the sense that
  looking at the Reviewer is the next step — never a verdict that the
  process is dead, because nothing is probed.

A stalled wake is the one input BOTH read, which is why this view prints
the listing's own `--requeue-stalled` command for it — and why the round
trip through `cli.main` is now a test. The runbook says all of this in
the seat table's surrounding prose.

### Two candidate tests were removed as unreachable premises

* `test_a_delivered_wake_never_fetched_is_still_adopted` — on a seat a
  wake reaches `delivered` ONLY by `_reconcile` committing the seat's
  own durable receipt (`channel_receipt_admitted`), i.e. after a fetch.
  "`delivered` and never fetched" is not a state the seat route can be
  in; the property it meant to pin (a review in progress never decides)
  is pinned by
  `test_a_review_in_progress_longer_than_the_constant_is_still_adopted`,
  which now asserts `decided_event_id is None` against a REAL delivered
  wake.
* `test_an_offered_wake_behind_a_long_review_still_reads_stale` — it
  fabricated two wakes out at once. `_reviewer_is_held`
  (`transport_state.WAKE_DELIVERY_HOLDS_REVIEWER_UNCONDITIONALLY` =
  `{delivered, admitted}`) means no second wake is ever claimed behind a
  `delivered` one, so the shape cannot occur. The display-vs-decision
  split it existed for is pinned instead by the same delivered-review
  test (display names the wake, `decided_*` is `null`).

### Tests

All of `tests/test_roles_status_review_seat.py` is now driven through
the real writers: `CandidateEmitter.emit` → `ClaudeMergerDelivery`
(receipt + `published` packet in one transaction), `ClaudeCodeSeat
Adapter.receive` (what `packet-fetch` runs), a real daemon tick for the
admission, `MergerTurnService._mark_wake_stalled` for the stall, and
`_admit_through_production` for a genuinely `admitted` wake. The only
value a test sets directly is `SeatShapedFlow.clock`, the harness clock
those writers already read. New:

* `test_the_printed_requeue_command_clears_a_stalled_seat` — stalled →
  run the PRINTED command through `cli.main` (`shlex.split`, so it is
  the printed line and not a paraphrase) → the row reads `adopted`, with
  `dispatched_at` and `dispatch_key` asserted UNCHANGED across the
  requeue, so nothing but the new rule can explain the change.
* `test_a_redispatch_under_the_same_key_is_aged_from_its_current_packet`
  — a real second delivery pass under the unchanged key is a no-op on
  both rows, and the reported age equals the packet's own `created_at`
  age (±5 s), neither reset nor read from the receipt.
* `test_the_seat_words_and_remedies_are_the_ones_duo_check_prints` —
  both not-ready states, asserted against `duo_check.probe_merger_seat`'s
  own output and `seat_not_bound_remedy`'s own text.
