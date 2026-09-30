# INFRA-383: advance review while the publication slot waits

This candidate has two slices on one branch. Slice 1 offers queued
candidates for advance review while the slot waits. Slice 2 consumes
the recorded evidence when the slot frees. Sections 1 to 7 cover slice
1, section 8 covers slice 2, and sections 9 and 10 cover both.

# Slice 1: offer queued candidates for advance review

Candidate A holds the one publication slot: its open pull request is
reviewed and approved, and it is waiting on CI or merge. Before this
slice the Reviewer then sat idle even when candidate B was already
queued. INFRA-444 added a way to record advance source review for a
queued candidate (`advance-review`), but nothing ever told the Reviewer
to use it. This slice adds that offer. It adds no table, seat, broker,
scheduler, slot claim or second pull request.

## 1. Entry point

- **Production path.** The daemon tick (`cli._run_daemon`) runs
  `SeatReviewDriver`. The driver calls
  `MergerTurnService.release_next_candidate`
  (`src/hermes_orchestrator/merger_turns.py`).
- **When the hook fires.** The release walk used to end with
  `return head_outcome` when every candidate it tried answered
  `PUBLICATION_SLOT_OCCUPIED`. It now collects those candidates in order,
  and just before that return it calls `_offer_advance_review(project_key,
  waiting)` (merger_turns.py:2250).
- **Delivery.** `ClaudeMergerDelivery.offer_advance_review`
  (`claude_merger_delivery.py:900`) delivers the offer as a seat packet
  of type `advance_review` through the existing seat port, the same
  HARNESS_PACKET_READY then packet-fetch path. `RoutedDelivery`
  (`merge_flow.py:2397`) forwards it to the project's delivery.
- **Codex runtime.** A delivery without the method is skipped. The
  Codex (`ContractAwareDelivery`) route therefore does not offer
  anything (see caveats).

## 2. State change

- **What is written.**
  - One `seat_packets` row: type `advance_review`, subject
    `advance-review:<project>`, `dispatch_key` =
    `wake_dispatch_key(project, event_id, thread, generation,
    digest(rendered offer))`.
  - One `advance_review.offered` event.
- **What is not written.** No `wake_deliveries`, `reviews`,
  `publication_slot` or ci/merge ledger row is created or changed. The
  offered candidate stays `pending` in the queue. A's wake, review,
  verdict, settlement, CI ledger, repair wakes and open pull request are
  byte-for-byte what they were: test (a) snapshots all of them before and
  after.
- **What the Reviewer does.** It answers with
  `hermes-orchestrator advance-review ... --verdict <file>`. This is the
  INFRA-444 path, which records the `review.advance_evidence` event or a
  `corrections_required` review. It never uses `submit-review`.
- **Later.** When A's slot frees, B's recorded evidence is consumed as
  its exact-head approval, or B gets an ordinary review wake (slice 2,
  section 8).

## 3. Identity checks

- **At most one offer per exact candidate.** The `dispatch_key` binds
  project, event_id, thread and generation plus the digest of the offer
  text, which includes the exact candidate sha. `seat_packets.dispatch_key`
  is UNIQUE, and `offer_advance_review` returns early when a packet with
  that key already exists. A replayed tick is a no-op: test (b).
- **One offer at a time.** The walk offers only the first waiting
  candidate. A candidate that already has advance evidence is skipped:
  the `events` row `ReviewService.advance_evidence_event_id(project,
  event_id, sha)` exists. So the next candidate is offered only after
  the previous one's evidence is recorded.
- **Superseded candidates are not re-offered.** Two mechanisms cover
  this:
  - A candidate whose issue has a newer submission (a later
    `wake_deliveries` row for the same project and issue with a different
    event_id) is skipped (`_resubmitted_since`).
  - The seat port's scoped supersede retires an unfetched older offer
    packet with the same subject, so the stale offer ends `superseded`
    and the new event_id is offered: test (c).
- **Only for the pinned Reviewer thread.** The offer carries the ready
  channel's thread_id and generation. `advance-review` then checks those
  values against the live channel, as it already does.

## 4. Retry and recovery

- **No offer is made when:**
  - a system hold is set;
  - the project has an outstanding wake (claimed, delivered or admitted),
    meaning the Reviewer is mid-review: test (e);
  - the merger channel is not ready;
  - nothing holds the slot, because then the walk releases normally and
    never reaches the hook (tests (d) and the no-slot variant).
- **Retry.** The decision is recomputed from durable rows on every tick,
  so a daemon restart simply re-evaluates. An offer that was delivered
  but never answered is not re-sent for the same generation, because its
  dispatch key already exists. It stays visible as `pending_packet` in
  review-context. A seat rotation, which brings a new generation, offers
  it again.
