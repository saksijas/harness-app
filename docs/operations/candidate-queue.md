# The candidate queue: Builders submit, the Reviewer owns the pull request

Operating model (operator, 2026-09-20, INFRA-404). This page is the stated
behavior; `prompts/codex-merger.md` and `prompts/claude-merger.md` carry
the matching paragraph for the Reviewer/Merger.

## The model

**A Builder never handles a pull request and never waits on one.** A
Builder finishes work and runs `candidate submit` (or `candidate-ready`).
That always puts a structurally valid candidate into the Reviewer's queue.
A Builder is never refused, delayed, or asked to resubmit because a pull
request is open.

**The Reviewer (the Merger role) owns the queue.** Ordering, the one open
pull request, stacking (INFRA-288), merge and CI repair are the
Reviewer's. Exactly one pull request toward the integration branch is open
at a time. That rule is enforced where the pull request is created --
publication -- not at intake.

## What happens to a submitted candidate

| Situation at submit | Intake outcome | What the Builder sees | Exit |
| --- | --- | --- | --- |
| No pull request open, Reviewer free | `clear` | delivered, `Pull request #N published` | 0 |
| Reviewer busy with another candidate | `clear` | `candidate_queued` -- `queued: the Reviewer is busy ...` | 0 |
| Another candidate's pull request is open | `queued_open_pull_request` | `queued: pull request slot occupied by #N ... do not resubmit` | 0 |
| Own pull request open, GitHub has not computed mergeability yet | `queued_mergeability_unknown` | delivered once the own pull request is reused | 0 |
| Open pull request is a live aggregate / CI-repair custody on another branch | `clear` | stack candidate awaiting the aggregate | 0 |
| More than one pull request is open (a stray) | `queued_open_pull_request` | `queued: ... the Coordinator closes the stray one (gh pr close N)` | 0 |
| The same candidate is submitted again while it waits | unchanged | the existing wake is replayed: same event id, same result | 0 |
| Registered, but delivery could not complete now (`channel_unavailable`, `system_held`, `project_paused`, a transient `publication_pending:*`) | unchanged | `already queued (<reason>) as <event id> ... do not resubmit` | 0 |

In every row the candidate gets the same durable rows: the immutable
manifest, the correction reservation (when `--correction` is given --
reserved at registration, never at publication, so
`correction_binding_competing` keeps protecting the reserved sha while it
waits), implementer provenance, the writer-lease hand-over, and one
`wake_deliveries` row. A waiting candidate's row is `pending`; that row
*is* the queue entry.

Submitting the same candidate again while it waits replays the EXISTING
wake: emission looks the waiting wake up by (project, issue, status,
candidate sha, base sha, branch) and reuses its event id, so there is no
second wake row and no second manifest file. If the merge base moved
between the two submits a second manifest file is written and delivery
answers `duplicate_pending`; the result is still the queued success
below, naming the existing wake.

The JSON payload carries the typed result:
`"queued": {"reason": ..., "pr_number": N | null, "durable": true | false
| null, "event_id": "<the queued wake>"}`. ONE rule decides the exit code
for both `candidate submit` and `candidate-ready`, Codex- and seat-routed
alike: **exit 0 when the handoff is verified, or when the candidate's own
`wake_deliveries` row (keyed by project, issue and candidate sha) durably
exists in a non-terminal state** -- anything except `rejected`,
`deferred`, `publication_refused` and `completed`. `reason` only names
why delivery did not complete now (`reviewer_busy`,
`open_pull_request_occupied`, `already_queued`, or the delivery reason);
nothing is decided from it. For a seat-routed project `handoff_outcome`
(`dispatched`, `queued behind <event>`, `waiting_for_seat`) stays in the
payload as the description of the wait.

## Release and publication

