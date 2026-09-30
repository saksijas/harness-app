# INFRA-447 — the release pass reaches the wake that owns the open pull request

## The contract

When publication answers **"another pull request holds the one open
slot"**, the release pass no longer looks for that pull request's owner
by walking the queue. Publication names the occupying pull requests'
head **identities** — `(head_ref, head_sha)` — and the pass goes
**straight** to the pending wake whose candidate IS one of those heads,
however deep in the queue it sits. Reachable, not exempt: that wake is
then re-read through the same gate every other release read crosses, so
it can still be refused (see **INFRA-442 interaction** for the one
refusal that becomes materially more likely). And *reached* is not
*publishable*: whatever that wake's own publication answers, the pass
never ENDS on it — see **The owner that cannot publish either**.
INFRA-404's bounded walk (`RELEASE_WALK_LIMIT = 10`) is untouched and
stays as the **fallback** for a slot no pending wake owns.

The head **sha** is half the key, not decoration. A branch name owns
nothing: branches are force-pushed and reused, so the pending wake
sitting on a ref is routinely a *different* candidate from the one the
open pull request has at its head (see **Live verification** below,
where that is true of every live collision tonight). Delivering that
wake makes publication answer `pull_request_head_mismatch`, which is
neither `open_pull_request_occupied` nor `graph_blocked` — it ends the
release pass *and* makes `publication_still_waits` answer `False` while
the slot is still held, at which point `merger_session` drops the
project out of the "still waiting" set and opens an App Server session
once per catch-up interval, indefinitely. That is the cost INFRA-404
exists to avoid, so ownership is matched on the head, never the name.

That consequence is the whole point, and it does not belong to the
branch-name mistake alone: *any* answer from the wake the owner-first
jump reached that is neither "slot occupied" nor "graph blocked" used
to end the pass and flip `publication_still_waits` to `False` with the
slot still held. Matching on the head removed one member of that class
(`pull_request_head_mismatch`); **The owner that cannot publish
either** removes the class.

Both "who is next" readers that wait on the slot use the one rule:

| caller | file:line |
| --- | --- |
| `MergerTurnService.release_next_candidate` | `src/hermes_orchestrator/merger_turns.py:1942` (owner-first at `:2011`, owner named at `:2059`) |
| `MergerTurnService.publication_still_waits` | `src/hermes_orchestrator/merger_turns.py:2062` (owner-first at `:2090`, owner named at `:2110`) |

## How the owner is identified, and why that source is authoritative

1. `PullRequestPublisher.ensure` has already read GitHub for this
   project's open pull requests. It now reports the
   `(head_ref, head_sha)` of **every** open other-branch pull request
   whose head is in **this** repository, in list order, as
   `PublicationOutcome.occupied_heads`
   (`src/hermes_orchestrator/pull_request_publication.py:793`).
   * **Every** one, not `other_branch[0]`: the single-open-pull-request
     rule is enforced by this very check, so a hand-opened pull request
     can sit beside the Harness one and GitHub's list order says nothing
     about which is which. Reporting only the first silently disabled
     the whole fix whenever the other one was listed ahead of it.
   * Only **local** heads: a fork's ref and sha are facts about another
     repository and prove nothing about which local candidate owns the
     slot. A fork still occupies the slot (that decision is unchanged);
     the release pass is simply told nothing about it and falls back to
     the walk. `PullRequestSummary.head_repository`
     (`src/hermes_orchestrator/github.py:269`) comes from the list
     read's own `head.repo.full_name`, so no extra GitHub call is
     needed to tell a fork from a local branch.
2. `_publication_refusal` carries them on the delivery result the pass
   already receives, as `QueueDeliveryResult.occupied_heads`
   (`src/hermes_orchestrator/reviewer_delivery_preflight.py:240`,
   field at `src/hermes_orchestrator/codex_queue.py:664`).