- **Errors.** An exception from delivery propagates into the existing
  `_release_and_journal_candidate` error journal, like any other release
  failure. A's custody is not touched on that path either.

## 5. Refusal

- **When the seat refuses delivery.** `offer_advance_review` returns
  None and writes nothing. This uses the same `_seat_refusal` as wake
  delivery.
- **Refusals inside advance-review.** Anything wrong with the Reviewer's
  answer is refused by `advance-review` itself (INFRA-444): a stale
  candidate, a wrong thread or generation, or a slot-held candidate.
  This slice adds no new refusal surface.

## 6. Prompt and goal

`prompts/claude-merger.md` now says three things:

- a queued candidate offered for advance review is answered only with
  `advance-review`, never `submit-review`;
- the candidate stays queued and holds no slot;
- an unanswered offer is eligible intake, so the Reviewer must never
  report "Review queue empty" while one is outstanding.

`prompts/codex-merger.md` and `MERGER_GOAL` are unchanged. The Codex
route never receives an offer, so changing them would only change the
merger seat package digest.

## 7. Tests

Every test is in `tests/test_advance_review_offer.py` and goes through
`cli._run_daemon(once=True)`. Candidates are submitted through the real
`CandidateEmitter` intake gate, and A goes through a real
`PullRequestPublisher` whose merge is refused with "required status
checks have not completed".

| Case | Test |
| --- | --- |
| (a) A waits on CI, B pending: offer B, A's custody unchanged | `test_a_queued_candidate_is_offered_for_advance_review_while_the_slot_waits` |
| (b) replayed tick: no duplicate offer | `test_a_replayed_tick_makes_no_duplicate_offer` |
| one offer at a time, next after evidence | `test_one_offer_at_a_time_the_next_follows_recorded_evidence` |
| (c) B superseded by new event_id | `test_a_superseded_candidate_is_not_re_offered_and_its_successor_is` |
| (d) free slot: normal publication | `test_a_free_slot_publishes_and_dispatches_the_ordinary_way`, `test_no_offer_when_nothing_holds_the_slot` |
| (e) Reviewer mid-review: no offer | `test_no_offer_while_the_reviewer_is_mid_review` |

## 8. Slice 2: consume the evidence when the slot frees

When A merges and the slot frees for B, a clear finding B's Reviewer
recorded in advance is B's exact-head approval. It is not a second
review turn. It uses the INFRA-444 evidence row and the ordinary
`submit_review` approval, pull request discovery, CI and merge path.

### Entry point

- **Release.** The same daemon tick runs `release_next_candidate`, then
  `_release_one`. Before delivery, `_release_one`
  (merger_turns.py:2804) asks `_consumable_advance_evidence`
  (merger_turns.py:2399) whether B's release can consume evidence.
- **Consumable.** If it can, the delivery is called with
  `advance_offer_key`. `ClaudeMergerDelivery._dispatch_and_reconcile`
  (claude_merger_delivery.py:688, `_advance_offer_input` at :1065) then
  uses the received offer packet's own body and dispatch key as the
  wake's dispatched input. The seat's receipt of that packet is the
  `channel_receipt` admission proof, so no review packet is sent.
- **Submission.** `_release_one` then calls `_consume_advance_evidence`.
  It submits the recorded verdict (rebuilt with the reviewer's original
  label by `_original_label_verdict_json`, so an
  `ACCEPT_WITH_REVIEWER_FIX` label and its `reviewer_fix` marker survive
  into `submitted_verdicts`) under
  the evidence's own thread and generation through `submit_review`,
  which publishes, approves and merges B exactly as a seat submission
  would.
- **Codex route.** `RoutedDelivery.received_advance_offer`
  (merge_flow.py:2424) returns None when the project's delivery lacks
  the method, so Codex gets no offers and no consumption.

### State change

- **Consumed.** The `wake_deliveries` row is admitted with
  `dispatch_key` equal to the offer packet's key. Then the ordinary
  `submitted_verdicts`, `reviews`, publication and merge rows are
  written by `submit_review`, and one `advance_review.evidence_consumed`
  event records the outcome kind.
- **Not consumed.** Nothing new is written except one
  `advance_review.evidence_ignored` event with the reason (below), and
  the ordinary release follows.
- **Journal shape.** All three slice-2 events (`evidence_consumed`,
  `evidence_ignored`, `offer_skipped`) use the existing wake-delivery
  event shape: aggregate `wake:<project>:<event_id>`, correlation
  event_id, and payload `{project_key, issue_id, candidate_sha,
  reason}`. Each is written at most once per wake (`_ever_journaled`).

