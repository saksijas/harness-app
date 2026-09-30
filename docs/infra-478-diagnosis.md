# INFRA-478 diagnosis: merge PUT classification and the `attempted` fence

Base: `origin/main` f0b77c86 (the live runtime's own sha,
`~/.local/share/hermes-orchestrator/runtimes/f0b77c86...`).

## Verdict on the premise

**Partly delivered already, and the incident's mechanism no longer exists.**

The 2026-09-22 15:27Z incident (pr2 1ALL-3538, PR #3724, 404 on the merge
PUT) ran on a runtime OLDER than INFRA-403 (merged 15:52Z, feb8f195). Its
journal shows the old message `merge ownership is ambiguous: reconciliation
required: a prior attempt crossed the mutation boundary with an unknown
outcome` -- a string that no longer exists anywhere in `src/`. That runtime
turned every `attempted` row into `MergeAmbiguous` -> review
`reconciliation_required`, settlement `failed`, for ever.

On current main:

* An `attempted` row is never a permanent fence. It is held for its lease
  (`MERGE_OUTCOME_WAIT_SECONDS` = 360 s); after that the settle path re-reads
  the pull request and converges: merged at the bound head -> the effect
  completes from the observed merge; open and unmerged -> the head-guarded PUT
  is retried (`MergeEffectJournal._claim_existing` reclaims an expired
  `attempted` row); closed or head moved -> the row is discarded and the review
  ends `stale`.
* The agent-runnable exit for the ambiguous case already exists:
  `hermes merge-reconcile --resolve` (`ReviewService.resolve_unknown_merge`)
  reads GitHub first and converges either way, and reopens the legacy
  `reconciliation_required`/`failed` park -- exactly the Coordinator's hand
  repair (tests: `test_merge_resolve.py::test_open_unmerged_reopens_the_review_and_merge_settle_merges`,
  `::test_merge_settle_itself_clears_a_legacy_park_and_retries`). The daemon's
  `resume_pending_merges` does the same every tick without anyone. A separate
  `--release-attempted` would duplicate it; it is not added.

**What is still wrong** (the part of the ticket that holds):

1. **404 and 401 are an unbounded retry loop.** They are not in the
   "permanent" set, so a 404 is `MergeOutcomePending`: one live merge PUT per
   lease, for ever, with the review `approved` and no durable record of why.
   That is the exact 3538 shape (operator demoted to pull-only: reads 200,
   merge PUT 404) and it is a retry without any human/agent decision.
2. **403 / 422 / 405 end in a dead end.** They cost a second PUT
   (`claim.reclaimed`), then the review goes `blocked` and the settlement
   `failed`. `merge-settle --review` then just replays that failure; the only
   way out is a fresh verdict, i.e. a resubmitted candidate and a re-review of
   the identical head. Acceptance says: fix the cause, rerun `merge-settle`,
   no hand edit.

## Every place the merge PUT's answer is interpreted

| Where | What it does |
|---|---|
| `src/hermes_orchestrator/github.py:2489` `GitHubClient.merge` | sends `PUT /repos/{r}/pulls/{n}/merge` after `mark_attempted` (row `attempted`, lease 360 s) |
| `github.py:2494` | transport exception -> `MergeOutcomePending`; row stays `attempted` under lease |
| `github.py:2501` | 409 -> `release` (row `pending`) + `MergeRaceLost` (a `MergeBlocked`) |
| `github.py:2505` -> `_classify_refused_merge` `github.py:2544` | every other non-200 |
| `github.py:2600` | 405/422 message "already in progress" / "Base branch was modified" -> wait |
| `github.py:2624-2638` | 403/405/422 not a rate limit AND the re-read shows open+unmerged at the head AND (`claim.reclaimed` OR a 405 with a message) -> `release` + `MergeBlocked` |
| `github.py:2639` | everything else (400, 401, 404, 429, 5xx, rate-limit 403, the FIRST 403/422/messageless 405) -> `MergeOutcomePending`, row `attempted` |
| `github.py:2523` | 200 with `merged: false` -> `release` + plain `GitHubError` (a wait) |
| `github.py:2534` | malformed 200 -> `MergeOutcomePending` |
| `src/hermes_orchestrator/gh_merge_transport.py:175-184` | the `gh` CLI transport maps its exit into the same statuses: moved head -> 409, `HTTP <n>` printed -> n (409 -> 405), words without a status -> 405 + message, no words -> 405 `{}` |
| `src/hermes_orchestrator/merge.py:268` `IntegrationMerge.merge_approved` | only `MergeAmbiguous` (discovery ambiguity) -> `ReconciliationRequired`; all else propagates |
| `src/hermes_orchestrator/reviews.py:8594` `_drive_merge` | `MergeOutcomePending` -> `deferred merge_outcome_pending`, settlement back to `recorded` |
| `reviews.py:8603` | `MergeBlocked` -> review `blocked`, settlement `failed` (`reviews.py:6977`), wake released |
| `reviews.py:6912` `merge_approved` | any other `GitHubError` -> settlement released, `deferred` wait |
| `reviews.py:10776` aggregate `land` (INFRA-445/479) | `MergeBlocked` -> intent superseded, `AggregateLandRefused(merge_blocked)`; rerun `aggregate-pr land` re-claims the `pending` row |
| `reviews.py:10792` aggregate `land` | any other `GitHubError` -> `merge_outcome_unknown`, rerun converges |