1. `CodexMerger.next_releasable_candidate` returns the **most urgent**
   `pending` wake -- INFRA-442: `admitted_issues.priority` first (`1` most
   urgent, a wake with no admitted row last), then `created_at`, then
   registration order -- and only while no candidate holds the Reviewer. One
   wake sorts ahead of all of that: a pending wake whose admission is durably
   identity-ambiguous, because nothing may be claimed past it and only its own
   retry clears it. For a seat-routed
   project a dispatched, not-yet-admitted seat wake holds the Reviewer and
   is returned first (INFRA-393).
2. `MergerTurnService.release_next_candidate` delivers it. It runs after
   every settlement and on the maintenance tick (the Merger session's
   admission catch-up for a Codex-routed project, `SeatReviewDriver.tick`
   for a seat-routed one), so a waiting candidate needs no new submission.
3. Delivery claims the wake and asks `PullRequestPublisher.ensure` for the
   pull request. While another pull request is open the journal row is
   released `pending`/`open_pull_request_occupied`, the wake returns to
   `pending`, nothing is created on GitHub and nothing is rendered to the
   Reviewer. When the slot is free exactly one pull request is created and
   the wake is delivered.
4. **The bounded walk.** When the head's publication answers
   `open_pull_request_occupied`, the same pass tries the next pending
   wake, at most `RELEASE_WALK_LIMIT` (10) per pass. The candidate whose
   branch OWNS the open pull request -- a corrected resubmission, or the
   branch of a pull request somebody opened by hand -- is recognised by
   publication's own GitHub discovery (it adopts the pull request:
   `reused`) and is delivered; every other candidate gets the same
   "occupied" answer and keeps its row and its place. Nothing is inferred
   from journal history. A seat holder ends the walk.
5. **Publication needs no reviewer runtime.** Before the Merger session
   opens the Codex App Server, the catch-up runs the publication-only step
   (GitHub + SQLite, under the ordinary reviewer claim, handed straight
   back). While every candidate still waits for the slot the pass opens
   nothing and journals nothing; once the slot frees the waiting
   candidate's pull request is published even when Codex is unreachable,
   and the wake is delivered when it is back.

Order is first in first out with two stated exceptions: the slot owner
(step 4), and a new submission that arrives in the gap between "slot
freed" and the next tick -- it finds the Reviewer and the slot free and
publishes at once; the waiting head keeps its row and publishes next.

## What is still refused

Refusals are typed, write no wake row and no event, and -- for `candidate
submit` -- file a coordinator action:

- a structurally invalid candidate: the open pull request is a draft, is
  closed, targets another base, belongs to another repository, carries a
  different head than the candidate, or has a **computed** merge conflict;
- a terminal parent (`TerminalParentGate`), a prior merge's failed CI
  (`blocked_prior_failure`), a full CI window (`deferred`), incomplete
  provenance (`blocked_provenance`), aggregate authority
  (`blocked_aggregate_authority`). An occupied slot never skips these:
  every composed gate still runs after the wait is observed.

More than one open pull request is NOT a submit refusal: the submitter is
queued (table above). A Builder-opened pull request on the submitter's OWN
branch at the exact head is adopted (`reused`), and the
`candidate.pull_request_published` event and the journal row's
`response_json` record `adopted: true` -- the publication owner did not
open it.

Integration is unchanged. Turn-time admission and settlement still run the
unweakened `GitHubIntakeGate.validate`, where an occupied slot
(`OpenPullRequestOccupied`) and an uncomputed mergeability
(`PullRequestMergeabilityUnknown`) stay typed, retryable waits, a
mergeability that was unknown at submit and computes to a conflict is a
`CandidateRejected` the Reviewer turns into corrections, and more than one
open pull request refuses every approval (`... found 2 (#501, #900); the
Coordinator closes the stray one (gh pr close <n>)`).

## How to clear a stuck state

Nothing here needs raw SQL, and the Builder never touches a pull request.

