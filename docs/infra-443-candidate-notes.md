# INFRA-443 — closing a `corrections_required` pull request automatically

When a Reviewer returns `corrections_required`, the candidate's pull
request used to keep holding the one publication slot until a human
closed it. On September 21 that was done by hand four times (#331–#334),
each time only after the queue (17–23 candidates) had already stalled,
and each time the queue freed within about ten minutes of the close.
The five `corrections_required` verdicts that day averaged 6.7 hours from
submission, so a slot held for a whole rework is the single largest idle
period in the pipeline.

Harness now closes that pull request itself.

## 1. The search the boundary required: every existing PR-close path

The boundary said to find an existing PR-close path and reuse it rather
than write a new closer. The search, and what it found:

| Where I looked | What is there |
| --- | --- |
| `grep` for `close_pull_request`, `close_pr`, `"closed"`, `/pulls/`, `"PATCH"` across `src/hermes_orchestrator/` | Only reads. `github.py:1926` `get_pull_request` (GET), `github.py:2032` `list_open_pulls` (GET), `github.py:2166` `merge` (PUT `/merge`), `github.py:2307` `create_pull_request` (POST) — line numbers as they stand after this work; the search itself was run on `origin/main`. **No `PATCH /pulls/{n}` anywhere, and no issue-comment POST anywhere.** |
| The publication owner — `pull_request_publication.py` `PullRequestPublisher` (`:456`) and its journal `PullPublicationJournal` (`github.py:997`) | Creates, adopts and discovers pull requests. Its terminal states are `published` / `refused` / `awaiting_integration_binding`; `refuse` (`github.py:1429`) and `refuse_published` (`github.py:1488`) mark the *row* refused and never touch GitHub. |
| Supersede — `assignment_supersede.py` | Supersedes assignments and directives. Nothing to do with pull requests. |
| Withdrawal — `candidate_withdrawal.py` | Withdraws a candidate's local/durable state. Every "close" in it is the English word; it makes no GitHub call. |
| `candidate_pull_requests` state transitions (`migrations/0120`, `0121`) | `pending → attempted → published / awaiting_integration_binding / refused`. There is no closed/withdrawn PR state and no code that would set one. |
| `project_decommission.close_external` (`:1967`) | Closes cmux workspaces and Sol tasks from a durable receipt, replayable step by step. The **shape** is relevant (a durable row a later pass re-drives); the GitHub surface is not — it closes no pull requests. |
| `merge.py` custody coordinators (`AggregatePrCoordinator.finalize` / `release`, `CiRepairCustody`) | Change the *custody row's* state to `closed` / `abandoned`. They never close the pull request on GitHub. |

**Conclusion: no PR-close path existed.** `GitHubClient.close_pull_request`
(`github.py:1948`) is therefore new, and it is deliberately the smallest
possible new thing — a bare transport primitive in the exact style of
`create_pull_request`: it journals nothing, owns no retry, and leaves
exactly-once to its caller.

Everything *around* it is reused rather than rebuilt:

| Concern | Reused mechanism | Why it fits |
| --- | --- | --- |
| Exactly-once + replay | The `review.return_pending` → `review.returned` deterministic-marker pair in `reviews.py` (`_ensure_return_pending_in` `:3428`, `return_corrections_to_lead` `:4900`, `reconcile_pending_returns` `:5074`) | Identical problem, already solved, already race-proved by three Sol corrections. INFRA-443 adds one marker type (`review.pr_closed`) beside `review.returned` and **no new intent at all** — the verdict's existing `review.return_pending` row is the whole retry state. |
| The two custody checks | `merge.custody_target_for_pull` (`merge.py:622`) | It already reads `aggregate_pull_requests` then `ci_repair_custody` for an EXACT `(repository, pr_number)` match, over the live-state tuples, and is the same resolver the settlement fence uses (`ReviewService._live_custody_target`). No second query, no hand-written table names. |
| The retry pass | `resume_settlements` (`reviews.py:6120`), right after `reconcile_pending_returns` | Every daemon startup, every Merger intake boundary, and `hermes-orchestrator merge-settle --project <key>` already converge here. Nothing new had to be wired into the daemon; `cli.py` changes only inside the existing `merge-settle --review` branch (§7, MAJOR 2). |
| The test double | `tests/test_merge.py` `FakeGitHub` and the harness's `JournalledGitHub` | The fakes the lane's existing tests already drive. No real GitHub call is made anywhere in this work. |

## 2. The acting point, and why

**Chosen: at the point the verdict is durably recorded — but as a durable
obligation, not an inline best-effort call.**

`ReviewService.record_verdict_in` (`reviews.py:3744`) is where a
`corrections_required` verdict becomes durable, and it already journals
`review.return_pending` in that same transaction. `record_verdict`
(`reviews.py:4368`) then runs the post-commit effect
`return_corrections_to_lead`, which INFRA-443 splits into two independent
obligations:

1. `_return_corrections_queue_transition` — the queue return, marked by
   `review.returned` (unchanged).
2. `close_corrections_pull_request` (`reviews.py:5259`) — the publication-slot close, marked
   by `review.pr_closed`.

Why this rather than a pure next-daemon-pass design:

- **It is already retryable, for free.** The close is owed exactly while
  a `corrections_required` review has a `review.return_pending` event and
  no `review.pr_closed` marker. That is a durable row a later pass
  re-drives — which is what the boundary asked to prefer — and it needed
  *no new table and no new intent event*, because the verdict already
  writes that intent.
- **It closes the slot at the verdict**, which is what the evidence asks
  for: the ten-minute-after-the-close recovery is only slow because the
  close waited for a human.
- **A GitHub failure degrades to the pass**, rather than the pass being
  the only path. `reconcile_pending_pr_closes` (`reviews.py:5543`, mirrored on
  `reconcile_pending_returns`) rides `resume_settlements`.

Step 2 runs even when step 1 is already marked, because
`return_corrections_to_lead` is also the replay entry and a review
recorded before INFRA-443 existed still owes its close. Step 2 can never
raise, so it can never interfere with step 1 or wedge the queue.

The GitHub call is made **outside any transaction** — the mutation
boundary is never crossed while holding a write lock. The custody read
and the freshness read are taken under that transaction's write lock,
but the lock is **released at the commit, before the GitHub calls**: a
custody designation committed in that two-call window is seen by
neither. That window is accepted, not eliminated — see the correction
notes in §7 (m1) — because narrowing it would mean holding a write lock
across the mutation boundary, which this module never does.

### 2a. Which pull request is closed, and how it is found

**Not `reviews.pr_number`.** That column is `0` for every
`corrections_required` row this deployment has ever written — ALL of the
live rows and ALL of the `superseded` ones, re-verified read-only at
2026-09-22T03:18:52Z. The proportion is the claim, not a count (round-3
d3-1): the total grows with every corrections verdict. `MergerTurnService` sets
`needs_external` only for an `approved` verdict
(`merger_turns.py:3401`), so GitHub discovery never runs for a
corrections verdict and the document is stamped `with_pr_number(0)`
(`merger_turns.py:3588`, whose own comment says "corrections may proceed
with no pull request at all (number 0)"). INFRA-217 retired the column
as reviewer-supplied authority (`verdicts.py:3`) and nothing writes it
after insert.

The number comes from the INFRA-381 publication row instead, keyed on
the four identity columns a review carries:

```sql
SELECT pr_number, base_ref FROM candidate_pull_requests
 WHERE project_key = ? AND repository = ? AND head_ref = ?
   AND head_sha = ? AND state = 'published' AND pr_number IS NOT NULL
 ORDER BY updated_at DESC, publication_id DESC
```

with `(project_key, repository, branch, reviewed_sha)`.

**This is a strict PREFIX of the table's identity, and the close refuses
rather than guesses when it is not enough** (round-2 correction MAJOR A,
which withdrew the previous claim here that "the row can only ever be
this candidate's own publication"). `candidate_pull_requests` is keyed
`UNIQUE (project_key, repository, head_ref, head_sha, base_ref)`
(`migrations/0121_candidate_pull_requests_custody.sql`), and 0121's own
comment says why: *"the same exact head proposed at two different bases
is two distinct, unambiguous candidates, never one anonymous row."*
There is no `reviews.base_ref`, and the project's current
`integration_branch` is not proof of the base a candidate was published
at — a project that retargets (the PR2 reboot moving off
`polysizer-refactor-2`) leaves rows at the old base. So the query reads
EVERY match: exactly one is closed, two or more are terminally refused
as `ambiguous_publication` with zero GitHub calls and both candidates
named. Today the live database has no duplicate on the four-column key
(checked read-only: zero groups with more than one `published` row) and
two distinct bases in use — so the refusal is "not yet", not "cannot".

Verified read-only against the live database — the join resolves exactly
the pull requests the operator has been closing by hand.

**Round-3 correction DOC-UNTRUE d3-1: this section no longer states a
count.** It has now been wrong in three consecutive rounds, not because
anyone mis-counted but because the number MOVES: the notes said 10 rows
and five resolutions, the round-3 critique re-read 12 and seven hours
later, and my own read-only re-read at **2026-09-22T03:18:52Z** found
**14 `corrections_required` rows, nine of which resolve to exactly one
published pull request** (#331, #332, #333, #334, #336, #337, #338,
#339, #340 — INFRA-385, -395, -399, -412, -416, -417, -423, -419, -403)
and five that resolve to nothing (INFRA-284, 1ALL-3283, INFRA-379,
1ALL-3003, INFRA-382, which predate INFRA-381 publication). Every new
`corrections_required` verdict adds a row, so any figure written here
is stale within hours. What matters is the SHAPE, which has not moved
in any round:

- every `corrections_required` row has `pr_number = 0` and exactly one
  `review.return_pending` event;
- **no** row anywhere has a `review.pr_closed` marker yet, so all of
  them enter the first sweep;
- the rows that resolve to exactly one published pull request take the
  ORDINARY close path — one GitHub state read each, then the outcome that
  read establishes (§2b) — and the rest terminalize as
  `no_pull_request` with zero GitHub calls;
- **zero** `(project_key, repository, head_ref, head_sha)` groups have
  more than one `published` row, so the ambiguity refusal would refuse
  nothing today.

The query, so the figure can be re-read instead of trusted:

```sql
SELECT r.issue_id,
       (SELECT COUNT(*) FROM candidate_pull_requests c
         WHERE c.project_key = r.project_key
           AND c.repository = r.repository
           AND c.head_ref = r.branch
           AND c.head_sha = r.reviewed_sha
           AND c.state = 'published' AND c.pr_number IS NOT NULL) AS matches
  FROM reviews r WHERE r.state = 'corrections_required';
```

The exposure is the same whatever the count is; §2b states exactly what
the first pass does with each shape, and §9 records the run on a fresh
live backup.

### 2b. Pre-existing reviews take the ordinary close path

`resume_settlements` runs `reconcile_pending_pr_closes` at **daemon
startup**, so the first start after this merges reaches every
`corrections_required` review the §2a query resolves — reviews days to
weeks old. Two things govern what happens to them.

1. **The ordinary close path, which IS a one-time GitHub state read.**
   `close_corrections_pull_request` re-reads the review under the write
   lock, resolves the publication row, and then
   `GitHubClient.close_pull_request` issues one
   `GET /repos/{repo}/pulls/{n}` before anything else:

   - 404 → `GitHubPullRequestMissing` → terminal `no_pull_request`;
   - state not `open` (closed, or closed-and-merged) → terminal
     `already_closed`, which is SUCCESS, not an error;
   - open and the live head is not this candidate's `reviewed_sha` →
     `head_moved`, zero writes;
   - open and held by `aggregate_pull_requests` or `ci_repair_custody` →
     `custody_refused`, zero GitHub writes (resolved before the read);
   - open, non-custody, still `corrections_required` → the comment POST
     and the `PATCH {"state": "closed"}`.

   So a review recorded before this feature existed is resolved by
   Harness itself on first sight, at the cost of one GitHub read, and no
   per-row operator command is needed for any row that exists at deploy
   time. The fences that make that safe are the same ones every
   post-deploy row rides: the `corrections_required` re-read under the
   write lock, custody, the reviewed-sha head fence at the transport,
   already-closed as success, 404 as terminal, and a GitHub failure
   deferred under a bounded budget with a journaled clearing command.
2. **A preview.** Before the first write of the first close, the sweep
   prints one stderr line per review it is CONSIDERING, naming
   `repository #N`, the issue and the review id. Round-3 MINOR m3-2: the
   line said "close pending", which announced closes that the per-row
   fences then refused (`held`, `superseded`,
   `administrative_condition`, `ambiguous_publication`,
   `custody_refused`, `no_pull_request`), and printed "(no published
   pull request)" for an ambiguous head that has two. It now says
   "considering" and names every published candidate it found. The line
   is printed only for rows the sweep is about to drive, and a settled
   row leaves the sweep's own selector, so a settled close never prints
   again.

**INFRA-443 Reviewer correction ed00673f (Important): the adoption
boundary is deleted.** Rounds 2 and 3 answered round-2 MAJOR D with an
*adoption boundary* in front of that path — `review.pr_close_adoption`
recording `MAX(events.sequence)` at the first pass that found an owed
close, and `_is_pre_adoption_close` holding every review whose
`review.return_pending` intent sat at or below it as
`review.pr_close_not_adopted`, with zero GitHub calls. The Reviewer
re-ran the candidate against a `.backup` copy of the live database and
reproduced what that meant in practice: **14 sweep rows for
`agent-orchestration`, 11 held `not_adopted`** (INFRA-385 #331, -395
#332, -398 #343, -399 #333, -403 #340, -412 #334, -416 #336, -417 #337,
-419 #339, -421 #342, -423 #338), 3 `no_pull_request`, and of those pull
requests only #343 still open on GitHub. Nothing ever revisited a held
row, so:

- the ticket's own live case (#343) was not closed by the candidate at
  all, and the only way forward was **eleven** hand-run
  `merge-settle --project agent-orchestration --review <review_id>`
  commands, one per row — against the operator's standing
  "no Coordinator in the loop";
- `hermes-orchestrator status` listed the ten ALREADY-CLOSED pull
  requests as "held pull-request closes" indefinitely, and each held row
  printed one `publication-slot close considering …` line on every later
  pass (daemon start, every Merger intake boundary, every
  `merge-settle`).

The correction asked for a one-time GitHub state read for pre-adoption
rows. The ordinary path above *is* that read, so the boundary is deleted
rather than given a second read of its own: `_pr_close_adoption_boundary`,
`_recorded_adoption_boundary`, `_is_pre_adoption_close`,
`_hold_unadopted_close`, the `review.pr_close_adoption` and
`review.pr_close_not_adopted` event types, the `not_adopted` outcome and
its `held_pr_closes` source are all gone. That is the operator's rule
for this project — prefer the correction that deletes a check to the one
that adds another — and the retroactive sweep the boundary was raised
against is what the operator's own stopgap script
(`~/.local/share/hermes-orchestrator/operator-tools/coordinator-checkin.py:63-87`
— an operator tool outside this repository, whose step 6 runs
`gh pr close` for exactly this shape at line 81) already performs by
hand, unattended and without the reviewed-sha head fence. The
preview (point 2) is what round-2 MAJOR D's own "smallest fix" asked
for, and it stays. `held_pr_closes`' other three sources — `abandoned`,
the reversible marker outcomes and the `operator_hold` pair — are
untouched. See §9 for the verification on a fresh live backup.

## 3. The failure-state table

Every state below is visible in `events`, every terminal one converges
without help, and every one that is not terminal names either a command
that is in argparse **and** runnable in exactly that state, or the
operator action that clears it. Nothing writes an event on every pass.

Round-2 correction DOC-UNTRUE (critique §7): the previous table claimed
nine terminal rows and had eight, and omitted `already_settled`, a real
return value (`reviews.py`, the marker-already-present early return).
**This table is 14 rows — 9 terminal and 5 that wait** (round-3
corrections MAJORs 2 and 4 moved `ambiguous_publication` and
`administrative_condition` out of "terminal" and into "waits, with a
command"; Reviewer correction ed00673f deleted the `not_adopted` row
with the adoption boundary, §2b).
`close_corrections_pull_request` returns 13 distinct strings
(`already_settled`, `superseded`, `administrative_condition`,
`ambiguous_publication`, `no_pull_request`, `custody_refused`, `held`,
`closed`, `already_closed`, `closed_without_comment`,
`head_moved`, `deferred`, `abandoned`); `no_pull_request` has two rows
below because it is reached two ways (no publication row, and GitHub's
404). Each
terminal row writes the deterministic `review.pr_closed` marker
(`event:review.pr_closed:<review_id>`) except `already_settled`, which
IS that marker already being present; a marker whose outcome is one of
`REVERSIBLE_PR_CLOSE_OUTCOMES` is terminal for the AUTOMATIC passes
only, and a later operator grant re-opens the close under a
grant-numbered marker id.

| State | What an agent sees | Clearing command | Verified |
| --- | --- | --- | --- |
| Already settled | the `review.pr_closed` marker already exists; returns `already_settled` having read one row and written nothing | none — terminal by definition; this is the exactly-once fence | `::test_the_close_is_not_repeated_on_a_replayed_return` |
| Close succeeded | `review.pr_closed`, `outcome: "closed"` | none — terminal | `test_a_corrections_verdict_closes_the_candidate_pull_request` |
| Closed, comment refused | `review.pr_closed`, `outcome: "closed_without_comment"`, `detail` saying the pull request **may** carry no reason (round-2 m-B: a transport failure after an accepted POST reports the same outcome) | none — terminal; the slot is free, which is what the queue needs | `tests/test_github.py::test_close_pull_request_closes_anyway_when_the_comment_is_refused` |
| Already closed | `review.pr_closed`, `outcome: "already_closed"` | none — terminal; already-closed is SUCCESS | `::test_close_pull_request_treats_an_already_closed_pull_as_success`, `tests/test_reviews.py::test_an_already_closed_pull_request_settles_the_close_as_success` |
| Custody refusal | `review.pr_closed`, `outcome: "custody_refused"`, `detail` naming `aggregate_pull_requests` or `ci_repair_custody` and `owner/repo #N`, **and the same line on stderr** | none — terminal and correct; if the designation itself is wrong, release or finalize it through its own `aggregate-pr` / `ci-repair` command | `::test_an_aggregate_pull_request_is_never_closed_by_a_corrections_verdict` (which also asserts the stderr line), `::test_a_ci_repair_custody_pull_request_is_never_closed` |
| No published pull request | `review.pr_closed`, `outcome: "no_pull_request"`, `detail` naming repository/branch/sha | none — terminal; nothing was ever opened for this head | `::test_a_candidate_that_never_published_settles_as_no_pull_request` |
| GitHub says the pull request does not exist (404) | `review.pr_closed`, `outcome: "no_pull_request"`, `detail` `GitHubPullRequestMissing: …` | none — terminal; GitHub has answered definitively | `::test_a_pull_request_github_says_does_not_exist_settles_terminally`, `tests/test_github.py::test_get_pull_request_raises_a_missing_error_for_a_404` |
| Review superseded | `review.pr_closed`, `outcome: "superseded"` | none — terminal; the slot belongs to the successor review, which owes its own close | `::test_a_superseded_review_closes_nothing` |
| Two published pull requests match (round-2 MAJOR A, round-3 MAJOR 4) | `review.pr_closed`, `outcome: "ambiguous_publication"`, `detail` naming every `#N onto <base>`, **and the same line on stderr**; listed by `held_pr_closes` in `hermes-orchestrator status`, because a real pull request is still holding the single publication slot | `hermes-orchestrator merge-settle --project <project_key> --review <review_id>`. The grant does NOT override the ambiguity — it cannot say which base this candidate was published at, and closing the wrong pull request is irreversible — so it re-drives and refuses again, zero GitHub calls, until one of the two rows is refused or retargeted through the publication journal | `::test_an_ambiguous_refusal_is_visible_and_has_a_way_back` runs the command in exactly this state, both before and after the journal is repaired; `::test_two_published_rows_for_one_head_refuse_the_close` |
| Administrative condition (round-2 MAJOR C, round-3 MAJOR 4) | `review.pr_closed`, `outcome: "administrative_condition"`, `detail` naming the condition; listed by `held_pr_closes` in `hermes-orchestrator status` with the pull request number the review unambiguously resolves to | `hermes-orchestrator merge-settle --project <project_key> --review <review_id>`. `_reprove_administrative_condition` fails closed on any exception, so a re-admission that never proves would otherwise leak the slot permanently; the grant is the operator deciding the re-admission is not coming, and it overrides this one condition (and only the holds present when they ran it) | `::test_an_administrative_condition_is_visible_and_has_a_way_back` runs the command in exactly this state; `::test_an_administrative_condition_leaves_the_pull_request_open` |
| Live head moved | `review.pr_closed`, `outcome: "head_moved"`, `detail` naming the sha it no longer heads | none — terminal; the pull request belongs to newer work | `::test_a_pull_request_whose_head_moved_is_not_closed`, `tests/test_github.py::test_close_pull_request_refuses_a_head_that_moved_with_zero_writes` |
| The issue is on an operator hold (round-2 MAJOR B, round-3 MAJOR 2) | zero GitHub calls, zero writes, no deferral counted; the close stays owed on the verdict's own `review.return_pending` intent. The state is the PAIR — an owed close on an issue whose `admitted_issues.state` is outside `CORRECTIONS_RETURN_FROM_STATES` — and `held_pr_closes` projects that pair as `state: "operator_hold"` into `hermes-orchestrator status`, naming the pull request that holds the slot and the command below | the operator's own resume re-drives it on the next pass with a full budget, **and** `hermes-orchestrator merge-settle --project <project_key> --review <review_id>` closes it without lifting the hold on the issue — the grant is the operator's explicit go-ahead for this one review | `::test_an_operator_hold_on_the_close_is_a_row_with_a_command` runs the command in exactly this state; `::test_a_close_is_held_while_the_issue_is_on_an_operator_hold`, `tests/test_merger_turns.py::test_pending_return_is_all_or_nothing_when_the_issue_is_operator_paused` |
| GitHub failed, attempts remain | `review.pr_close_deferred` with `attempt`, `max_attempts`, `abandoned: false`, the sanitized `reason` and `clearing_command`; the same line on stderr. No marker, so the close still reads as owed | `hermes-orchestrator merge-settle --project <project_key>` | argparse `cli.py:1229–1240` (`--project` required); dispatch `cli.py:22157` → `resume_settlements(args.project)` → `reconcile_pending_pr_closes`. Runnable in this state and idempotent. `::test_a_github_failure_leaves_the_close_retryable_and_names_the_command` runs it for real |
| GitHub failed, budget exhausted | the **fifth** `review.pr_close_deferred`, `abandoned: true`, **and** the terminal `review.pr_close_abandoned` row (round-2 MAJOR E) carrying `attempts`, the sanitized `reason` and the retry command; one stderr line saying ABANDONED; listed by `held_pr_closes` in `hermes-orchestrator status`, because the pull request is still holding the single publication slot. The automatic passes then skip the row: no GitHub call, no event, no output | `hermes-orchestrator merge-settle --project <project_key> --review <review_id>` | argparse asserted from the journaled string itself in `::test_a_permanent_github_refusal_stops_after_a_bounded_budget`; dispatch `cli.py:22183` → `ReviewService.retry_pr_close`, which grants a fresh budget and re-drives the close. Run in exactly this state by `::test_the_journaled_retry_command_clears_an_abandoned_close` |

**Five** states are not terminal — round-3 DOC-UNTRUE d3-3: the prose
here used to say three and name three, while the table it sits under
counted four, and round-3 MAJOR 4 then moved two more out of
"terminal"; Reviewer correction ed00673f then removed the pre-adoption
hold entirely. Each is a *wait that terminates*:

- the **deferral** is bounded at `PR_CLOSE_MAX_ATTEMPTS` (5) per
  budget, each under a deterministic event id, so re-driving the same
  failure can never append a second identical row;
- the **abandoned** budget ends when an operator grants a fresh one;
- the **operator hold** ends when the operator's own resume moves the
  issue back into `CORRECTIONS_RETURN_FROM_STATES`, or when the grant
  names this one review; it costs one read per pass and no writes;
- the **ambiguity refusal** ends when one of the two publication rows
  is refused or retargeted and the grant re-drives the close;
- the **administrative condition** ends when the same-head re-admission
  proves, or when the grant says it is not coming.

**No held state is an absence.** Round-3 MAJORs 2 and 4: two of them
were. The `held` outcome wrote nothing at all, and
`ambiguous_publication` and `administrative_condition` wrote a marker
that then hid the row from the sweep, from `held_pr_closes` AND from
`retry_pr_close` — a live pull request holding the single publication
slot with no surface and no way out, which is the silent wedge this
issue exists to remove. `held_pr_closes` has three sources (the
`review.pr_close_abandoned` hold event, the reversible marker outcomes,
and the operator-hold pair joined through `admitted_issues`), so all
four slot-holding states are
rows in `hermes-orchestrator status` — payload `held_pr_closes`, plus a
human line naming each `issue repository #N (state)`, capped at three
with "+k more" (round-3 MINOR m3-3) while the payload stays complete.
Every row carries the command that clears it, and each drops out of the
projection the moment the close settles, the issue leaves its hold, or
an operator grants a fresh budget. The CLI wiring itself is asserted at
`tests/test_cli.py::test_status_reports_every_held_publication_slot_close`
(round-3 MINOR m3-6: it had no coverage at all, for a surface whose
whole purpose is visibility). The correction itself is already durably
recorded and returned to its lead in every one of these states, so none
of them can wedge the queue.

## 4. What is deliberately NOT built

The four out-of-scope items, none of which this change touches:

1. **The branch is not deleted.** `close_pull_request` issues one GET,
   one comment POST and one `PATCH {"state": "closed"}`. There is no
   `DELETE /git/refs/...` anywhere in this change. The corrected
   resubmission pushes to the same branch.
2. **Aggregate and CI-repair custody pull requests are never closed.**
   They are the refusal cases, not an edge case: a custody pull request
   belongs to a merge train, and closing it would destroy the train. The
   refusal is zero-write across the GitHub boundary and leaves both
   custody tables byte-identical; the only write is the audit marker that
   records the refusal and its reason, so the reason is visible and the
   row is not re-driven for ever.
3. **The single-open-PR rule is unchanged.** `GitHubIntakeGate`
   (`merge.py:1132`) and the publication journal are untouched. This
   change frees the slot the rule counts; it does not change the rule.
4. **How a resubmission publishes is unchanged.** No line of
   `pull_request_publication.py` or `PullPublicationJournal` changed, so
   a corrected resubmission publishes a fresh pull request, or adopts one
   per INFRA-404, exactly as it does today. Round-2 correction MAJOR C
   is the one place where that interaction bites: a **same-sha**
   readmission adopts the SAME publication row rather than publishing a
   fresh one, and `_adopt_published` → `_publication_eligibility_reason`
   → `refuse_published` terminally refuses a closed-unmerged pull. The
   only flow that re-admits the same sha is the typed
   `administrative_condition` recovery, and the close now leaves those
   pull requests open (§3).

Also not built, on purpose:

- **No new table, no new intent event and no new CLI command.** Adding
  a fifth reconciliation to `resume_settlements` was enough. `cli.py`
  gains ten lines in the *existing* `merge-settle --review` branch (the
  clearing command for an abandoned close); no new subcommand, no new
  flag, no daemon wiring.

## 5. Interaction with INFRA-439

INFRA-439 folds the out-of-band check-in script into the daemon. That
script already **detects** this condition (a terminal wake, no
`aggregate_pull_requests` or `ci_repair_custody` row referencing the PR);
it simply cannot act. INFRA-443 is the acting half, and the two do not
collide:

- The detection INFRA-439 is folding in becomes redundant for this
  condition, not conflicting. Once this lands, a `corrections_required`
  pull request is closed at the verdict; the script would find nothing to
  report.
- If INFRA-439 lands first and drives the close from its own daemon pass,
  it should call `ReviewService.reconcile_pending_pr_closes(project_key)`
  rather than re-deriving the condition. That is the whole point of the
  method's signature matching `reconcile_pending_returns`: it is already
  project-scoped, idempotent, zero-write when nothing is owed, and it
  returns the number of reviews it settled.
- Nothing here depends on INFRA-439. If it never lands, the close still
  happens at the verdict, and the retry still rides
  `resume_settlements` / `hermes-orchestrator merge-settle --project <key>`.

## 6. The comment posted on the closed pull request

`hermes_orchestrator.reviews.CORRECTIONS_CLOSE_COMMENT`. It says the
candidate needs corrections, that the pull request is closed so the
single publication slot keeps moving during rework, and that the
corrected resubmission republishes automatically. It contains no token,
no credential, no review id, no issue id and no candidate SHA — nothing
that is not already public on the pull request itself. That is asserted,
not just intended, in
`tests/test_reviews.py::test_a_corrections_verdict_closes_the_candidate_pull_request`.
The comment is posted **before** the close, so whoever opens the pull
request next reads why it is closed rather than finding it shut with no
reason. If GitHub refuses the comment the pull request is closed
anyway and the marker records `closed_without_comment` — freeing the
slot matters more than the courtesy, and a repository whose token may
close but not comment must not wedge the queue for ever (correction t1,
§7).

## 7. What the independent critique found, and what was done

The first candidate (`101009bf`) was returned FIX BEFORE REVIEW. Every
finding was re-verified here before acting on it; none was rejected.

### Fixed

| # | Finding | Fix |
| --- | --- | --- |
| **BLOCKER** | The close acted on `reviews.pr_number`, which is 0 for every real corrections verdict, so in production it closed **nothing** and journaled a `no_pull_request` marker saying it was settled | The number is resolved from the `candidate_pull_requests` publication row bound to the reviewed head (§2a). Proved against the live rows for #331/#332/#333 |
| **BLOCKER (tests)** | The tests passed only because the harness staged `pr_number=14` on the verdict — data production never produces | `Acceptance.submit` stamps `0` for a corrections verdict, exactly as `MergerTurnService` does, and `Acceptance.prepare` records the published publication row through the **real** journal (claim → attempted → complete). All five existing INFRA-443 tests failed under that shape before the fix, every one with `outcome == 'no_pull_request'` |
| **MAJOR 1** | No "still the current review" fence, though the sibling `_return_corrections_queue_transition` has one; a reconcile sweep racing a fresh verdict could close the successor's live pull request | `reviews.state` is re-read for this exact `review_id` inside the marker transaction (`superseded` marker, zero GitHub calls), **and** `close_pull_request` takes `expected_head_sha` and refuses with `head_moved` when the live head is not the reviewed one |
| **MAJOR 2** | A permanent 404/403 deferred for ever, writing an event and a stderr line on every pass, and the named command only re-deferred | 404 → terminal `no_pull_request` (`GitHubPullRequestMissing`); the remaining deferral is bounded at 5 with deterministic per-attempt event ids; at the bound the pass abandons the row (no call, no write, no output) and the journaled `merge-settle --project … --review …` grants a fresh budget and re-drives the close |
| **m1** (DOC-UNTRUE) | The docstring denied the custody TOCTOU | Docstring corrected: the window is real, two GitHub calls wide, and the note says why it is accepted |
| **m3** | The custody refusal was visible only as a raw `events` row | Printed to stderr, where the deferral already prints; asserted in the test |
| **m4** | `close_pull_request` missing from the `DeferredCollaborator` surface | Added |
| **m6** | The journaled command said `hermes`, which is not an installed script | Both commands now say `hermes-orchestrator` (`pyproject.toml:23`) |
| **t1** (TOO-DEFENSIVE) | A refused comment blocked the close entirely, wedging the slot for ever | The close proceeds and returns `closed_without_comment`; the marker records that the pull request carries no reason |
| **d1** (DOC-UNTRUE) | These notes presented the #331–#334 incident table as evidence for the chosen binding when it was evidence against it | §2a now shows that table as the live proof of the *publication-row* binding, with each review row's `pr_number = 0` stated |

### Round 2 (`f686946c`): five MAJORs, six MINORs, one TOO-DEFENSIVE, four DOC-UNTRUE

The second independent critique returned FIX BEFORE REVIEW. Every
finding was re-verified here before acting on it; none was rejected. One
was found to have drifted since it was written — see MAJOR D.

| # | Finding | Fix |
| --- | --- | --- |
| **MAJOR A** | The resolution dropped `base_ref`, which is part of the publication row's five-column identity, so two `published` rows can match and `LIMIT 1` picked by "most recently updated" — closing a pull request that is not the reviewed candidate's | The resolution reads EVERY match and the close REFUSES when there is more than one (`ambiguous_publication`, zero GitHub calls, both `#N onto <base>` named in the marker and on stderr). A review carries no base and the project's integration branch is not proof of one, so refusing is the only honest answer (§2a) |
| **MAJOR B** | The close was not gated by the operator hold that gates its sibling obligation, so an operator freeze stopped the queue return and not the irreversible GitHub close | The sibling's `from_states` is now the named `CORRECTIONS_RETURN_FROM_STATES`, read by both. Outside it the close returns `held`: zero writes, zero calls, no deferral counted, so a hold can never exhaust the budget and the next pass after the resume has a full one |
| **MAJOR C** | The close poisoned the candidate's publication row, so the `administrative_condition` recovery's same-sha readmission could never republish | `parse_administrative_condition_reason(record.reason)` is read on the marker transaction; a typed condition terminalizes as `administrative_condition` with zero GitHub calls and the pull request left open (§4, item 4) |
| **MAJOR D** | The first sweep after merge would close the live pull requests the §2a query resolves with no preview, because `resume_settlements` runs the reconcile at daemon startup | The adoption boundary and the per-sweep preview (§2b). **Superseded by Reviewer correction ed00673f: the boundary is deleted and only the preview remains (§2b, §9) — it answered MAJOR D's own "smallest fix", which asked for the preview.** Also corrected here: §2a omitted INFRA-416 → #336 (d-3). **Round-3 d3-1: §2a no longer states a count at all** — it states the query, the shape and a timestamped re-read, because the figure moved in three consecutive rounds (10 → 12 → 14 rows) while the fence stayed the same |
| **MAJOR E** | After the bound the held slot was invisible to every surface: no call, no event, no stderr, and no surface outside `reviews.py` read any `pr_close` event, so the queue wedged silently | The bound writes the terminal `review.pr_close_abandoned` row, and `held_pr_closes` projects it into `hermes-orchestrator status` (the pre-adoption holds it also projected are gone with the boundary, §9). `retry_pr_close` still clears it: the projection excludes any hold with a later `review.pr_close_retry` grant |
| **m-A** | The deferral reason was not sanitized | `sanitize_text(f"{type(error).__name__}: {error}")` |
| **m-B** | A lost comment response was recorded as "carries no reason" | The detail says it **may** carry no reason |
| **m-C** | `retry_pr_close` grants were undeduplicated | The grant carries a deterministic event id, so a raced identical retry writes one grant. **The round-2 fix overshot — round-3 MAJOR 3.** The id was keyed on the spent budget and the hold flag, both deterministic at an abandonment, so grant #2 collided with grant #1 and was swallowed. It is now keyed on the GRANT NUMBER, exactly as the abandoned marker is. The number of grants stays uncapped on purpose: nothing automatic reaches `retry_pr_close`, and each invocation writes at most two events |
| **m-D** | `merge-settle --review` silently short-circuited the ordinary per-review settlement | It still does, but the output says so (`"settlement_skipped": true`, and a human line telling the operator to rerun the same command) |
| **t-1** | `except Exception` around the comment POST would have swallowed a defect in Harness's own request construction | Narrowed to `(GitHubError, httpx.HTTPError)`; a real refusal or transport failure still degrades to `closed_without_comment`, anything else raises (`test_close_pull_request_degrades_only_for_a_transport_failed_comment`) |
| **d-1** | The notes claimed the four-column key "can only ever be this candidate's own publication" | Withdrawn and replaced with the prefix/refusal explanation (§2a) |
| **d-2** | "the sanitized `reason`" was untrue | True now (m-A) |
| **d-3** | §2a listed five resolutions; six resolved | §2a lists INFRA-416 → #336 and states today's re-read |
| **d-4** | `close_pull_request`'s docstring denied the duplicate comment | The docstring states the one replay that re-comments and why it is accepted |

### Recorded, not fixed

- **m2 — a superseded review's owed close leaves no trace.**
  `reconcile_pending_pr_closes` still selects only
  `state = 'corrections_required'`, so a review superseded before any
  pass ran never gets a marker. Verified: the pass returns 0 for such a
  row. Not fixed, deliberately. Dropping the obligation is *correct* —
  the successor review resolves its own publication row at its own
  reviewed head and owes its own close — and widening the query to
  every state would write a marker for each of the 304 live
  `superseded` rows on the first pass, one transaction each, for no
  behavioural gain. Any caller that does reach the close with a stale
  record now records `superseded` explicitly (MAJOR 1), so the only
  untraced case is one that was already terminal before the feature
  existed.
- **Round 2/3 recorded a carve-out here — that the adoption boundary
  fenced the SWEEP and not the return replay — which round-3 MAJOR 1
  then closed by moving the predicate into the close. Both are moot:
  Reviewer correction ed00673f deletes the boundary (§2b, §9), so both
  callers of `close_corrections_pull_request` simply close. The shape
  the carve-out was about is still worth knowing:
  `reconcile_pending_returns` re-drives `return_corrections_to_lead`
  for a `corrections_required` review whose `review.returned` marker is
  missing (a crash between the verdict's commit and its post-commit
  effects), and that path reaches the identical close — so that pass
  now closes the pull request too, which
  `::test_the_pending_return_replay_closes_the_publication_slot_too`
  asserts. The selector for it returns zero rows on the live database:

  ```sql
  SELECT r.issue_id FROM reviews r WHERE r.state = 'corrections_required'
    AND NOT EXISTS (SELECT 1 FROM events d
      WHERE d.event_type = 'review.returned' AND d.aggregate_id = r.review_id);
  ```

- **m-E (round 2) — a review superseded before any pass ran drops its
  owed close with no marker.** Unchanged from m2 below, consciously; the
  critique agreed the reasoning is sound.
- **m-F (round 2) / m5 — duplicate comment after a crash between the POST and the
  PATCH.** Real and cosmetic. Removing it needs either a marker written
  between two GitHub calls (a write inside the mutation boundary) or a
  `GET /issues/{n}/comments` round-trip to ask whether the last comment
  is ours — a new endpoint on the surface, for a duplicated courtesy
  comment after a crash in a one-call window. Not worth either.

## 8. Test runs

These are the round-2/round-3 runs; §9 records the runs for Reviewer
correction ed00673f. One process at a time, `PYTHONPATH=src`. Round 2 ran
every file the round-2 critique did not (`tests/test_merger_turns.py`,
`tests/test_completion_barrier.py`), which is how the zero-write
regression in §2b's first draft was caught.

| file | result |
| --- | --- |
| `tests/test_reviews.py` | **132 passed** |
| `tests/test_github.py` | **197 passed, 1 failed** — `test_complete_and_refuse_append_journal_events_on_the_same_connection`, pre-existing and identical on `origin/main` |
| `tests/test_merge.py` | **173 passed** |
| `tests/integration/test_codex_merge_acceptance.py` | **21 passed, 1 failed** — `test_prior_ci_failure_blocks_intake_with_critical_packet`, pre-existing |
| `tests/test_merger_turns.py` | **217 passed, 1 failed** — `test_issue_scoped_retry_loads_a_not_loaded_thread_before_proving_idle`, pre-existing and identical on `origin/main` |
| `tests/test_completion_barrier.py` | **31 passed, 5 failed** — all five `WorktreeIdentityUnprovableRefusal: wt:legacy:packet-1`, pre-existing and environment-bound |
| `tests/test_cli.py -k "status or merge_settle"` | **11 passed** — the status payload gains `held_pr_closes` and the existing per-review settlement is unchanged |

That is every failure in the verified files. None of them is caused by
this work, and each one reproduces on `origin/main`.

Round-2 failing-first evidence (each new test was seen failing before
its fix, on the committed `f686946c` behaviour):

| test | what it saw before the fix |
| --- | --- |
| `test_two_published_rows_for_one_head_refuse_the_close` | the close guessed `#14` out of two matching published rows and posted a comment on it |
| `test_a_close_is_held_while_the_issue_is_on_an_operator_hold` | the paused issue's pull request was closed (`reconcile` settled 1) |
| `test_an_administrative_condition_leaves_the_pull_request_open` | `'closed' != 'administrative_condition'` — re-proved against `f686946c`'s `reviews.py`/`cli.py` in a temp source tree |
| `test_the_first_sweep_after_adoption_holds_older_reviews` | the first sweep closed a weeks-old review's pull request, with no preview and no queryable row. **Deleted by Reviewer correction ed00673f (§9): closing it is now the required behaviour** |
| `test_a_verdict_recorded_after_adoption_is_still_closed_automatically` | guard for the fence above (passes either way by design). **Deleted with the fence (§9)** |
| `test_an_abandoned_close_is_a_queryable_row_in_the_status_surface` | `held_pr_closes` did not exist |
| `tests/test_github.py::test_close_pull_request_degrades_only_for_a_transport_failed_comment` | a `TypeError` in Harness's own comment request was swallowed as `closed_without_comment` |

Two existing tests asserted the behaviour the corrections change and
were updated with them:
`tests/test_merger_turns.py::test_pending_return_is_all_or_nothing_when_the_issue_is_operator_paused`
(one event now, not two -- the close is gated by the hold) and
`tests/test_reviews.py::test_a_permanent_github_refusal_stops_after_a_bounded_budget`
(the bound is now visible in `held_pr_closes`, not an absence).

## 7. The third independent critique (round 3, `19a38f42`)

Verdict: FIX BEFORE REVIEW — 0 BLOCKER, 4 MAJOR, 6 MINOR, 1
TOO-DEFENSIVE, 5 DOC-UNTRUE. The critique confirmed on live data that
round 2's headline risk is genuinely gone (the first sweep makes zero
GitHub calls against every pull request that resolves today), and that
the boundary fails toward holding in every degradation it could
construct. Every finding below was re-verified here before acting on
it; **none was rejected.**

| # | Finding | Fix |
| --- | --- | --- |
| **MAJOR 1** | The adoption boundary was read in ONE of the two callers that reach the close. `reconcile_pending_returns` runs seven lines earlier and reaches the identical close through `return_corrections_to_lead` with no watermark, so a pre-adoption review that crashed before its `review.returned` marker would have been closed retroactively; the guarantee was false, not firing (that selector returns zero live rows) | The four-part predicate moved INTO `close_corrections_pull_request` as `_is_pre_adoption_close`, applied as the last fence before the mutation boundary, so there is one definition and both callers inherit it. Minting moved to BOTH discovery passes and deliberately not to the inline close. **Superseded by Reviewer correction ed00673f: with no boundary there is no watermark to be inconsistent about, and the surviving property — the pending-return replay drives the close too — is asserted by `::test_the_pending_return_replay_closes_the_publication_slot_too` (§9)** |
| **MAJOR 2** | The `held` outcome was an ABSENCE: no marker, no `status` row, no clearing command — while the sibling had already terminalized its half as `superseded`, so nothing would ever re-drive it. Against this project's own operator rule that is a violation, not a taste question | `held_pr_closes` projects the pair as `state: "operator_hold"` (§3), and `retry_pr_close` accepts it: the grant is the operator's explicit go-ahead for one review and closes it without lifting the hold on the issue. A hold placed AFTER the grant still stops the close, because the grant records only the holds that existed when it ran |
| **MAJOR 3** | The retry grant's event id collided on the SECOND grant (`granted` is deterministically 5 at every abandonment, the hold flag deterministically 0), so grant #2 was swallowed, the budget was never reset and the row never returned to automatic ownership | The id carries the grant number. Proved by a RUN, which the critique did not have: two abandon/retry cycles, where the second grant returned `abandoned` (attempt 6 of an unreset budget) before the fix and `deferred` after it, and the following sweep closed 0 rows before and 1 after |
| **MAJOR 4** | `ambiguous_publication` and `administrative_condition` wrote the terminal `review.pr_closed` marker while leaving a real pull request OPEN, and the marker excluded the row from the sweep, from `held_pr_closes` AND from `retry_pr_close`: no surface and no way out, permanently | Both are projected, and both ARE clearable by the grant — `_pr_close_marker_state` answers "not settled" for a reversible marker once a grant is later than it, and the re-drive takes a grant-numbered marker id so exactly-once is unchanged elsewhere. The grant overrides the administrative condition (the operator deciding the re-admission is not coming) but never the ambiguity (a grant cannot name the base, and the wrong close is irreversible), so an unrepaired ambiguity refuses again at zero cost |
| **m3-1** | The hold is read inside the marker transaction, which commits before the GitHub calls, and the MAJOR B comment did not name that window | One paragraph at `reviews.py`, naming the two-call window, why it is the same accepted shape as the custody TOCTOU, and that the gate closes the DECISION gap rather than the window |
| **m3-2** | The sweep preview announced closes that the per-row fences then refused, and printed "(no published pull request)" for an ambiguous head that has two | "considering", and it names every published candidate it found (§2b) |
| **m3-3** | `held_pr_closes` had no cap and the `status` human line was unbounded | The human line names at most three rows and appends "+k more"; the `--json` payload is never capped. The query stays index-seeks-only — re-checked with `EXPLAIN QUERY PLAN` on the live 105,219-row `events` table for the two new queries as well |
| **m3-4** | A malformed adoption payload raised `KeyError` out of daemon startup and every intake boundary, with no clearing command | Read as "hold everything" (`MAX(sequence)`): fails toward holding, and holding has a per-review command |
| **m3-5** | A missing `admitted_issues` row makes the hold gate a no-op, while the sibling raises `KeyError` | Stated in `_issue_hold_state`'s docstring and kept as "not a hold" ON PURPOSE: the projection joins `admitted_issues`, so treating an absent row as a hold would put the close back into a state `status` cannot report — the exact defect MAJOR 2 is about |
| **m3-6** | The whole CLI surface was untested: zero occurrences of `held_pr_closes`, `pr_close` or `settlement_skipped` in `tests/test_cli.py` | `tests/test_cli.py::test_status_reports_every_held_publication_slot_close` asserts the clean payload, the seeded payload row, the human line and the cap, through the real `status` command |
| **t3-1** | `qa` and `post_merge_acceptance` hold the close and neither is an operator hold | Kept in the shared set, and discharged the way the critique's own alternative allows: the hold is now visible and clearable (MAJOR 2). Splitting the set would have made "the same set, the same decision" untrue, and what was missing was the surface, not a narrower set |
| **d3-1** | §2a's live figures were stale within the same day, for the third round running | §2a states the query, the shape and a timestamped re-read (14 rows, nine resolutions at 2026-09-22T03:18:52Z) and no longer depends on a drifting number |
| **d3-2** | `tests/test_reviews.py::test_the_first_sweep_after_adoption_holds_older_reviews`'s docstring still said six reviews and named `1ALL-3361 (#3703)` | Reworded to the shape, with no count. **That test is deleted by Reviewer correction ed00673f** (§9) |
| **d3-3** | §3's prose named three non-terminal states under a table that counted four | Six, each named (§3) |
| **d3-4** | "No held state is an absence" was false for the operator hold | True now, and the paragraph says which two were absences and why (§3) |
| **d3-5** | `_pr_close_adoption_boundary`'s docstring claimed the crash shape "is held once"; for a crash before the `review.returned` marker it was closed | The docstring names both passes and states which one owns that shape (MAJOR 1). **Moot: the method is deleted** (§9) |

### Two things the critique judged correct, and this round did not change

- **The ambiguity refusal is a correct fail-safe, not too-defensive.**
  The publication key was widened to five columns on purpose so two
  bases are legal; a review carries no base; the alternative is an
  irreversible unattended close of a pull request that is not this
  candidate's; and refusing costs zero GitHub calls and names both
  candidates. Its one real defect was the exit, which MAJOR 4 fixed.
- **The boundary's design was internally sound, and is deleted anyway.**
  Lost, pruned, suppressed or raced, every degradation made the next
  boundary HIGHER, i.e. held more — which is exactly why it held the
  ticket's own live case. Reviewer correction ed00673f overrules this
  paragraph: a fence that fails toward holding is the wrong fence when
  holding means eleven hand-run commands and ten untruthful `status`
  rows. See §2b and §9.

## 9. Reviewer correction ed00673f (one packet, Important)

Verdict on `218026a0`: `corrections_required`, one Important packet. The
close path itself was approved — "settlement post-commit effect,
exactly-once via `event:review.pr_closed:<review_id>`, approved PR never
closed, head fence, 5xx deferred then abandoned with a `merge-settle`
grant, 404 terminal". The packet was the **adoption boundary**, whose
evidence, decision and deletion are recorded in §2b.

### What changed

`src/hermes_orchestrator/reviews.py` only, plus its tests and these
notes. Deleted: `PR_CLOSE_ADOPTION_EVENT_ID`,
`_pr_close_adoption_boundary`, `_recorded_adoption_boundary`,
`_is_pre_adoption_close`, `_hold_unadopted_close`; the
`review.pr_close_adoption` and `review.pr_close_not_adopted` event types;
the `not_adopted` outcome and its membership of
`PR_CLOSE_UNSETTLED_OUTCOMES`; the minting calls in
`reconcile_pending_returns` and `reconcile_pending_pr_closes`; the
pre-adoption fence in `close_corrections_pull_request`; the
`not_adopted` source and `cleared_hold` payload field in `retry_pr_close`
and `held_pr_closes`. Nothing else moved: the preview, the custody
refusal, the head fence, the operator hold, the ambiguity refusal, the
administrative condition, the deferral budget, the abandoned marker and
the grant are byte-for-byte what the Reviewer approved.

**No new fence was needed for any pre-adoption shape.** The three that
were checked against the live database before deleting the boundary:
every `corrections_required` row carries a full 40-character
`reviewed_sha` (so the transport head fence cannot mis-fire on an
abbreviation), every one carries `pr_number = 0` and exactly one
`review.return_pending` event (the shape `_published_pr_numbers_in` and
the sweep's selector both assume), and none carries a
`administrative_condition:` reason or two matching `published` rows (so
neither zero-GitHub-call terminal outcome fires for a pre-existing row
and `status` cannot report one of them for an already-closed pull
request).

### Verification on a copy of the live database

A `.backup` copy of `~/.local/share/hermes-orchestrator/state.db` (never
the live file), driven through the real `reconcile_pending_pr_closes`
with a recording fake GitHub client (zero real calls; every pull request
reported closed except the ones open on GitHub at the time). **All
figures below are as of 2026-09-21**, the moment of that probe:

- **18 owed closes** across `agent-orchestration` (16), `pr2-reboot` (2)
  and `pr2` (0). First pass: **16 settled + 2 settled = all 18**; second
  pass: **0 settled and no output at all**.
- Outcomes: `already_closed` for #331, #332, #333, #334, #336, #337,
  #338, #339, #340, #342, #346; `closed` for the two pull requests open
  on GitHub (#343 INFRA-398, #347 INFRA-430), each under its own
  reviewed-sha head fence; `no_pull_request` for the five rows that
  predate INFRA-381 publication (INFRA-284, -379, -382, 1ALL-3003,
  1ALL-3283).
- **13 GitHub reads, one per resolved row. Zero `not_adopted` events,
  zero adoption events, and `held_pr_closes` returns 0 rows** after both
  passes — so `status` lists no closed pull request as a held close, and
  no per-row operator command is owed for anything that existed at
  deploy time. On the candidate the same copy produced 11 `not_adopted`
  holds and 11 `status` rows.

The row count and the read count are properties of the database; the
**`PATCH` count is not** — it is simply however many of these pull
requests are still open on GitHub at the moment the pass runs, and an
operator closing one by hand between the probe and the deploy moves it
from `closed` to `already_closed`. Both pull requests that were open at
probe time have since been closed by hand, so **as of 2026-09-22** the
same first pass is **18 rows, 13 GitHub reads, 0 comment `POST`s and 0
`PATCH`es** — on a fully hand-closed backlog the first pass is
**read-only**, and every one of the 18 rows still settles terminally on
it, which is the property that matters.

### Review contract (`docs/review-contract.md`)

For `reconcile_pending_pr_closes` / `close_corrections_pull_request`
after this change:

- **Entry point.** `ReviewService.resume_settlements` — daemon start,
  every Merger intake boundary, and `hermes-orchestrator merge-settle
  --project <key>` — which runs `reconcile_pending_returns` and then
  `reconcile_pending_pr_closes`; the verdict's own post-commit effect
  (`complete_review`/`record_verdict` →
  `return_corrections_to_lead` → `close_corrections_pull_request`); and
  `hermes-orchestrator merge-settle --project <key> --review <id>` →
  `retry_pr_close`. No helper-only path.
- **State change.** One deterministic `review.pr_closed` marker per
  settled close, id `event:review.pr_closed:<review_id>` (or
  `:<grant_number>` after an operator grant re-opens a reversible
  outcome), carrying the outcome and detail; `review.pr_close_deferred`
  per attempt (`…:<review_id>:<attempt>`) and
  `review.pr_close_abandoned` (`…:<review_id>:<grants>`) on GitHub
  failure; `review.pr_close_retry` (`…:<review_id>:<grants>`) for a
  grant. No table, no column, no migration. The GitHub calls are made
  OUTSIDE any transaction.
- **Identity checks.** The `review_id` itself; `reviews.state` re-read
  for that exact id under the marker transaction's write lock
  (`superseded` otherwise); the publication row keyed on `(project_key,
  repository, head_ref = branch, head_sha = reviewed_sha)` with two
  matches refused rather than guessed; and `expected_head_sha =
  reviewed_sha` re-read from GitHub at the transport, which skips the
  `PATCH` when the live head has moved. Never a timestamp and never
  "the row that happens to be open".
- **Retry and recovery.** Replay is a no-op: the marker is the
  exactly-once fence and a second call returns `already_settled` having
  written nothing. A crash between the verdict's commit and this effect
  is re-driven by `reconcile_pending_returns` (which also drives the
  close) and by `reconcile_pending_pr_closes`. A crash between the
  comment POST and the `PATCH` leaves the pull request open with no
  marker, so the retry closes it and re-posts the comment once — real,
  cosmetic, documented at `github.py`'s `close_pull_request`. A GitHub
  5xx or transport failure writes no marker and defers, bounded at
  `PR_CLOSE_MAX_ATTEMPTS = 5` per budget under deterministic per-attempt
  ids, then leaves the terminal `review.pr_close_abandoned` row that
  `status` projects; `merge-settle --project <key> --review <id>` grants
  a fresh budget and re-drives. A 404 is terminal `no_pull_request`.
- **Refusal behavior.** Zero GitHub writes for `custody_refused`
  (an `aggregate_pull_requests` or `ci_repair_custody` row holds that
  exact `(repository, pr_number)`), `head_moved`, `superseded`,
  `ambiguous_publication` and `administrative_condition`; zero writes of
  any kind for `held` (the issue is outside
  `CORRECTIONS_RETURN_FROM_STATES`), which keeps the close owed with a
  full budget. Each refusal that leaves a real pull request open *and
  still owns it* is a row in `held_pr_closes` with the command that
  clears it. `head_moved`, `custody_refused` and `no_pull_request` are
  the deliberate exceptions: they are **terminal** refusals that carry
  **no** clearing command, because the pull request they refused is not
  this review's to close — the live head has moved on so the pull
  request carries newer work, or a merge train's custody row holds it,
  or no published row answers this candidate's reviewed head at all. In
  each the review no longer owns that publication slot, so a command
  offering to close it anyway would be the wrong one to hand an
  operator. (Whether `no_pull_request` should nonetheless be *visible*
  when a real pull request exists at the reviewed head is a separate
  question, deferred — see the critique disposition below, F3.)
- **Cases tested.** *Normal success* —
  `::test_a_corrections_verdict_closes_the_candidate_pull_request` and
  `::test_a_review_recorded_before_this_feature_is_closed_on_first_sight`
  (the pre-existing shape, through the sweep).
  *Duplicate/replay* — `::test_the_close_is_not_repeated_on_a_replayed_return`,
  and `::test_a_pre_existing_review_whose_pull_is_closed_settles_terminally`
  (later passes print nothing and write nothing).
  *Stale input* — `::test_a_superseded_review_closes_nothing`,
  `::test_a_pull_request_whose_head_moved_is_not_closed`,
  `tests/test_github.py::test_close_pull_request_refuses_a_head_that_moved_with_zero_writes`.
  *Interrupted external action* —
  `::test_the_pending_return_replay_closes_the_publication_slot_too`
  (crash between the settlement commit and both post-commit effects),
  `::test_a_github_failure_leaves_the_close_retryable_and_names_the_command`,
  `::test_an_already_closed_pull_request_settles_the_close_as_success`.
  *Follow-on lifecycle transition* — the freed publication slot is
  asserted through `list_open_pulls` in the first test above, and every
  held state's exit is run in exactly that state
  (`::test_an_operator_hold_on_the_close_is_a_row_with_a_command`,
  `::test_an_ambiguous_refusal_is_visible_and_has_a_way_back`,
  `::test_an_administrative_condition_is_visible_and_has_a_way_back`,
  `::test_the_journaled_retry_command_clears_an_abandoned_close`).
  *Competing mutation* — SKIPPED as a two-connection test and covered by
  the single-connection compare instead: the `corrections_required`
  re-read happens under the marker transaction's write lock, so a
  concurrent verdict either commits first (this call reads `superseded`)
  or second (it writes its own intent and owes its own close). The
  window that remains — a custody designation or an operator pause
  committed in the two GitHub calls after that lock is released — is
  documented at `close_corrections_pull_request` and accepted, because
  narrowing it means holding a write lock across the mutation boundary,
  which this module never does.

### Test runs for this correction

`PYTHONPATH=src`, one process at a time, no `-n`:

| command | result |
| --- | --- |
| `pytest tests/test_reviews.py tests/test_github.py tests/test_merge.py tests/test_merger_turns.py tests/integration/test_codex_merge_acceptance.py tests/test_merge_flow.py tests/test_merge_flow_routing.py` | **858 passed, 3 failed** — `test_complete_and_refuse_append_journal_events_on_the_same_connection`, `test_issue_scoped_retry_loads_a_not_loaded_thread_before_proving_idle`, `test_prior_ci_failure_blocks_intake_with_critical_packet`, all three pre-existing |
| `pytest tests/test_cli.py -k "held_publication_slot or merge_settle or status"` | **12 passed** — including `test_status_reports_every_held_publication_slot_close`, which needed **no change**: it seeds only the `review.pr_close_abandoned` source, which this correction does not touch |
| `ruff check` on the three changed files | clean |

The three tests that asserted the hold are gone:
`test_the_first_sweep_after_adoption_holds_older_reviews` and
`test_a_verdict_recorded_after_adoption_is_still_closed_automatically`
are replaced by the two required tests above, and
`test_the_pending_return_replay_holds_a_pre_adoption_close_too` became
`test_the_pending_return_replay_closes_the_publication_slot_too`, which
asserts the property that survives the boundary: that caller closes.

### Critique (corr ed00673f) disposition

Pre-submission critique of `084dde79`
(`artifacts/agent-orchestration/infra443-critique-corr-ed00673f-084dde79.md`):
no Blockers, no Majors. One line per finding.

- **F1** (Minor, the only required fix) — *the suite never proved the
  sweep settles more than one row on one pass.* **Fixed**:
  `::test_a_review_recorded_before_this_feature_is_closed_on_first_sight`
  now stages **two** pre-existing rows (ENG-9/#14 and ENG-10/#15, each
  at its own reviewed head), asserts `reconcile_pending_pr_closes ==
  2`, both `close_calls` entries, both `#14` and `#15` in the preview,
  and `== 0` on the following pass.
- **F2** (Minor, DOC-UNTRUE) — *"every refusal that leaves a pull
  request open carries a clearing command" is untrue for `head_moved`.*
  **Fixed**, prose only: the §9 refusal bullet above and the
  `HeldPrClose` docstring now name `head_moved`, `custody_refused` and
  `no_pull_request` as terminal refusals that deliberately carry no
  clearing command, and say why.
- **F3** (Minor) — *`no_pull_request` is terminal, invisible and
  unclearable, and the head-keyed resolver can reach it while a real
  pull request exists.* **Deferred to a new issue**, out of this
  packet's bounds and unchanged by this commit (the deleted fence sat
  *after* this one). Live proof to carry over: review
  `…fable_ready-infra-382-59bbf596440c-20260918T194631` has
  `reviewed_sha = 59bbf596440c…`, which is exactly the `headRefOid` of
  PR **#305**, but `candidate_pull_requests` holds only a `pending` row
  for `feature/infra-382` at a different head, so the pass writes a
  terminal "no published pull request exists" marker. Harmless today
  only because #305 is closed. Candidate fix: fall back to
  `github.discover_pull_request(repository, branch=head_ref,
  head_sha=reviewed_sha)` — the call `pull_request_publication.py:189`
  already owns — before writing the terminal marker. 5 of 18 live rows
  take this path.
- **F4** (Minor, stale figures) — **Fixed**: §9 is date-stamped and now
  says the `PATCH` count is whatever is open at the moment of the run,
  with the 2026-09-22 re-derivation (18 rows, 13 reads, 0 closes).
- **F5** (Minor, citation) — **Fixed**: the stopgap script is cited at
  its absolute path with the line range, `~/.local/share/
  hermes-orchestrator/operator-tools/coordinator-checkin.py:63-87`.
- **F6** (Too-defensive) — *two `assert _pr_close_events(…,
  "review.pr_close_not_adopted") == []` assertions guard an event type
  that no longer exists in `src/`.* **Fixed**: both deleted; the
  neighbouring `held_pr_closes(...) == ()` assertions, which are the
  load-bearing ones, stay.
- **F7** (Note) — *`close_calls` was read as "the comment was POSTed"
  in one test and "one read, no writes, no `PATCH`" in another.*
  **Fixed**: `FakeGitHub.close_pull_request` now takes its state read
  through its own `get_pull_request`, exactly where the real client
  makes it, so `get_calls` records the read;
  `::test_a_pre_existing_review_whose_pull_is_closed_settles_terminally`
  asserts `get_calls == [(REPOSITORY, 14)]` and `close_calls` is kept
  only where a `POST` is genuinely meant.
- **F8** (Note, pre-existing) — *`PR_CLOSE_UNSETTLED_OUTCOMES` had no
  test pinning its contents, and this correction changed it from four
  members to three.* **Fixed**: one line in
  `::test_a_permanent_github_refusal_stops_after_a_bounded_budget` pins
  `frozenset({"deferred", "abandoned", "held"})`.
- **F9** (Note, pre-existing) — *the operator-hold (`held`) row writes
  nothing and stays in the selector, so it re-prints its
  `publication-slot close considering …` preview line on every pass
  until an operator lifts the hold.* **Noted, no change**: it is
  bounded by an operator action and is not touched by this correction.
  If it becomes noisy, print the hold line once per process rather than
  per pass.
- **F10** (Operator decision) — *after this merges, Harness and
  `coordinator-checkin.py` step 6 both close the same pull requests;
  they converge safely (whoever is second reads `state != "open"` and
  returns `already_closed` with zero writes), but only Harness applies
  the reviewed-sha head fence.* **Operator's call. Recommendation:
  retire step 6 of the stopgap script once this merges**, leaving the
  head-fenced Harness path as the single mechanism. Not a change to
  this candidate.