### Identity checks

Evidence is consumed only when every exact identity holds. Otherwise
the reason is journaled and B gets the ordinary review wake.

| Check | Reason on miss |
| --- | --- |
| an evidence row exists for this exact (project, event_id, candidate sha) | `candidate_moved: evidence names an earlier sha` when only an earlier sha of the issue has evidence; no event when there is none |
| the issue has no later submission | `superseded: the issue was resubmitted` |
| the evidence's thread and generation equal the ready channel's | `reviewer_binding_moved` |
| the seat durably received this candidate's offer under that binding | `offer_not_received` |
| `origin/main` has not moved under the candidate's files since the evidence's base | `stale: <detail>` |
| `submit_review` accepts it (its own head, binding and gate checks) | `submission_refused: <error>`, then the ordinary review is redispatched with `ADVANCE_FALLBACK_NOTICE` |

The offer input is re-derived as well. `_advance_offer_input` requires
the packet to be `advance_review` in state `received`, and its
recomputed `wake_dispatch_key` (project, event, thread, generation,
body digest) must equal the stored key.

### Retry and recovery

- **Replay.** A replayed tick after consumption is a no-op: the wake is
  completed, so it is never released again. Test (g) snapshots every
  table and GitHub call across two more ticks.
- **Crash between admission and submission.** The wake stays
  outstanding with no submission. The seat already answered, so it will
  never submit. `SeatReviewDriver._review_step`
  (merger_session.py:2646) calls
  `MergerTurnService.resume_advance_consumption` for an outstanding
  wake with no pending submission. That re-drives any wake admitted on
  an `advance_review` key that has no consumed event and no fallback
  review packet. It first re-runs `_consumable_advance_evidence`, the
  same predicate the release used, so a resubmission, a rotated binding
  or `origin/main` moving under the candidate's files while the daemon
  was down is journaled with its reason and takes the fallback review
  wake instead of a submission. It waits, writing nothing, while the
  channel is not ready. `submit_review` owns the replay of an
  already-written submission. Tests (h) and (h2).
- **Fallback.** `_advance_fallback_review` redispatches the ordinary
  review wake with `ADVANCE_FALLBACK_NOTICE` under the channel's
  current ready binding, the one `submit-review` requires. Once that
  packet exists the resume query no longer selects the wake, so a
  refused submission is never retried. If the redispatch never landed,
  the next resume re-decides and retries it; the redispatch is
  idempotent on its dispatch key.

### Refusal

- A consumption refusal never leaves B stuck. The fallback review
  packet goes to the seat under the same wake, and `submit_review`'s
  own refusal writes nothing.

### (a) A stale-on-arrival refusal no longer blocks the queue

`_offer_advance_review` now checks each candidate before offering it,
with the two checks `advance-review` itself refuses on: the read-only
`check_submission_gates` (`_advance_gate_refusal`: self-review,
incomplete provenance, a held review) and then staleness
(`_advance_staleness`, the same
`ReviewService.advance_evidence_staleness_reason`). A refused candidate
is journaled once as `advance_review.offer_skipped` and the walk moves
on to the next one, so a permanently refused candidate never blocks the
queue. It reuses the existing rules rather than adding a marker. The
skipped candidate keeps its queue place and gets its ordinary review
when the slot frees. Tests (j) and (k).

### (b) An unanswered offer does not make the Reviewer busy

This is the simpler correct rule. The offer is advisory and claims
nothing. When the slot frees and the offer is still unanswered, there
is no evidence, so B gets the ordinary review wake at once. A late
`advance-review` answer is then refused by INFRA-444's own pending-wake
check, with zero writes.

### (c) Seat rotation and idempotency

A rotation re-offers the same candidate under the new generation, and
the Reviewer's answer is idempotent:
- `record_advance_clear_evidence_in` replays an identical payload with
  zero writes and refuses a different one (`AdvanceEvidenceConflict`);
- a candidate with evidence is never offered again;
- an old-generation answer is refused by the binding gate.

Evidence recorded before a rotation is not consumed after it
(`reviewer_binding_moved`), because `submit_review` requires the
current generation. That candidate gets an ordinary review.

### Tests (slice 2)

All tests are in `tests/test_advance_review_offer.py` and go through
`cli._run_daemon(once=True)`.