## Per status today (httpx transport, pull request re-read open+unmerged)

| Status | Effect row | Review / settlement | Clearing |
|---|---|---|---|
| 200 merged | `completed` | merged / settled | -- |
| 409 | `pending` | `blocked` / `failed` | new head (genuinely stale) |
| 400, 401, 404 | `attempted`, re-PUT every lease | `approved` / `recorded` | none needed, none possible: loops until the cause clears |
| 403, 422 (not rate limit / in progress) | `attempted`, then `pending` on the 2nd PUT | `approved`, then `blocked` / `failed` | a fresh verdict only |
| 405 with message | `pending` on the 1st PUT | `blocked` / `failed` | a fresh verdict only |
| 405 no message (gh gave no words) | as 403 | as 403 | a fresh verdict only |
| 429, rate-limit 403, 5xx, timeout | `attempted`, re-PUT every lease; converges when GitHub shows the merge | `approved` / `recorded` | automatic; `merge-reconcile --resolve` by hand |

## Live state (read-only `.backup` of `~/.local/share/hermes-orchestrator/state.db`)

* `github_merge_effects`: 177 rows, **all `completed`; zero non-terminal.**
* `merge_settlements`: 181 `settled`, zero `failed`. `reviews`: zero
  `blocked`, zero `reconciliation_required`.
* Historical classifications (from `events`): 4 `review.reconciliation_required`
  / `settlement.failed`, all with the legacy pre-INFRA-403 "a prior attempt
  crossed the mutation boundary" reason (INFRA-349 09-15, INFRA-388 09-20,
  INFRA-406 09-21, 1ALL-3538 09-22). All four are now `completed` / `settled`
  (3538 by the Coordinator's hand repair). Plus 4 `settlement.failed`
  "pull request no longer matches the approved candidate" (stale, correct).
  No `blocked` review from a 403/405/422 has occurred yet.

## Smallest fix

1. `github.py` `_classify_refused_merge`: a DEFINITIVE refusal is 400, 401,
   403, 404, 405, 422 that is not a rate limit and not "in progress", with the
   pull request re-read open and unmerged at the bound head. It releases the
   row to `pending` (existing `release`) and raises a new `MergeRefused`
   (a `MergeBlocked` subclass carrying `status`) on the FIRST attempt -- the
   `claim.reclaimed` two-PUT rule is deleted, except for the one genuinely
   wordless answer (`gh` giving a 405 with no message). 429/5xx/timeout/
   unreadable re-read stay the `attempted` wait.
2. `reviews.py` `_drive_merge`: `MergeRefused` parks the review `blocked`
   with reason `merge_refused:<status>: <GitHub's message>; fix the cause,
   then run hermes merge-settle --project P --review R`. Nothing automatic
   retries it (`resume_settlements` skips `failed`; `resume_pending_merges`
   selects only `attempted`).
3. `merge-settle --review R` (the existing command) clears exactly that park:
   one transaction reopens review `blocked` -> `approved` and settlement
   `failed` -> `recorded` (`reopen_failed_in`), then the ordinary drive
   merges. No new table, no migration, no new command.
4. The aggregate `land` path already turns a `MergeBlocked` into
   `merge_blocked` with a rerunnable `land`; `MergeRefused` inherits that,
   now on the first 4xx.
