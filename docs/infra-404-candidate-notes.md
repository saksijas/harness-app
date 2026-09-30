# INFRA-404 notes: what each operation now contracts, and what clears every wait

Companion to `docs/operations/candidate-queue.md` (the operating model) and
`prompts/codex-merger.md` / `prompts/claude-merger.md` (the Reviewer's stated
behavior). This page is the per-operation contract, the cases deliberately
left alone, and the two open interactions.

Every state below is cleared by a supported command. None needs raw SQL, and
no clearing step asks a Builder to touch a pull request.

## Per-operation contracts

### 1. Registration while the pull-request slot is occupied

`merge.GitHubIntakeGate.validate_enqueue` (`src/hermes_orchestrator/merge.py:1692`)
RETURNS an `EnqueueWait(open_pull_request)` instead of raising, whenever the
one open pull request is not this candidate's own and no live aggregate or
CI-repair custody names it. The candidate is registered exactly as it is
without an open pull request: manifest, correction reservation, provenance,
writer-lease hand-over, and one `pending` `wake_deliveries` row -- that row is
the queue entry. Intake reports `queued_open_pull_request`, never
`blocked_open_pull_request`, and files no coordinator action.

Every other composed gate still runs after the wait is observed, and
INTEGRATION (`validate`, `merge.py:1448`) is unweakened.

**Clears by itself.** The Reviewer merges or closes the occupying pull
request; the next release pass publishes the waiting head. The Builder does
nothing. If the occupant needs corrections, the corrected resubmission of
*its own branch* frees the slot (see the walk, below).

### 2. Resubmit of a candidate that is already queued

`CandidateEmitter.emit` (`emission.py:725`) asks the durable wake port for the
event id of a wake that is still waiting -- `DatabaseDurableWakeReader.
waiting_event_id` (`merge_flow.py:361`), keyed by (project, issue, status,
candidate sha, base sha, branch), state in (`pending`, `claimed`) -- and
replays THAT event id instead of minting a new one from the wall clock. So a
real resubmit a minute later reuses the same manifest file (`reused_manifest`)
and the same wake row, keeps its place in the queue (`created_at` is never
rewritten), and is a queued success.

The exit code is ONE rule for `candidate submit` and `candidate-ready` alike,
Codex- and seat-routed alike (`cli.py:8013`): exit 0 when the handoff is
verified, or when the candidate's own wake row durably exists in a
non-terminal state. Terminal is exactly `rejected`, `deferred`,
`publication_refused`, `completed` (`cli.py:7927`). The read is keyed by
(project, issue, candidate sha) -- never by this submit's freshly minted event
id (`cli.py:7932`) -- so it finds the EXISTING wake. `reason` only describes
the wait; nothing is decided from it. The seat-routed `handoff_outcome`
(INFRA-393) stays in the payload as the description of the wait and is
consumed by the same rule via `_candidate_handoff_succeeded` (`cli.py:7905`).

**Clears by itself.** Nothing to clear: a resubmit is success. `channel_
unavailable`, `system_held`, `project_paused`, `graph_blocked`,
`duplicate_pending` and every transient `publication_pending:*` are exit 0 as
long as the row is there. To take a queued candidate back:
`candidate-withdraw` for the exact wake.

### 3. The bounded release walk

`MergerTurnService.release_next_candidate` (`merger_turns.py:1898`) tries the
head first, exactly as before. Only when the head's publication answers
`open_pull_request_occupied` does the pass go on to the next pending wake, at
most `RELEASE_WALK_LIMIT` = 10 (`merger_turns.py:524`) per pass, via
`CodexMerger.next_releasable_candidate(skip_event_ids=...)`
(`codex_merger.py:5983`). The skip list is per-pass and durable-free: a
skipped wake keeps its row, its state and its place.