3. `MergerTurnService._owner_of_the_open_pull`
   (`src/hermes_orchestrator/merger_turns.py:2113`) reads them back off
   that result and asks `CodexMerger.pending_wake_owning_head`
   (`src/hermes_orchestrator/codex_merger.py:6142`) for the one
   `pending` `wake_deliveries` row whose `branch` **and**
   `candidate_sha` are that head — first reported head that matches
   wins, and a head this pass already tried is skipped. No type or
   emptiness guard of its own: a **correction to the earlier version of
   this note**, which justified that by a census of live rows. A census
   is an observation about today's data, never an invariant (`NOT NULL`
   does not exclude `''`, and neither column has a `CHECK`). The reason
   the guard is dead weight is at the **producer**: the only values that
   can reach it came through `github.py`'s own validation of the list
   read — a `head.ref` matching `^[A-Za-z0-9][A-Za-z0-9._/-]*$` (so
   never empty) and a `head_sha` matching `^[0-9a-f]{40}$` — and a
   payload that fails either raises inside the list read, so the whole
   publication answers a *different* `publication_pending:` reason and
   no head is reported at all. An empty value, if one somehow arrived,
   matches no row: the failure direction is "no owner", never "the
   wrong owner". On a deployment with more than one reviewer
   runtime, `flow.merger` is `RoutedChannels`, which has no catch-all
   proxy, so the read is forwarded explicitly to the project's own
   stack (`src/hermes_orchestrator/merge_flow.py:2038`).
4. `MergerTurnService._owner_next`
   (`src/hermes_orchestrator/merger_turns.py:2160`) re-reads that wake
   through `CodexMerger.releasable_exact_candidate`, so the owner
   crosses the **same** one-candidate-at-a-time gate, expired-claim
   requeue, ambiguous-predecessor fence and seat-dispatch fence every
   other release read crosses. Owner-first changes **reachability
   only**; it grants no candidate an exemption.

Why GitHub discovery is the authority: the slot is a live fact about the
remote, and the occupant may be a pull request Harness never journaled
(opened by hand, or whose journal row was `refused`). Nothing is
inferred from journal history — the ruled-out alternative,
`candidate_pull_requests`, records `published` rows that survive a pull
request being closed (see
`test_a_historical_published_row_never_jumps_the_queue`), so it cannot
answer "who holds the slot now".

## Live verification (state.db, read-only, 2026-09-22 02:25 UTC)

Read with `sqlite3 -readonly ~/.local/share/hermes-orchestrator/state.db
'.timeout 30000'`. The queue moves, so every number below is as of
**2026-09-22 02:25:07 UTC** (2026-09-21 21:25 CDT); a later read will
differ.

### The deadlock itself, still running

```
select substr(updated_at,1,19), head_ref, reason from candidate_pull_requests
 where project_key='agent-orchestration' and state='pending'
 order by updated_at desc limit 10;

2026-09-22T02:24:31  prep/infra-374                     open_pull_request_occupied
2026-09-22T02:24:31  codex/agent-centered-design        open_pull_request_occupied
2026-09-22T02:24:30  prep/infra-398-ponytail-seat-hook  open_pull_request_occupied
2026-09-22T02:24:29  feature/infra-421                  open_pull_request_occupied
2026-09-22T02:24:28  feature/infra-413                  open_pull_request_occupied
2026-09-22T02:24:27  feature/infra-420                  open_pull_request_occupied
2026-09-22T02:24:26  feature/infra-403                  open_pull_request_occupied
2026-09-22T02:24:25  feature/infra-419                  open_pull_request_occupied
2026-09-22T02:24:24  prep/infra-412-cleanup             open_pull_request_occupied
2026-09-22T02:24:23  feature/infra-417                  open_pull_request_occupied
```

Exactly `RELEASE_WALK_LIMIT` = 10 publication asks in one pass, every
one refused, nothing released — and they are the ten **oldest** pending
wakes, which is the walk's reach. There are **21** pending wakes in
`agent-orchestration` (25 in total: 21 + 4 in `pr2-reboot`), so eleven
of them cannot be asked at all. An earlier identical pass ran at
02:16:37–02:16:46. This is the issue, live, repeating.

### Why the lookup key is the head and not the branch

`wake_deliveries.branch` and `wake_deliveries.candidate_sha` are both
`NOT NULL` columns written on every registration, and both are non-empty
on all 25 live pending rows. No `(project_key, branch)` pair is pending
twice right now, and no `(project_key, branch, candidate_sha)` triple
is either.

Joining every `published` pull-request row to the pending wake on the
same branch — the branch-name predicate the first version of this lane
used — gives five hits tonight, and **not one of them is at that pull
request's head**:

