# INFRA-420: a deferred wake re-drives, is listed, and accepts a descendant

Deliverable: "deferred wake re-driven on ledger resolution; listed with
clearing text; descendant submit accepted onto a deferred ancestor".

Branch `feature/infra-420`, forked at `origin/main` b65c5b0e and merged up to
`origin/main` 39904b53 (INFRA-410's own merge, the incident candidate). File:
line references in section 1 are to the fork point; sections 2 and 6 are to
this branch.

The deliverable is three parts, and this document is organised around them:

| Part | What it is | Where |
| --- | --- | --- |
| 1. re-driven | a full merge window is a WAIT, not a verdict: the wake stays `delivered`, the verdict stays `submitted`, and the two EXISTING periodic owners re-drive it the moment the ledger resolves | §2 first two bullets, §4 |
| 2. listed with clearing text | `wake-deliver-administrative --list-pending` gains `holding`: every wake that owns work but is not undelivered, with `waiting` and `clearing` | §2 "Visibility", §7 last bullet |
| 3. descendant accepted | `candidate submit` of a pushed descendant is accepted onto an approved-but-unmerged (or legacy `deferred`) ancestor, retiring that ancestor's wake AND verdict in one transaction | §6 |

**The diagnosis in one sentence** (§1 proves it from the live rows): the
merge-window check runs at ADMISSION -- before `complete_review` writes a
`reviews` row and before any `merge_settlements` row exists -- so releasing
the wake `deferred` and settling the verdict left a pair that no periodic
reader selects and no settlement pass could resume; nothing in production
could ever re-drive it.

## 1. Diagnosis

### 1a. The incident, from the live rows (read-only, typed columns)

Candidate INFRA-410, sha 9621a881, PR #328, project `agent-orchestration`.

| Row | Live fact |
| --- | --- |
| `wake_deliveries` | created 04:45:43Z `pending`; dispatched 08:55:58Z; after the approval it went `deferred` (09:04:52Z); today 17:38:52Z the Builder's same-sha `candidate submit` adopted a fresh event onto the row and it is `pending` again |
| `submitted_verdicts` | ONE row, verdict `approved`, state **`settled`**, `result_json.kind = "deferred"`, `review_id = null`, reason "two merged candidates are still unresolved; intake is deferred until a prior pipeline resolves", created 09:04:50Z, settled 09:04:52Z |
| `reviews` | **no row** for INFRA-410 |
| `merge_settlements` | **no row** for INFRA-410 |
| `ci_merge_ledger` | 84 rows, all `resolved`; the two that filled the window (#326 17dd7228, #327 b65c5b0e) were recorded 08:48/08:55Z and resolved 09:26:21Z, 21 minutes AFTER the deferral |

So the link that broke is none of the ones the brief suspected:

* `resume_settlements` / `MergeSettlements.resumable` had NOTHING to resume:
  the window refusal happens at ADMISSION (`CandidateAdmission.admit` ->
  `CircleCiIntakeGate.validate`, ci_window.py:2649-2654 raises
  `MergeWindowExhausted`), which runs BEFORE `complete_review` /
  `record_verdict` (merger_turns.py:3605), so no review row and no
  settlement row is ever written. The `resume_settlements` docstring
  (reviews.py:5541-5544, "separated from its merge by ... a full window")
  describes a state this producer never creates.
* The seat tick was not the problem either. `SeatReviewDriver._review_step`
  (merger_session.py:2596-2650) re-drives `handle_turn` for an OUTSTANDING
  (`delivered`/`admitted`) wake with a `submitted` verdict every
  `retry_interval`. The deferral destroyed both preconditions in one step:
  `_settle_wake` released the wake `delivered -> deferred`
  (merger_turns.py:3430-3437, codex_merger.py:5905-5930) and
  `_settle_and_release` then recorded the outcome terminally,
  `submitted -> settled` (merger_turns.py:3273, `_is_settling_outcome`
  5404-5426 does not list `deferred`). After that no periodic reader selects
  the pair: `outstanding_wake` returns only `admitted`/`delivered`
  (merger_turns.py:1039-1053), `_TERMINAL_WAKE_STATES` contains `deferred`
  (merger_turns.py:290), `next_releasable_candidate` reads only `pending`.
* The merge-window check DOES re-evaluate (every admission calls
  `reconcile_event`), but nothing ever calls admission for this candidate
  again.

The only re-entry is `CodexMerger.register_wake`'s `state == "deferred"`
adoption branch (codex_merger.py:4705-4738), which needs a FRESH EVENT for the
same sha, i.e. a Builder re-running `candidate submit`. The code comments
claim otherwise in three places and are all wrong about production:
merger_turns.py:3413-3416 ("stays durably queued and re-enters intake"),
merger_turns.py:4662-4663 ("A full merge window defers the wake back to
pending"), ci_settlement.py:47-48 and :297-299 ("the deferred wake is picked
up by the ordinary release pass"). Nothing re-emits.

This is a code defect, not an absent tick.

### 1b. Every producer of `deferred`

Layer A, `MergerTurnService._settle_wake` admission (BEFORE any review row):

| # | Producer | Leaves | Re-driven by |
| --- | --- | --- | --- |
| A1 | `MergeWindowExhausted` at admission, merger_turns.py:3430-3437 (raised ci_window.py:2638, 2650) | wake `deferred`; verdict `settled` kind `deferred`; NO review; NO settlement; PR OPEN (published at submission, INFRA-381/404) and holding the one-PR slot | **nothing** (only a same-sha resubmit). THE INCIDENT |
| A2 | `PriorMergeFailed` at admission, merger_turns.py:3407-3429 | wake `deferred`; verdict `settled` kind `blocked_prior_failure`; no review; no settlement; PR open | **nothing**; same shape. Only reachable on a project with CircleCI policy and a failed prior merge on the SAME branch (ci_window.py:2622-2627 lets other branches through) |

Layer B, `ReviewService` AFTER `record_verdict` (review `approved`,
settlement `recorded`), all surfaced as `MergeOutcome.state == "deferred"`,
wake `completed` (merger_turns.py:3608), verdict `settled` kind `deferred`:

| # | Producer | Re-driven by |
| --- | --- | --- |
| B1 | window full inside the drive, reviews.py:6846-6851 (`has_capacity`) | settlement released to `recorded` (reviews.py:5527-5528, settlement.py:416-430) -> `resumable` -> `SeatReviewDriver._settlements_step` / `handle_turn` / `resume_settlements` re-drive it. NON-terminal today |
| B2 | "the exclusive merge claim is held elsewhere", reviews.py:5474-5480 and 9259-9264 | the other claimant finishes or its lease expires; row is `merging` then resumable. NON-terminal |
| B3 | aggregate fences `AGGREGATE_NON_MEMBER` / `AGGREGATE_ACCEPTING` / `AGGREGATE_HEAD_UNAUTHORIZED`, reviews.py:5362, 5438, 6668, 6683-6690, 6910-6925 | settlement stays `recorded`; merges when the designation finalizes (`aggregate-pr finalize` / `redesignate`). Waiting on a named command |
| B4 | stack member fences `STACK_MEMBER_FENCED` / `STACK_MEMBER_RECORDED`, reviews.py:5371, 5417, 5452, 6604, 6612, 6844 | integrates only through `settle_stacked_members`; by design |
| B5 | exact-head merge gate refusal, reviews.py:6967-6973 | `recorded`, re-proved on the next resume |
| B6 | `INCLUDED_CANDIDATE_AWAITING_RECONCILE`, reviews.py:6816-6822 | clearing command is `merge-reconcile` (named in the reason) |
| B7 | `settle_stacked_members` typed refusals, reviews.py:8392-8510 | zero writes, member stays `stacked` |

Layer B is the state the brief's preferred shape describes and it already
works: the review and settlement rows exist, `resumable` is non-empty, the
periodic pass re-drives. Only layer A is terminal with work owed.

Also `emission._intake` returns `("deferred", ...)` for a window-full
`candidate submit` (emission.py:1098-1099): the candidate is simply not
registered and the Builder is told so; no durable row, no PR slot held.

### 1c. What an agent could see

* `wake-deliver-administrative --list-pending`: selects only
  `pending`/`claimed`/`stalled` (administrative_wake_delivery.py:829-835); a
  `deferred` wake, and equally a `delivered` wake waiting to settle, is
  invisible.
* dashboard: reads `reviews` and `merge_settlements`
  (dashboard_sources.py:1368-1390); the incident had neither row.
* `roles status`: no wake information.
* `candidate submit` of a descendant: `_candidate_submit_recover_descendant`
  (cli.py:8059-8071) finds no wake in its state list and refuses "expected
  one outstanding wake for the Sol-owned ancestor candidate", naming no
  action. With layer A fixed the ancestor is a `delivered` wake with an
  APPROVED verdict waiting to merge, and the function refuses that too ("the
  ancestor candidate already has a submitted Sol verdict"). The Builder had
  to force the branch back. Section 6 is the rule that replaces both
  refusals.

## 2. What changed (file:line on this branch)

One rule: **an approval that meets a full merge window is a wait, not a
verdict.** No new table, no new command, no new scheduler.

* `merger_turns.py:3480` (`_settle_wake`, `except MergeWindowExhausted`): no
  longer calls `release_delivered_wake(..., "deferred")`. It journals the wait
  once and returns the NON-settling outcome `merge_window_waiting`
  (`MERGE_WINDOW_WAITING`, `:296`; listed in `_is_settling_outcome`, `:5496`).
  Durable state while waiting: wake `delivered`, verdict `submitted`, zero
  other writes. This is the exact shape `admission_race` and
  `coordinator_action_pending` already use.
* Re-drive, both existing owners, nothing new:
  * seat projects: `SeatReviewDriver._review_step` already re-drives any
    outstanding wake with a `submitted` verdict through `handle_turn` every
    `retry_interval` (unchanged code);
  * every project (Codex `MergerSession.reopen_if_allowed` and the seat tick
    both call it): `resume_graph_blocked_settlements` (`:1888`) now also
    selects a delivered+submitted pair that journaled
    `merger.merge_window_waiting`, with the cheap advisory read
    `CiWindow.has_capacity` (committed ledger) in place of the graph one.
    `_ever_graph_blocked` became `_ever_journaled(event_type, ...)` (`:1944`);
    `_journal_window_waiting` (`:1965`) writes the one event per wake.
  Admission replays the event's decided reconciliation with zero CI calls and
  re-derives the window from the committed ledger (`ci_window.py:1611-1613`,
  `_decision_from_committed`), which `CiSettlementTick` advances -- so the
  merge happens on the first pass after the ledger has room.
* `codex_merger.py:131`: `MERGE_WINDOW_WAITING_EVENT` lives beside
  `MERGER_GRAPH_BLOCKED_EVENT` so the listing can read it without importing
  `merger_turns` (which imports the listing module).
* Visibility, `administrative_wake_delivery.py:851-930`: `--list-pending`
  gains `holding`: every `delivered`/`admitted`/`deferred` wake with its
  published PR number, `waiting` (`merge_window_full`, `awaiting_verdict`,
  `settlement_retry`, `deferred_needs_resubmission`) and `clearing`. For the
  window wait: "none: approved; the daemon merges it once a prior merged
  candidate resolves (N unresolved now). To do it by hand: `ci-settle
  --project P`, then `merger-turn --project P`. Do not resubmit" -- followed
  by what to read when the count never drops (`ci-settle`'s
  `observation_errors`/`failed=`), the command that clears a row that never
  resolves at all (`ci-repair-begin --unresolved-merge-sha ...` then
  `ci-repair-merged`, §7), and the descendant route. Human
  output prints a `- HOLDING ...` line (`cli.py:4975`). `wakes` is unchanged.
* `candidate submit` of a descendant: section 6.
* Comments that claimed a deferred wake "re-enters intake" / "goes back to
  pending" / "is picked up by the ordinary release pass" are corrected
  (`merger_turns.py` prevalidation note, `ci_settlement.py:47`, `:297`).

Why holding the Reviewer while waiting costs nothing: the waiting candidate's
PR is open, so the one-PR slot already blocks publication of every candidate
behind it. Before the fix the freed Reviewer had nothing it could be given.

## 3. Deliberately unchanged

* **A2 `PriorMergeFailed` still releases the wake `deferred`.** Keeping that
  wake `delivered` would hold the Reviewer (`_reviewer_is_held`,
  codex_merger.py:477) that the `CI_REPAIR_REQUIRED` wake for the failed
  merge needs -- a likely deadlock. I read the fence, not the repair
  delivery end to end, so this is a risk not taken rather than a proof. It is
  only reachable on a CI-configured project for a candidate on the SAME
  branch as the failed merge. It is now VISIBLE (`holding`,
  `deferred_needs_resubmission`) and its clearing command is named: re-run
  `candidate submit` for the same sha (`register_wake` adoption,
  codex_merger.py:4705). What happens to its open PR: it stays open and keeps
  the slot until that resubmission or a corrected candidate; releasing the
  slot truthfully would mean closing the PR, which nothing here does.
* Layer B (`ReviewService` deferrals): review `approved` + settlement
  `recorded` is already resumable and re-driven. Not touched.
* `release_delivered_wake`, `register_wake`'s deferred adoption,
  `_TERMINAL_WAKE_STATES`: unchanged, so an existing `deferred` row and the
  same-sha resubmission workaround behave exactly as before.
* `emission._intake`'s `"deferred"` (window full at `candidate submit`):
  nothing is registered, no slot is held; unchanged.

Known cost: on a Codex project `MergerSession.review_active()` stays true
while an approval waits, so the App Server stays open for that window
(minutes), exactly as it does for `admission_race`.

## 4. Tests (each fails on the pre-fix behaviour)

Verified by reverse-applying the `src/` diff (keeping only the two constants
so collection works): all four fail on `'deferred' == 'merge_window_waiting'`
or `KeyError: 'holding'`.

* `tests/integration/test_deferred_wake_redrive.py` (production-shaped seat
  flow, `cli._run_daemon` ticks, `cli.main` listing):
  approval into a full window waits with the PR open, ticks change nothing,
  the queued candidate behind it is neither published nor dispatched; window
  frees -> the NEXT tick merges it (same event, same verdict) and the tick
  after dispatches the queued one; the listing names it and its clearing
  action; a Builder same-sha resubmit during and after the wait never merges
  twice.
* `tests/test_merger_turns.py::test_full_window_keeps_the_approved_wake_
  waiting_and_redrives_it` replaces `test_full_window_defers_and_returns_the_
  wake_to_pending`, which pinned the terminal behaviour (its name said
  "pending"; the row was `deferred`).

* `tests/integration/test_deferred_wake_redrive.py::test_a_descendant_
  accepted_onto_the_waiting_ancestor_is_never_merged_by_the_old_approval` and
  `tests/test_candidate_submit_descendant.py` (13 cases): section 6. All
  verified failing with the `src/` diff reverse-applied.

## 5. Conflicts to expect

`git merge-tree --write-tree HEAD <branch> | grep CONFLICT`, re-measured on
this branch's final head (after the `origin/main` 39904b53 merge; the counts
are unchanged from the measurement at the descendant-rule commits):

* `origin/feature/infra-403` (45175a53): none.
* `origin/feature/infra-414` (857889a2): none.
* `origin/prep/stale-settlement-outcome` (056b69ec): ONE, docstring-only, in
  `merger_turns.py` `_is_settling_outcome`: both sides append a paragraph.
  Keep both; the kind tuple itself merges cleanly (it gains both
  `stale_settlement` and `MERGE_WINDOW_WAITING`). That branch also makes
  `complete_admitted_wake` conditional on `_is_settling_outcome`; this
  outcome returns before that line, so the two compose without interaction.
* `origin/prep/infra-419-wip` (a73d8412): TWO, both "keep both sides", both
  from the `holding` listing (not the descendant rule):
  `administrative_wake_delivery.py` `list_pending`'s return dict (this branch
  adds `"holding"` and the `_holding_wake` method, 419 adds
  `"seat_packets"`) and `cli.py` `--list-pending` human output (this branch's
  `- HOLDING ...` generator, 419's `- packet ...` generator; each needs its
  own `*( ... )` group). `_candidate_submit_recover_descendant` and
  `merger_turns.py` merge cleanly against all four.

Composition with INFRA-403: 403 adds `resume_pending_merges`, a per-tick
convergence for a merge whose CALL outcome is unknown -- a state AFTER
`record_verdict`, keyed on settlement rows. This fix covers the state BEFORE
any review/settlement row exists, keyed on the wake + submitted verdict.
They do not overlap: once admission passes, `complete_review` runs and 403's
convergence owns whatever happens next. 403's note that the seat driver
"needs no such pass" stays true here for the same reason -- the seat's own
`_review_step` is the re-drive.

## 6. The descendant rule (`cli.py:8035` `_candidate_submit_recover_descendant`)

The Builder pushes B (A is an ancestor, same branch, same pull request) while
A is approved and unmerged, then runs `candidate submit`.

**Rule.** B is accepted unless A is merged or a settlement row already owns
A's merge. Accepting retires A's wake AND A's verdict in the one transaction
that already returned the writer. After it nothing can settle A.

Accepted ancestor shapes (one wake for the sha, ancestry proven):

| Wake | Verdict | What it is |
| --- | --- | --- |
| `pending`/`delivered`/`admitted`/`stalled`/`publication_refused` | none | unreviewed; unchanged, journals byte-identically |
| `delivered` | `submitted`, document `approved` | approved-unmerged: waiting for the merge window (`merge_window_waiting`), OR refused re-admission because the head already moved to B (`candidate is not the current branch head` -> non-settling `admission_race`, forever). Admission runs before `complete_review`, so no `reviews`/`merge_settlements` row exists and nothing is lost |
| `deferred` | any (legacy: `settled`, kind `deferred` or `blocked_prior_failure`) | terminal; nothing periodic selects it |

What is written, all in one `BEGIN IMMEDIATE` transaction:

* wake `-> completed`, compare-and-set on the state just read. `admit_wake`
  is a CAS on `state = 'delivered'` (codex_merger.py:5782), so a concurrent
  settlement and this retirement cannot both win: if admission wins the wake
  is `admitted` and the retry here refuses; if this wins `admit_wake` writes
  nothing.
* verdict `submitted -> settled`, `result_json.kind =
  "superseded_by_descendant"` (`merger_turns.py:772`
  `retire_superseded_submission`). This is `_record_settled_in`'s exact write
  -- same CAS on `state = 'submitted'`, same `result_json` shape -- so it is
  the existing supported retirement, not a new verdict state (the column
  still only holds `submitted`/`settled`). An already `settled` verdict
  (legacy `deferred`) is left byte-identical. `verdict_json` is never touched.
* lease writer `sol -> fable`, `submitted_candidate_sha = NULL` (unchanged).
* ONE `candidate.superseded_by_descendant` event; for the two new shapes it
  also carries `superseded_wake_state` and `superseded_verdict_retired`.

**Why the periodic re-drive can never pick A up again.** Every reader that
can reach `_settle_wake` needs BOTH an outstanding wake and a `submitted`
verdict for the same event: `resume_graph_blocked_settlements`
(`outstanding_wake` returns only `admitted`/`delivered`, then
`_pending_submission` needs `state = 'submitted'`, then the journaled
`merge_window_waiting`), `SeatReviewDriver._review_step` (same two reads),
`handle_turn`, `recover_outstanding`. After acceptance A's wake is
`completed` and its verdict `settled`: both selections are empty, each alone
would suffice. `register_wake`'s adoption only re-opens a `deferred` row, and
the lane head is B, so `candidate submit` cannot re-emit A. The verdict is
retired (not just the wake) because a `submitted` row with no review is never
reconciled by `reconcile_orphaned_submissions` (INNER JOIN on `reviews`) and
`has_pending_submission` is project-wide: left `submitted` it would keep a
Codex App Server open and make the seat driver call `handle_turn` for B's
wake every retry interval.

Proof: `test_a_descendant_accepted_onto_the_waiting_ancestor_is_never_merged_
by_the_old_approval` -- production-shaped seat flow, B submitted through
`cli.main`, window freed, three daemon ticks: zero merge calls, no `reviews`
or `merge_settlements` row for A, then B is dispatched, admitted and merged on
its own approval; the merge list gains exactly `[B]`.

Refusals (all typed `EmissionBlocked`, exit 1, zero writes -- asserted
row-for-row over wakes, verdicts, leases, reviews, settlements, ledger and
events):

| Code / text | When | Clearing action named |
| --- | --- | --- |
| `(ancestor_merged)` | a `reviews` row `merged`, a `merge_settlements` row `merged`/`settled`, or any `ci_merge_ledger` row for A's sha. Durable rows only; no GitHub call was added | branch the new commits from `origin/<integration branch>` and submit them as their own candidate |
| `(ancestor_merging)` | a `merge_settlements` row for A in `recorded` or `merging`. The text says "merging under a live claim until T" for a live lease, else "'<state>' and re-driven automatically" | wait; `merge-settle --project P` drives it by hand; then branch from the integration branch |
| "already has a submitted Sol verdict and its wake is '<state>'" | `admitted` with a verdict (settlement in flight) or a non-approved verdict (findings the lead has not received) | `merger-turn --project P` settles it now, then submit again |
| "expected one outstanding wake ..." | no wake for A in any accepted state (e.g. layer B: wake `completed`, settlement caught above first) | unchanged text |
| "not an ancestor ..." / "changed concurrently; retry" | unchanged | unchanged |

**Why the refusal set is exactly right.** `MergeSettlements.resumable`
(`settlement.py:39`, `RESUMABLE_STATES`) selects exactly
`recorded`/`merging`/`merged` -- every one of which this function refuses,
`merged` and `settled` as `ancestor_merged` and the other two as
`ancestor_merging`. The only remaining settlement state is `failed`, and a
`failed` row is re-openable only by `MergeSettlements.reopen_failed`, whose
two callers (`reviews.py:8409`, `:9246`) both require a `reviews` row for the
ancestor; a settlement row cannot exist without one, and a `reviews` row
cannot exist for an accepted shape at all, because admission runs before
`complete_review` and every accepted shape's wake never passed admission
(`delivered`/`deferred`/unreviewed). So there is no state in which a
settlement survives acceptance and later merges A's pull request. Nor can a
verdict come back: `submitted_verdicts` only ever holds `submitted`/`settled`,
the retirement is the CAS out of `submitted`, and nothing CASes back.

Stricter than the brief on one point: an expired-claim `merging` row and a
`recorded` row also refuse. Their merge CALL may already have happened
(unknown outcome) or is owed by the resumable pass; accepting there would
leave a settlement that retries against a moved head forever.

Not covered: a reviewer-fix approval (`ACCEPT_WITH_REVIEWER_FIX`) is
`approved` like any other; B must already descend from the Reviewer's fix to
be pushable, so nothing special is done.

## 7. Sanity pass on the wait itself

* **Pull-request slot**: stays occupied while the wake is `delivered` --
  correct, the PR is open. Asserted: the queued candidate behind it stays
  `pending`, `dispatch_key` NULL, zero publisher calls, zero transport
  inputs.
* **Reviewer seat**: offered nothing else. `_review_step` returns on the
  outstanding wake before `_head_step` is reached
  (merger_session.py:2597-2650), by design: the queue pauses on the
  outstanding head.
* **Spin**: measured on the production-shaped flow, five daemon ticks while
  waiting: 0 new `events` rows (50 -> 50), 0 GitHub list/discover/get/merge
  calls, 0 CI calls. `resume_graph_blocked_settlements` stops at the
  committed-ledger `has_capacity` read; the seat driver's `handle_turn` is
  paced by `_due` to once per `retry_interval` (60 s) and replays the decided
  reconciliation. `merger.merge_window_waiting` is journaled once per wake
  (`_journal_window_waiting`), asserted `== 1` across ticks and the merge.
* **A window that never frees**: a ledger row leaves `unresolved` on its own
  only when `ci-settle --project P` (the `CiSettlementTick`) reads its
  pipeline green (`resolved`) or red (`failed`, which leaves the window and
  goes to the Reviewer's `ci-repair-*` custody). `merge-reconcile` is for
  externally merged pull requests and does not touch the ledger. A pipeline
  that can never be read -- or a real failure the CircleCI adapter classifies
  nonterminal -- stays `unresolved` forever and registers NO repair wake, so
  `ci-repair-merged`'s ordinary wake path (`bind_reviewer_repair_in`, which
  demands a `failed` origin) cannot reach it; `ci-settle` prints
  `observation_errors` naming why it cannot be read.

  **The command that clears exactly that row already exists**: INFRA-364's
  custody protocol, which is the sibling branch of the same
  `ci-repair-merged` transaction. `ci-repair-begin --project P
  --unresolved-merge-sha <the stuck merge sha> --pr <an independently
  reviewed corrective PR> --aggregate-pr ... --expected-head ...` binds ONE
  corrective pull request as the project's durable custody for that exact
  unresolved lineage terminal (`ci_repair_custody.begin`, refusing a
  `resolved`/`corrected`/mismatched terminal by code); once that PR is
  finalized and landed, `ci-repair-merged --project P` runs
  `MergeFlow._record_ci_repair_merged_in` -> `CiWindow.bind_custody_repair_in`
  (`ci_window.py:1151`, `:1355`), which CASes the stuck row
  `unresolved -> corrected` with the corrective merge recorded beside it, in
  one transaction with the custody row's consumption. That is what frees the
  window; `ci-repair-abandon` releases the custody binding without touching
  the ledger. The clearing text of the `holding` listing now names this
  route, not only `ci-settle`
  (`administrative_wake_delivery.py:885`, `:913-925`), asserted by
  `test_list_pending_names_the_waiting_candidate_and_its_clearing_action`.

  Residual gap (not this issue's): the custody route needs a settling
  aggregate pull request and a reviewed corrective PR, so a stuck row on a
  project with neither still has no one-command answer.

## 8. First critique @ 5f29693b -- answers

No BLOCKER, no MAJOR. One fix applied; the rest answered here.

- **FIXED (MINOR, the one the critique asked for before merge).**
  `_submitted_verdict_is_approved` (`cli.py:8254`) compared the persisted
  document's `verdict` to the literal `"approved"`. The normal path persists
  `parse_verdict`'s own output, whose `verdict` is already the durable
  value -- but `_persist_verdict` has a documented fallback to the RAW
  pre-parse document (`merger_turns.py:4556-4562`), and a raw reviewer
  document legally spells the approval `ACCEPT` or
  `ACCEPT_WITH_REVIEWER_FIX` (`verdicts.VERDICT_LABELS`). Read as not
  approved, the ancestor got the refusal naming `merger-turn --project P`,
  which on a waiting wake returns `merge_window_waiting` and changes
  nothing: a refusal that can never clear, i.e. the incident again. The
  value now goes through the existing `normalize_verdict`, so all three
  spellings answer the same and an unknown spelling is still not an
  approval. Test:
  `test_a_raw_reviewer_spelling_of_the_approval_is_still_an_approval`
  (both spellings), which failed with exactly that refusal before the fix.

- **REJECTED (TOO-DEFENSIVE): the `ancestor_merged` / `ancestor_merging`
  refusals are NOT unreachable, and the pre-existing refusal does not cover
  them.** Probed by deleting both blocks (`cli.py:8102-8146`) and running
  `tests/test_candidate_submit_descendant.py`: **6 failed, 8 passed**, and
  every failure is `assert 0 == 1` -- the submit is **accepted**, exit 0,
  the descendant delivered and the merged ancestor's wake and verdict
  retired. The "expected one outstanding wake" refusal cannot fire in that
  state, because the shape under test has exactly one (`delivered`). So the
  choice is not "an actionable message vs. a baffling one" but "a refusal
  vs. a wrong accept", and §6's proof is about what the ORDINARY paths
  produce, not about what a state can be put into by a crash, a repair or
  an older runtime. Both checks stay. (§6's sentence "a `reviews` row
  cannot exist for an accepted shape at all" is true of the ordinary path
  only; read it that way.)

- **RECORDED, not changed (MINOR): the `deferred` branch accepts a
  `submitted` verdict of any kind** (`cli.py:8168-8174`). `wake["state"] !=
  "deferred"` short-circuits the verdict check, so a `deferred` wake whose
  verdict row is still `submitted` is retired whatever it says. Reachable
  only by a crash between the two separate transactions that produce a
  deferred wake, and never for A1/A2 (the intake gate that raises
  `MergeWindowExhausted`/`PriorMergeFailed` is only reached with
  `external_gates=True`, so the verdict is always an approval there --
  `review_intake.py:824-825`). Tightening it would add a refusal, and a new
  refusal needs its own clearing command; the operator rule is to prefer
  deleting a check. Left alone deliberately, written down here so the next
  reader does not have to re-derive it.

- **RECORDED, not changed (MINOR): an externally merged ancestor is
  accepted and its record is then unrecoverable.** The `ancestor_merged`
  proof is durable rows only, by design (no GitHub call was added). If a
  human merges the ancestor's pull request while it waits -- which
  `docs/operations/merge-unknown-outcome.md` forbids in as many words --
  no `reviews`, `merge_settlements` or `ci_merge_ledger` row exists, so the
  descendant is accepted and the ancestor's wake and verdict are retired.
  The external merge then has no durable owner: `merge-reconcile --resolve`
  works from a review row and there is none. Pre-existing in kind (the same
  hole exists today for the unreviewed shapes) but newly reachable for an
  APPROVED candidate. Out of scope here; it is a GitHub read, which this
  change deliberately does not add.

- **DECLINED (MINOR, style): the `merge_window_full` clearing text**
  (`administrative_wake_delivery.py:900-925`). Everything in it is true and
  the operator rule demands a named clearing command for a fail-closed
  wait; splitting it into `clearing` + `clearing_if_stuck` changes the
  listing's key set (and its assertion in
  `test_list_pending_names_the_waiting_candidate_and_its_clearing_action`)
  for no behaviour. Left as one cell.