Who owns the open pull request is decided by publication's own GitHub
discovery -- the owning branch adopts the pull request (`reused`) and is
delivered; everyone else gets the same "occupied" answer. **Nothing is
inferred from journal history.** Both journal-inferred ordering rules from the
first draft (the `_slot_waiting_predecessor` fence and the `_SLOT_OWNER_SQL`
owner override) are deleted, which removes the C1 deadlock (an open pull
request with no `published` row, including a `publication_refused` owner) and
the I1 wrong-owner deadlock (a stale `published` row from a closed pull
request). FIFO is preserved: the head is always tried first, the walk only
adds candidates it could not deliver, and a delivered non-head is exactly the
one whose review frees the slot.

A seat holder (INFRA-393 `_seat_dispatch_holder`) ENDS the walk: it is
returned itself, and once skipped the pass returns nothing -- nothing is ever
offered around a dispatched seat wake.

**Clears by itself**, except one bounded case: a slot owner queued more than
10 deep is never reached, and a resubmit does not move it. The clearing
command is `candidate-withdraw` on a waiter ahead of it (that Builder
resubmits once the slot frees). Recorded in candidate-queue.md's clearing
table.

### 4. Publication retry without a reviewer runtime

Publication is GitHub + SQLite only, so it no longer sits behind the Codex App
Server. `MergerTurnService.publication_still_waits` (`merger_turns.py:1941`)
walks the same bounded queue calling the delivery adapter's publication-only
step: `reviewer_delivery_preflight.publish_pending`
(`reviewer_delivery_preflight.py:463`) is `claim_for_delivery` followed by
handing the claim straight back, so publication stays serialized by the very
same reviewer claim every delivery holds. It is wired through
`CodexQueueDelivery.publish_pending` (`codex_queue.py:926`) and
`RoutedDelivery.publish_pending` (`merge_flow.py:2287`).

The Merger session's admission catch-up runs it BEFORE `MergerSession.open()`
(`merger_session.py:1130`). A project whose candidates ALL still wait for the
slot is dropped from the pass, so an open pull request no longer costs a
session open/release pair (and its three journal events) every interval; once
the slot frees, the waiting candidate's pull request is published even when
`rpc.start()` raises, and delivery follows when the App Server is back.
Seat-routed projects already retried publication on every `SeatReviewDriver`
tick; `tests/integration/test_reviewer_flow_runtime_parity.py::test_the_seat_
tick_retries_a_publication_waiting_for_the_pull_request_slot` pins it with no
Codex rpc at all.

**Clears by itself.** No command, no Builder action, no operator action while
Codex is down.

### 5. More than one open pull request ("found 2")

At ENQUEUE this is a fact about the slot, never about the submitter
(`merge.py:1692`): the submitter is queued with the same
`EnqueueWait(open_pull_request)`, because publication already waits on the
identical fact -- it never creates a pull request while another is open, so
the refusal protected nothing. `UnregisteredPullRequestOpen`, `_unregistered_
pulls` and its three-table "registered" branch-name heuristic are deleted.

The stray numbers ride the wait to the CLI, which files ONE coordinator action
per pull request NUMBER (`cli.py:7658`), under the pull request's own identity
`pull-request-<n>` with blocker code `stray_pull_request_open`, so no Builder
issue is ever held by it and every later submitter converges on the same
decision. `_stray_pull_numbers` (`merge.py:1471`) uses exact identity only: a
number with no `candidate_pull_requests` row AND no live aggregate or
CI-repair custody (`custody_target_for_pull`) -- so the aggregate the Reviewer
is stacking into is never offered up to be closed.

INTEGRATION still refuses every approval while two are open
(`merge.py:1448`), now naming who clears it.

**Clears with `gh pr close <n>`** by the Coordinator (the Reviewer never
edits, adopts or closes a pull request by hand; the Builder never touches
one), then resolving the coordinator decision. Queued candidates publish on
the next Reviewer tick.

A Builder-opened pull request on the submitter's OWN branch at the exact head
stays adopted (`reused`) and is recorded `adopted: true` on the
`candidate.pull_request_published` event and the journal row -- proof that the
publication owner did not open it.

## Cases deliberately not changed, and why