```
pr    head_ref                       pr head       wake candidate   verdict
----  -----------------------------  -------------  ---------------  -------------
334   prep/stale-settlement-outcome  056b69ec84b3   278591fed019     different sha
333   prep/infra-399-graph-hygiene   ac100acbdd31   848c30dc3692     different sha
332   prep/infra-395-coordinator     21d40cbb3e13   831b41d78efa     different sha
331   feature/infra-385              7af724d82e1c   2740cc7a0954     different sha
3698  feature/1all-3469              2cfb0ce83a45   e7a0efef9f7a     different sha
3698  feature/1all-3469              129d3a6c9d7a   e7a0efef9f7a     different sha
```

Each is a corrected resubmission registered *after* its predecessor's
pull request was published on the same branch, and the four
`agent-orchestration` ones all sit **past `RELEASE_WALK_LIMIT`** by
`created_at` (14th–17th of 21 on a re-read at 02:43; 15th–18th of 21 at
02:25, one older row having settled between the two). The ordinal
drifts every time a row settles; "past the walk, so unreachable by it"
is the claim, and it held on both reads. On branch names alone, whichever of those pull requests holds
the slot would have had the wrong candidate delivered to it: publication
answers `pull_request_head_mismatch`, the pass ends, and
`publication_still_waits` starts claiming nothing is waiting. On head
identity, either the branch has been force-pushed to the corrected
candidate — in which case GitHub's **live** head sha (what publication
reports; `candidate_pull_requests` only journals the heads Harness
itself published) matches the wake and the owner is reached — or it has
not, in which case nothing owns that head and the pass falls back to
the bounded walk. Read-only, neither can be told apart from the journal,
which is exactly why the ref alone is not an ownership predicate.

### One correction to the previous version of this section

The earlier text claimed PR #335 / `feature/infra-414` as the proven
live case. That query omitted `state = 'pending'`, which the production
read requires. All three `feature/infra-414` wakes are `completed`
(`…857889a2509c`, `…6bdaec536238`, `…4e38352fbcb6`), so nothing pending
owns that ref and #335 takes the fallback walk. The same is now true of
PR #336 / `prep/infra-406-s3-identity-notice`, whose owner
`fable_ready-infra-416-78f2ccbad00c-20260921T231559` was `pending` when
the critique read it at ~23:20 and is `completed` as of this read. The
earlier text also said "26 pending rows"; it was 27 at the critique's
read and is 25 at this one.

A second re-read at **02:36–02:45 UTC** found 26 pending (22 + 4) and
then 25 (21 + 4): the same shape, rows settling between reads. Two
things from that read are worth stating as claims rather than counts.
First, joining the `pending` wakes to every `published` publication row
on `(branch, candidate_sha)` — the production predicate — returns
**zero** rows, while the branch-name join returns five pull requests
and is wrong on all five. So on tonight's queue the lane finds **no
owner at all** and falls back to the bounded walk on every one of
them — the safe answer, and the exact opposite of what the branch-name
version would have done. Second, whether a live owner exists at all
depends on GitHub's *current* head shas, which cannot be read from
here; the journal only records the heads Harness itself published.

## The fallback

`pending_wake_owning_head` answers `None` for every reported head — and
the pass falls back to today's bounded walk, byte for byte — when:

* no `pending` wake is at that head. Three real shapes: a pull request
  opened by hand (covered by
  `test_the_release_walk_is_bounded_and_its_replay_writes_nothing_new`,
  which still asks exactly `RELEASE_WALK_LIMIT` wakes and reports the
  head's own outcome); a branch force-pushed past every registered
  candidate, so a wake carries the ref but not the sha
  (`test_a_force_pushed_head_is_never_mistaken_for_the_owner`); and a
  stale `pending` wake on a reused branch, which is the same shape;
* more than one is. A **correction to the earlier version of this
  note**, which said nothing enforces that count: `wake_deliveries`
  carries `UNIQUE (project_key, status, candidate_sha)`, so two rows at
  one head need two different `status` kinds — which is possible, but the
  index does most of the work. Precisely: `manifests.WAKE_STATUSES`
  admits **four** wakeable kinds (`FABLE_READY`, `FABLE_REWORK_READY`,
  `FABLE_BLOCKED`, `FABLE_COMPLETE`) and `candidate-ready --status` is
  caller-supplied (`cli.py:1054`, `emission.py:625`), so four are
  possible; the live store currently holds only two of them
  (`FABLE_READY` 518 rows, `FABLE_REWORK_READY` 37, read-only count,
  2026-09-22 UTC). An earlier version of this note said the kinds *are* two,
  conflating what is live with what the schema permits. The conclusion
  is unchanged either way. The `LIMIT 2` / `len(rows) != 1 → None` count is therefore a
  **determinism belt** on the residual shape, not the only protection,
  and it is still worth having: nothing in that index covers
  `(project_key, branch, candidate_sha)`, and a read that refuses to
  choose between two rows can never pick the wrong one;
* the occupant is a fork, so no head is reported at all
  (`test_no_head_is_named_when_the_only_occupant_is_a_fork`);
* the gate refuses the owner (`releasable_exact_candidate` → `None`);
* this pass already tried it.

## The owner that cannot publish either

Reaching the owner is not the same as the owner being publishable, and
the pass must not treat "I found the owner" as "the owner will now
take the slot". Its publication can answer anything a publication
answers, and none of those answers is `open_pull_request_occupied`:

| the owner's answer | how it arises |
| --- | --- |
| `publication_pending:more than one pull request has head …` | **two pull requests at that one exact head.** `github.discover_pull_request` refuses to choose (`MergeAmbiguous`) and `_discover` reports it as retryable. Supported on purpose in this codebase: `candidate_pull_requests`' UNIQUE key includes `base_ref` because "the same exact head proposed at two different bases is two distinct, unambiguous candidates", and a closed pull request beside the open one does it too. **Persistent** — it does not clear by itself |
| `publication_pending:publication_claimed` | a concurrent `merger-turn` holds the publication row. Transient |
| `publication_pending:<a GitHub 5xx or rate limit>` | the discovery or list read failed. Transient |
| `publication_refused:<reason>` | terminal; the wake leaves `pending`, so it cannot repeat |

Returning any of these as the pass's own outcome ended the pass — and,
in `publication_still_waits`, answered `False` while the slot was
demonstrably still held. That is the identical forever-loop the head
identity fixed for `pull_request_head_mismatch`, reached through a
different reason string; the persistent row of the table above makes it
a standing shape, not a one-tick blip.

So an owner's `publication_…` answer is **advisory**: it joins the
pass's `tried` set and the bounded walk carries on
(`_owner_also_waits`, `src/hermes_orchestrator/merger_turns.py:530`;
call sites `:2080` in `release_next_candidate` and `:2142` in
`publication_still_waits`). The pass then reports the **head's** own
honest `open_pull_request_occupied`, and the wait still answers `True`,
so no App Server session is opened. Two things it deliberately does
NOT do:

* it does not make the *owner* special beyond this. A SUCCESSFUL owner
  (no `publication_` prefix — it adopted its pull request and was
  delivered) is still returned at once, which is why the test is on the
  reason prefix and never on "came from the owner" alone;
* it does not change an ordinary walk candidate. Those still end the
  pass exactly as INFRA-404 wrote it.

**It cannot spin, twice over.** Both loops are `for _ in
range(RELEASE_WALK_LIMIT)`, and `tried` grows by exactly one on every
iteration — including this new one — while `_owner_of_the_open_pull`
never returns an id already in `tried`. So the owner is asked **once**
per pass even though the head's publication names it again on every
later step, `RELEASE_WALK_LIMIT` publication asks is the whole cost of
the pass, and the owner pays **one** attempt for its one real
publication try, never one per inspection (the owner-first lookup
itself — `pending_wake_owning_head` plus `releasable_exact_candidate` —
writes nothing at all). Both halves are proved at the production entry
points by `test_an_owner_that_cannot_publish_either_does_not_end_the_pass`
and `test_the_slot_still_waits_when_the_owner_cannot_publish_either`.

## A deliberate scope extension: the fenced predecessor

`src/hermes_orchestrator/merger_turns.py:2149-2153` — `predecessor_ambiguous`
joins `open_pull_request_occupied` and `graph_blocked` in the tuple of
reasons `publication_still_waits` steps over.

**The shape.** The one slot is occupied, the project's OLDEST `pending`
wake is durably latched `admission_identity_ambiguous` (INFRA-380
correction 9f9842ef's identity fence), and any other candidate is
pending. `register_wake` then refuses every other candidate —
`_ambiguous_predecessor` → `reason="predecessor_ambiguous"`
(`codex_merger.py:4494-4504`, surfaced at
`reviewer_delivery_preflight.py:388-399`) — **before any claim and
before publication is consulted at all**. The latched head itself is
never fenced by its own reason, so it is the one candidate whose
publication is asked, and it answers "the slot is occupied". Every
other answer in the pass, the owner of the open pull request included,
is `predecessor_ambiguous`: neither `open_pull_request_occupied`, nor
`graph_blocked`, nor owner-derived — so `publication_still_waits`
returned **`False` while the slot was demonstrably still held**, and
`merger_session.py:1146-1172` opened an App Server session once per
catch-up interval, forever. The same defect this issue exists to stop,
reached by a third route.

**Why it is fixed HERE and not deferred.** The lane's third critique
classified it as reachable on main today and therefore a follow-up
rather than a blocker for this lane. Fixing it here is a deliberate
scope extension, for three reasons:

1. it is the **same defect family** this lane exists to close — a pass
   that ends early while reporting that nothing is waiting any more;
2. it is **one tuple entry in a file this lane already changes**, with
   no new collaborator, no new read and no new write;
3. **INFRA-442**, already submitted at `a2b61bcb`, returns a
   latched-ambiguous wake FIRST
   (`transport_state.latched_ambiguous_pending_wake_id`, see the
   INFRA-442 section below), which makes this route materially more
   likely — "occupied slot + latched wake + one more pending wake"
   becomes a standing configuration rather than an ordering accident.
   Shipping 447 while leaving it would knowingly leave a hole that its
   sibling widens.

**Why the reason belongs in that tuple.** It means exactly what
`graph_blocked` already means at this point: the candidate could not be
attempted at all, it keeps its row, its state and its place, nothing
durable was written, and the candidates around it are all still waiting
for the same held slot. Stepping over it is the honest reading, and the
pass's answer becomes `True`.

**The other loop needs no change.** `release_next_candidate`
(`merger_turns.py:2061-2085`) sees the same reason as an ordinary
`ReleaseOutcome` and returns it as the pass's own outcome. That is
correct and is left alone: the outcome is only journaled by
`merger_session._release_and_journal_candidate` (no "nothing is
waiting" inference hangs on it), and nothing behind a latched head is
releasable in any case — the latched head is asked FIRST and every
candidate behind it carries the identical refusal — so stepping over
there would only re-ask candidates that all answer the same thing, and
would replace the reported reason with a less specific one.

Proved at the production entry point by
`tests/test_candidate_queue_slot.py::test_the_slot_still_waits_behind_a_latched_identity_ambiguous_head`,
which was seen FAILING (`assert False is True`) before the tuple entry
existed. It also pins INFRA-431's rule for this path: a wake merely
refused `predecessor_ambiguous` accrues **no** attempt, because the
refusal happens before the claim — only the latched head pays one
attempt, for its one real publication try.

## A recorded follow-up, not fixed here: `own_branch` is not fork-filtered

`src/hermes_orchestrator/pull_request_publication.py:706-711` matches
`own_branch` on `pull.head_ref == head_ref and pull.head_sha !=
head_sha` with **no** `head_repository` filter, while the
`occupied_heads` this lane added (`:793-797`) does filter. Evidence of
the consequence: a fork pull request whose `head.ref` string happens to
collide with a local candidate's branch still makes that candidate
answer `pull_request_head_mismatch`, which ends the pass and flips
`publication_still_waits` to `False`.

Out of scope here, and not widened by this lane: an owner is always
discovered and adopted before `own_branch` is reached, so only ordinary
walk candidates — position ≤ `RELEASE_WALK_LIMIT`, exactly as on main —
can hit it, and this lane's fork claim is only that a fork is never
*reported as an owner* (true and tested). The smallest fix is one
clause, `and pull.head_repository == repository`, in that
comprehension; it belongs to whoever owns the mismatch path, with its
own test, not to a reachability change.

## Deliberately NOT built (the issue's four out-of-scope items)

* **`RELEASE_WALK_LIMIT` is not raised or removed.** A deeper queue just
  breaks a bigger number; the constant and its every use are unchanged.
* **No ownership is inferred from journal history.** Only the live
  GitHub read publication already performed.
* **The single-open-PR rule is unchanged.** Nothing here creates,
  closes or adopts a second pull request.
* **The seat-dispatch-holder path is untouched.** A seat holder is still
  returned by itself and nothing is offered around it.

## INFRA-442 interaction

INFRA-442 changes release **ORDER** (priority-first) and is extracting
one shared ordering definition. This lane owns **reachability**.

* **Where they touch:** one file, `codex_merger.py`. INFRA-442 rewrites
  the `else` branch `SELECT` inside `next_releasable_candidate`
  (~`:6069-6090` after its own edit; `:6058-6067` on main), joining `admitted_issues` and reordering. This lane
  adds a new method, `pending_wake_owning_head`, ~60 lines further
  down, after `releasable_exact_candidate` and before
  `pending_heartbeat_wakes`. The regions do not overlap; a textual
  conflict is unlikely and, if git reports one, the resolution is to
  keep **both** (their `SELECT`, this method).
* **What the merge needs:** nothing else. This lane never calls
  `next_releasable_candidate` with a new argument, never sorts, and
  `pending_wake_owning_head` has no `ORDER BY` at all — it refuses an
  ambiguous match instead of choosing between two rows, precisely so no
  fourth copy of an ordering rule exists. Owner-first runs **before**
  the ordered read on each step of the pass, so whichever order
  INFRA-442 installs is what the fallback walk uses.
* **Merge checked:** `git merge-tree --write-tree a2b61bcb HEAD`
  (INFRA-442's submitted head) is **clean**. Two files overlap
  textually, `codex_merger.py` and `reviewer_delivery_preflight.py`, and
  the merged tree carries both lanes' edits in both files.
* **A semantic interaction, recorded not fixed — owner-first is not
  unconditional.** INFRA-442 made the ambiguity fence and the release
  order read one definition, `transport_state.
  latched_ambiguous_pending_wake_id`, which puts a **latched-ambiguous**
  pending wake at the HEAD of the release order (the fence previously
  keyed on a mutable priority and went silent the moment anything was
  reprioritised). Owner-first routes through
  `releasable_exact_candidate`, which consults that fence
  (`_ambiguous_predecessor(except_event_id=<the owner>)`). So once 442
  lands, an open pull request's owner sitting behind a latched wake is
  refused `predecessor_ambiguous` and the pass falls back to the walk,
  until the latch clears by a named positive resolution or terminal
  settlement. That is the intended safety behaviour — a claim past a
  latched wake can start a second input on top of a possibly live
  Reviewer input — and the fence is **not** bypassed here. Read the
  contract above as "the owner is *reachable* whatever its depth",
  never "the owner is always delivered": it still crosses every fence,
  and this is one of them. Acceptance (1) is scoped to the queue-depth
  refusal INFRA-404's walk imposed, which is the only refusal this lane
  removes.
* **Tests:** the tests added here assert the creation order of the
  rows (`ORDER BY created_at ASC, rowid ASC` over the durable table),
  which is the queue's depth, never the order releases are offered in.
  `tests/test_codex_merger.py` — INFRA-442's territory — is unmodified.

## Failure states and the supported clearing command

`H=hermes-orchestrator`, `P` = the project key (`demo`, `roadmap`, …).
Every command below is an existing `argparse` subcommand (verified in
`src/hermes_orchestrator/cli.py`); none is new to this lane.

| state | what you see | supported command |
| --- | --- | --- |
| Nothing dispatching; one pull request open | `merger-turn` reports `queued: pull request slot occupied by #N (ref)` | `H wake-deliver-administrative --project P --list-pending` — read-only; names every pending/claimed/stalled wake and what clears each |
| The occupant has **no** pending wake (opened by hand) | `--list-pending` shows no wake whose branch is that head ref | Close the stray pull request, then `H merger-turn --project P` to run the next pass |
| The owner wake exists but is `stalled` | `--list-pending` marks it stalled | `H wake-deliver-administrative --project P --requeue-stalled --event <event_id> --candidate <full_sha> --reason "<why>"` |
| Two pull requests carry the owner's exact head, so its publication answers `publication_pending:more than one pull request has head …` | `merger-turn` keeps reporting `queued: pull request slot occupied`, and the owner stays `pending` with one attempt per pass | Close (or retarget) the duplicate pull request — exact-head discovery refuses to choose between them on purpose — then `H merger-turn --project P`. Nothing is fail-closed meanwhile: the pass walks past the owner and keeps publishing whatever it can |
| The Reviewer cannot be reached by the ordinary delivery | the owner stays `pending` across passes | `H wake-deliver-administrative --project P --event <event_id> --candidate <full_sha> --reason "<why>"` (audited; never records a Codex admission proof) |
| The reviewer channel is `uncertain` | no wake can be delivered at all | `H wake-deliver-administrative --project P --restore-channel-only --reason "<why>"` |
| Which wake owns an open pull request? | — | `sqlite3 -readonly ~/.local/share/hermes-orchestrator/state.db '.timeout 30000' "select event_id, state from wake_deliveries where project_key='P' and branch='<head_ref>' and candidate_sha='<the pull request's live head sha>';"` — the row must be `pending` AND at that exact sha; a row on the branch at another sha is a predecessor or a superseded correction, never the owner |
| What is queued at all? | — | `H queue-list --json` |

## Tests

| acceptance | test |
| --- | --- |
| (1) owner 22nd of 23 is delivered; (3) skipped wakes keep row, place and attempts; (5) today's case reproduced | `tests/test_candidate_queue_slot.py::test_the_release_pass_delivers_the_owner_queued_22nd_of_23` |
| (2) a pull request with no matching pending wake behaves exactly as today | `tests/test_candidate_queue_slot.py::test_the_release_walk_is_bounded_and_its_replay_writes_nothing_new` (unchanged, still green) |
| (4) `publication_still_waits` uses the same owner-first rule | `tests/test_candidate_queue_slot.py::test_publication_no_longer_still_waits_while_the_owner_is_pending` |
| the routed (two-runtime) surface exposes the owner read and routes it per project, and each project's wake is reached by its OWN head | `tests/test_merge_flow_routing.py::test_the_owner_of_an_open_pull_request_is_read_from_each_projects_stack` |
| a branch force-pushed after registration is not the owner: the pass falls back to the walk and does not end on `pull_request_head_mismatch` | `tests/test_candidate_queue_slot.py::test_a_force_pushed_head_is_never_mistaken_for_the_owner` |
| and `publication_still_waits` still answers `True`, so no App Server session is opened per catch-up interval | `tests/test_candidate_queue_slot.py::test_the_slot_still_waits_when_no_pending_wake_is_at_the_open_head` |
| `True` really keeps the project out of `open()` — the other half of that claim | `tests/test_merger_session.py::test_admission_catchup_paces_the_publication_step_on_both_answers`, which COUNTS the App Server start attempts: none at all while the answer is `True`, exactly one per paced walk once it is `False`. It previously asserted only the walk counts, so it did not prove the half it was cited for — and `rpc.start_calls` cannot prove it either, because a failing `start` raises before it counts |
| an owner that cannot publish either does not end the pass, is asked exactly once, and costs one attempt — never one per inspection | `tests/test_candidate_queue_slot.py::test_an_owner_that_cannot_publish_either_does_not_end_the_pass` |
| and `publication_still_waits` still answers `True` for that shape, so the forever-loop has no second entrance | `tests/test_candidate_queue_slot.py::test_the_slot_still_waits_when_the_owner_cannot_publish_either` |
| a latched identity-ambiguous head fences every other candidate `predecessor_ambiguous`, and `publication_still_waits` still answers `True` while the slot is held — and no fenced wake accrues an attempt (INFRA-431) | `tests/test_candidate_queue_slot.py::test_the_slot_still_waits_behind_a_latched_identity_ambiguous_head` (the deliberate scope extension above; seen failing first) |
| a hand-opened pull request listed FIRST does not hide the owner | `tests/test_candidate_queue_slot.py::test_the_owner_is_reached_behind_a_pull_request_listed_first` |
| the occupied answer names every local head, by ref and sha, and never a fork's | `tests/test_pull_request_publication.py::test_the_occupied_answer_names_every_local_head_and_never_a_fork`, `::test_no_head_is_named_when_the_only_occupant_is_a_fork` |