| State | Who | What clears it |
| --- | --- | --- |
| Candidates wait, the open pull request's owner was sent corrections | Builder of that issue | its ordinary corrected `candidate submit`; publication adopts the open pull request and the walk delivers it ahead of the waiters |
| Candidates wait, the open pull request was opened by hand / has no journal row | Builder of that branch | its ordinary `candidate submit` at the pull request's head: adopted (`reused`), reviewed, merged |
| The open pull request was closed unmerged, or its candidate is `publication_refused` | Builder of that issue | a descendant submission (INFRA-389 `recover_descendant`) or its ordinary resubmit; the slot itself is already free, so the waiting head publishes on the next tick |
| A stray second pull request (`stray_pull_request_open` coordinator action, ONE per pull request number, filed under `pull-request-<n>` so no Builder issue is held) | Coordinator (or the Reviewer's operator) | `gh pr close <n>`, then resolve the decision; queued candidates publish on the next tick |
| Codex App Server unreachable | nobody | publication still runs each catch-up interval; delivery resumes when the App Server is back |
| Seat-routed project with no bound reviewer seat | Coordinator | `reviewer-seat bind` when the project has no reviewer channel at all, otherwise `reviewer-seat rotate` -- a `ready` channel that is not already on the named seat refuses `bind` as `stale_channel`; the next tick publishes and dispatches |
| A waiting candidate should not be reviewed after all | Builder | `candidate-withdraw` for the exact wake |
| The slot owner is queued more than 10 deep, so the release walk never reaches it | Coordinator | `candidate-withdraw` a waiter ahead of it (the withdrawn Builder resubmits once the slot frees); nothing else is needed |
| An aggregate PR is designated and an approved member sits at `stack_state='pending'` (INFRA-445) | Reviewer | `aggregate-pr integrate --project P --pr N --candidate SHA --expected-revision REV` -- it reconciles any interrupted publication, builds the combined head by merging that exact reviewed SHA onto the tracked head in its own scratch worktree, pushes it under a lease, and records the membership. Building and pushing that head used to be prose in the Reviewer's prompt, with no command at all |
| An `aggregate-pr integrate` was interrupted and a combined-head publication intent is pending | Reviewer | re-run the identical `aggregate-pr integrate` (it reconciles first and converges), or `aggregate-pr reconcile --project P` on its own; both are safe to repeat |
| A member does not compose with the aggregate's tracked head, or the remote no longer carries its reviewed commit | Builder of that member | `integrate` refuses it with zero writes and every other member still integrates; that member is returned as an ordinary correction, rebuilt on top of the tracked head, and resubmitted. On an integration-authority aggregate (`aggregate-pr open`) the Reviewer clears it with `aggregate-pr exclude` (next row); on a founder-shape aggregate the member cannot be dropped, because the head branch is a Builder's |
| A member must leave an integration-authority aggregate: it conflicts, it turned the combined CI run red, or a leftover `stack_state='pending'` mirror of a superseded/reworked approval remains (INFRA-445 slice D) | Reviewer | `aggregate-pr exclude --project P --pr N --candidate SHA --expected-revision REV [--reason TEXT]` -- in one transaction the member row goes `'excluded'`, `reviews.stack_state` is cleared, and an approved review goes back to its Builder as an ordinary correction (the INFRA-249 approved-unmerged rework); a `'stacked'` member's removal also rebuilds the combined head from the seed plus the remaining members and force-pushes the Reviewer-owned branch under a lease. Every other member keeps its place. On a `'finalizing'` integration designation (a red run or `merge_blocked` after `finalize`) it first returns it to `'accepting'` in the same transaction when the member is `'stacked'` (a pending member is not in the finalized head, so the finalization stays), unless a land is in flight (a `'merging'` gate intent, or a land effect that is `'attempted'`, `'completed'` or claimed -- rerun `aggregate-pr land` first); a released `'pending'` land effect left by a GitHub 405/409 is provably unsent and is deleted by the reopen; `finalize` again afterwards. A founder designation refuses by name |
| A finalized integration designation must go back to accepting without excluding anything | Reviewer | `aggregate-pr redesignate --project P --pr N --candidate <tracked head> --expected-revision REV` -- the existing `'finalizing' -> 'accepting'` recovery; the ledger and head are kept |
| An `aggregate-pr exclude` was interrupted, or `aggregate-pr reconcile` reports `exclusion_unpushed`, or `head_drift` for a pending exclusion (a foreign push to the Reviewer-owned branch) | Reviewer | re-run the identical `aggregate-pr exclude`: it reconciles first, rebuilds from the ledger and publishes the journalled head (over a foreign live head, under a lease on exactly that head), and is a no-op once done. Until then the pending rebuild deliberately blocks `prepare`, `integrate` and `finalize` |
| An integration designation (`aggregate-pr open`) has its members stacked and is ready to land (INFRA-445 slice C) | Reviewer | `aggregate-pr finalize --project P --pr N --expected-revision REV`, then `aggregate-pr land --project P --pr N --expected-revision REV` with the revision finalize returned. `finalize` refuses (`AggregatePrNotFinalized`, zero writes) with no stacked member -- run `integrate` first or `release` the empty designation -- or with a stacked member whose review is no longer approved and unmerged -- `aggregate-pr exclude` it |
| `aggregate-pr land` refused `gate_pending` / `gate_failing` / `gate_unavailable` | Reviewer | the exact-head CI (or preview) evidence for the finalized head is not green: rerun `land` once it is; if a member turned it red, `aggregate-pr exclude` that member. Nothing merged, no journal row |
| `aggregate-pr land` refused `merge_blocked` (GitHub: not mergeable, head moved, required check red, a 405/409 at the merge) | Reviewer | nothing merged. `land` retired its gate intent; a refusal after the claim leaves a released `'pending'` land effect, which the reopen deletes. `aggregate-pr exclude` the failing member (or `aggregate-pr redesignate`), or fix it and `aggregate-pr integrate` again, then `finalize` and `land` |
| `aggregate-pr land` refused `member_unapproved` | Reviewer | a stacked member's review stopped being approved after `finalize`: `aggregate-pr exclude` it |
| `aggregate-pr land` refused `AggregatePrNotFinalized` / `AggregatePrRevisionStale` / `AggregatePrHeadDrift` | Reviewer | run `aggregate-pr finalize` first; re-read the revision `finalize` returned; `aggregate-pr reconcile` for a moved head. All zero-write |
| `aggregate-pr land` refused `founder_authority` | Reviewer | a founder designation lands through its founding review's merge (`merge-settle`), never `land` |
| `aggregate-pr land` refused `pull_not_open` | Reviewer | the integration pull request was closed unmerged and can never land: `aggregate-pr exclude` every member (a closed pull request is neither rebuilt nor pushed; a finalized designation is reopened), then `aggregate-pr release`, then `aggregate-pr open` a new one |
| `aggregate-pr land` refused `merge_outcome_unknown` or `merge_commit_pending`; `exclude` / `redesignate` refused "land in flight" | Reviewer | the GitHub merge may have crossed the boundary and the effect journal fences a second send: rerun `aggregate-pr land`. It completes the effect from GitHub's merged pull request (INFRA-403 `complete_observed_in`) and settles, or, once the attempt's lease has expired and the pull request is still open and unmerged at the finalized head, re-sends the same exact-head merge |
| `aggregate-pr land` refused `reconciliation_required` | Operator | a merge made outside `land` at the finalized head could not be proven against `main`; `hermes reconcile` reports why, then rerun `land` |
| `aggregate-pr release` of an integration designation retired it but reported "could not be closed" | Reviewer | the retirement commits before the close, so nothing can bind to the designation any more; rerun `aggregate-pr release` -- it closes the pull request of a retired, unlanded integration designation, and is a no-op once it is closed |
| `aggregate-pr land` was interrupted (crash after the GitHub merge, or during member settlement) | Reviewer | rerun the identical `aggregate-pr land`: a completed merge effect is adopted with no second GitHub call and settlement resumes. A row left `settling` also converges on the `merge-settle` / CI-settlement cadence with no command. A replay after it closed is a no-op (`already_landed`) |

## Advance review (INFRA-444)

The Reviewer is not idle while a candidate waits: `advance-review` lets
the currently-queued (`pending`) candidate BEHIND the current slot owner
be looked at now, without ever claiming the slot. It is a second, narrower
entry point beside `submit-review` -- the current slot owner still
submits its verdict through `submit-review`, unchanged.

* A submitted `verdict: "approved"` document records `'clear'` advance
  evidence: nothing found against this exact SHA so far. It is NEVER an
  approval -- `advance-review` opens no pull request, discovers no pull
  request, reads no CI, and writes no settlement. Only `submit-review`,
  once the candidate reaches the slot, can approve. `'clear'` evidence is
  a plain event on the EXISTING `events` table (`review.advance_
  evidence`) -- never a second review store; it has no `reviews` row and
  never will.
* A submitted `verdict: "corrections_required"` document returns its
  packets to the lead immediately, and the queued wake is rejected --
  straight from `pending`, never through `admitted` -- so the candidate
  never held the slot at all. This is the SAME durable correction
  delivery `submit-review` uses (`ReviewService.record_verdict_in`),
  landing in the ORDINARY `reviews` row and nowhere else.
* Identity is the wake's own `event_id` plus the candidate sha, which
  together already embed the exact (candidate sha, base sha) pair through
  the immutable manifest digest -- a corrected resubmission is a fresh
  `event_id`, never a mutation of an existing evidence event. A
  resubmission that changes the evidence content under the SAME identity
  is refused, not silently overwritten.
* `'clear'` and `corrections_required` share NO identity: they live in
  two different stores (`events` and `reviews`), so a `'clear'` finding
  recorded first is never in the way of a LATER `corrections_required`
  finding for the exact same still-pending wake -- the Reviewer looking
  again and finding something is an ordinary supersession, not a
  conflict.
* Staleness -- "did the integration branch move under a file this
  evidence names, since its recorded base" -- is enforced, not just
  advisory: a FRESH `'clear'` finding that would already be stale on
  arrival is refused outright, zero writes
  (`ReviewService.advance_evidence_staleness_reason`, a read-only probe
  that fetches `origin` and compares against `origin/<integration_
  branch>` -- never the bare local branch ref, which can lag the real
  remote arbitrarily far behind). The identical probe is exposed for a
  reader to re-check an already-recorded event before trusting it
  (`advance-review-status --project P --event E --candidate-sha S`; a
  stale event is reported as though it were absent). Neither call is
  wired as a blocking gate on `submit-review`'s
  own exact-head proof, which always runs in full regardless.

See `docs/infra-444-candidate-notes.md` for the full diagnosis, the
search for an existing mechanism to reuse, and the per-operation
statement.

## Known limits

- GitHub offers no atomic "create only if none is open". Inside one
  project publication is serialized by the reviewer claim; two PROJECTS
  sharing one repository and base are not. A pull request that appears
  between publication's list and its create leaves two open: submitters
  keep queueing, integration refuses, and the Coordinator closes one.
- A pass looks at most 10 pending wakes deep for the slot owner. An owner
  queued deeper than that is not reached: a resubmit does not move it (it
  replays the same wake, in the same place), so the supported clearing
  command is `candidate-withdraw` on a waiter ahead of it -- see the table
  above.
- Every retry of a waiting publication rewrites its own journal row
  (`reason`, `updated_at`) and advances the wake's `attempts`/`updated_at`;
  it writes no other wake state, no event and nothing to GitHub.
- Only `candidate submit` files the stray-pull-request coordinator action
  (`candidate-ready` reports the stray numbers in `stray_pull_requests`
  but files nothing, like every other coordinator action).