- **Structural refusals stay refusals**: draft/closed/foreign-repository/
  wrong-base/wrong-head pull requests, a COMPUTED merge conflict, terminal
  parent, `blocked_prior_failure`, `deferred` (full CI window),
  `blocked_provenance`, `blocked_aggregate_authority`. None of them is "a pull
  request is open", so none is in this issue's boundary.
- **Integration `validate` is untouched.** `OpenPullRequestOccupied` and
  `PullRequestMergeabilityUnknown` remain typed retryable waits there, and
  found-2 remains a raise. Weakening integration would let an approval merge
  into an ambiguous slot.
- **A mergeability that was unknown at submit and computes to CONFLICTING** is
  a `CandidateRejected` at integration that reaches the Reviewer as
  `SubmissionRejected`; the Reviewer sends corrections. Never a silent
  pending, never a merge. Pinned by
  `test_unknown_mergeability_that_becomes_a_conflict_routes_corrections`.
- **No `candidate-queue release` CLI.** With publication now retried on every
  maintenance tick without the App Server (contract 4), the only motivation
  for a manual driver was the frozen-queue-while-Codex-is-down state, which no
  longer exists. Fewer commands, one owner.
- **Two projects sharing one repository and base are still not serialized**
  (publication is serialized by the per-project reviewer claim). GitHub offers
  no atomic "create only if none is open", so the list->create race stays; its
  outcome is exactly the found-2 state above, which is now a wait plus one
  coordinator action rather than a refusal storm.
- **The walk limit is 10 and not unbounded**: an unbounded walk would ask
  GitHub once per waiting candidate per tick. The bounded case has a clearing
  command (contract 3).

## Interactions

### INFRA-401 (administrative wake delivery)

After 404, a wake that is `pending` with a publication journal row
`pending`/`open_pull_request_occupied` -- and therefore NO pull request -- is
a common, healthy state. INFRA-401's administrative delivery currently refuses
only a journal row in state `refused`, so it would deliver such a wake to the
Reviewer: a review with no pull request, whose `approved` verdict cannot merge
(`SubmissionRejected`), and which jumps the slot order.

The predicate INFRA-401 must gate on, stated exactly:

> Administratively deliver only when the publication row for the wake's EXACT
> identity -- `candidate_pull_requests` by (`project_key`, `repository`,
> `head_ref`, `head_sha`, `base_ref`); see
> `PullPublicationJournal._get_by_identity`, `github.py:1804` -- exists, is in
> state `published` or `awaiting_integration_binding`, and carries a non-null
> `pr_number`.

Any other shape (state `pending` for any reason, state `refused`, or no row at
all) must WAIT, typed `PUBLICATION_PENDING`, not refuse and not deliver: it
resolves on its own on the next tick (contract 4). The same predicate is
already computed read-only for the Builder-facing payload as
`payload["publication"]["state"]` (`cli.py:8043`).

### INFRA-393 (seat-routed review)

Both lanes touch `release_or_queue` and `next_releasable_candidate`. The rule
is **the seat holder wins first**: `_seat_dispatch_holder` is evaluated before
any 404 logic, in both places, and 404's walk only ever applies to the
non-seat-holder branch.

- `codex_merger.py:5983` (`next_releasable_candidate`): the seat holder is
  returned ITSELF; when this pass already skipped it, the pass returns
  `None` -- the walk never offers anything around a dispatched seat wake.
  Only the else branch applies `skip_event_ids`.
- `codex_merger.py:4468` (`release_or_queue`): unchanged 393 behavior -- a
  different seat holder means `queued`. 404 adds no fence here at all (the two
  journal-inferred rules that would have collided are deleted).
- The exit-code rule reconciles with 393's `seat_handoff_outcome` in one
  place, `_candidate_handoff_succeeded` (`cli.py:7905`): a seat-routed payload
  succeeds on `handoff_verified` alone (a seat delivery is never `delivered`
  at emit time), and the durable-queue rule is evaluated only when that is
  false.