| Case | Test |
| --- | --- |
| (f) A merges, B publishes and merges on its evidence with no second review wake | `test_a_freed_slot_consumes_b_evidence_with_no_second_review_wake` |
| (g) replay: no duplicate publication or merge | `test_a_replayed_tick_after_consumption_merges_and_publishes_nothing_more` |
| (h) interrupted consumption resumes once | `test_an_interrupted_consumption_resumes_on_the_next_tick` |
| (i) B's sha moved: ordinary review, `candidate_moved` | `test_a_moved_candidate_sha_gets_the_ordinary_review` |
| stale base: ordinary review, `stale:` | `test_a_stale_base_falls_back_to_the_ordinary_review` |
| (h2) main moves under B while the daemon is down: resume journals `stale:` and falls back, no merge | `test_a_resumed_consumption_refuses_evidence_main_moved_under` |
| `submission_refused`: one fallback review, no resubmission, the Reviewer's submit-review merges once | `test_a_refused_consumption_falls_back_to_one_ordinary_review` |
| consumption keeps `ACCEPT_WITH_REVIEWER_FIX` in `submitted_verdicts` | `test_consumed_evidence_keeps_the_reviewer_fix_label` |
| (j) stale refusal, then the next candidate is offered | `test_a_stale_refusal_lets_the_next_candidate_be_offered` |
| (k) a self-review candidate is skipped, the next is offered | `test_a_refused_candidate_is_skipped_and_the_next_is_offered` |
| (l) A's check fails and its repaired head is reviewed and lands while B waits: B's evidence, wake and admission rows do not change, and B is not offered again or reviewed. Afterwards B is consumed once, or gets one ordinary review if the repair touched B's file | `test_a_failing_ci_is_repaired_while_b_evidence_waits` (two parameters) |
| (m) A's completion is observed twice, once again after a daemon restart: B is published, consumed and merged once, with one `submitted_verdicts` row and no review wake | `test_a_completion_observed_twice_consumes_b_exactly_once` |

`prompts/claude-merger.md` now says that a clear finding recorded for
the exact sha under the current binding, and still fresh, is consumed
as the exact-head approval. It also lists when the candidate gets an
ordinary review wake instead. `prompts/codex-merger.md` and
`MERGER_GOAL` are unchanged: the Codex route has no consumption, so
"a clear finding never approves a merge" is still true there. The
`advance_review` docstring and inline comment, the `advance-review` CLI
help and the `ReviewService.advance_evidence_staleness_reason`
docstring now say that still-consumable clear evidence is submitted
through `submit_review` when the slot frees.

## 9. Caveats

- **"Waiting on CI" is modeled as a merge refusal.** It is the
  approved-but-merge-refused (blocked) lane, which is the lane in which
  the Reviewer is free while A holds the slot.
- **Staleness costs a fetch.** Each tick while the slot waits runs one
  `git fetch origin main` per candidate the walk considers for an offer,
  and one more per consumption decision.
- **The fallback notice is a new packet body.** The fallback after a
  consumption refusal is a `review_wake` packet under the same wake.
  Its body starts with `ADVANCE_FALLBACK_NOTICE` rather than an ordinary
  dispatch body. The wake's `dispatch_key` keeps naming the offer
  packet, as the INFRA-397 re-review redispatch already does.
- **Codex runtime.** The Codex route has no offer delivery and no
  consumption, so both slices are no-ops there.
- **Pre-existing failures.** These fail identically on base e5e763cf:
  - `test_codex_merger::test_ponytail_guard_binds_nowhere_but_the_managed_sol_boundary`
  - `test_merge_flow_routing::test_corrections_required_settles_on_the_codex_project_with_both_stacks`
  - `test_merger_prompt::test_prompt_is_one_operational_paragraph`
  - `test_reviewer_seat_flip::test_candidate_ready_exits_one_for_a_real_seat_handoff_failure`
  - `test_merger_turns::test_issue_scoped_retry_loads_a_not_loaded_thread_before_proving_idle`
  - `integration/test_fable_ready_acceptance::test_next_wake_reconciles_prior_ci_once_and_failure_blocks_intake`
  - four in `test_cli.py` (workspace title suffix, render svg, the inline
    submit-review admission, and the partial-settlement mismatch).

## 10. Later slices

The fault matrix is covered in this slice:

- A failing CI is test (l). "A's CI fails" is modeled as a required check
  failing on A's open pull request #501. The Builder pushes a fix to A's
  branch and resubmits, and the fix gets an ordinary review and lands.
  After that, the slot frees. Post-merge CI repair (`CiSettlementTick`,
  `ci_repair_wakes`) is not modeled. `SeatShapedFlow.flow()` does not
  wire `ci_settlement`. Also, that path starts only after A has merged,
  and A's merge is the moment that frees the slot for B.
- A duplicate completion or CI notification is test (m).
- A daemon restart during an offer or consumption is already covered by
  (h) and (h2).

Still to do:

- Show advance evidence in review-context.
- Measure live PR2 time-to-review with the offer enabled.
