# 071 Merge lane, and the rest of 002a

**Date:** 2026-11-10. **Roadmap:** [071](../followups/README.md#071--merge-lane-one-merge-press-then-core-carries-it-in), [002a](../followups/README.md#002a--pr-reviewer-bot-reviewer-fix-and-auto-merge). **Base:** `main` at `053b1dec` (CC4 #209 and 035 #203 in). **Operator:** no approval round. **Migration:** 45.

## Problem

Switchboard never merges. When a task's PR has been reviewed and the operator wants it in, they leave for GitHub and see it through themselves: merge main in when the branch is behind, wait for the checks, pick the merge method the repo allows, and come back when GitHub is slow. Nothing tells them when a PR they meant to merge is stuck.

The Harness merged on its own and learned the hard way ([merge with unknown outcome](../reference/harness/docs/merge-and-ci/merge-unknown-outcome.md)). A client timeout killed three of three merge calls that GitHub then finished, so a merge that had landed looked like a failure. Its fix: record `attempted` before the call, treat a result it cannot classify as a bounded wait, reconcile from GitHub, and never retry blind.

## Rules this keeps

- **Agents never merge.** The lane has no tool, no worker path and no orchestrator path. `gh_guard` and `pair_guard` still refuse `gh pr merge` and the merge `PUT` from every agent. Only the operator's press starts a merge.
- **The press is the operator's merge.** One press binds one head. Core carries out that press, and only that press. It never merges a head the operator did not press. The one exception is a head Core made from the pressed head by merging main in (D4).
- **Never bypass a rule.** No admin merge, no `--admin`, no bypass. GitHub's answer is final: Core waits on it, or stops on it.

## Decisions

**D1. Setting.** `pr_watch.merge_lane: bool = true` shows the Merge button. Nothing merges without a press. `pr_watch.merge_blocked_minutes = 10` sets when a press still not merged shows "Merge blocked". `pr_watch.merge_lease_minutes = 6` sets how long one merge call owns its attempt (Harness's six minutes: longer than the 60 s call plus the time GitHub keeps answering "already in progress"). With the lane switched off, a live press is not driven. It waits, unchanged, until the lane is on again, or until the operator cancels it.

**D2. What can be pressed** (`prwatch/merge_lane.press`, one check for every surface). The watch is live, and its last poll read the PR `OPEN`. It belongs to a Switchboard task whose composed row finished `pr`: the task passed its review gate and the orchestrator published it. That existing signal is used, and no second "reviewed" flag is added. A manual watch has no task, so it is refused: "Only a Switchboard task's reviewed PR can be merged from here; merge it on GitHub." The press carries the head the operator saw (`head_sha`). It must equal the watch's `head_sha`, or the press is refused with the existing `head_moved` text. With the lane off, the press is refused: "The merge lane is off (pr_watch.merge_lane)." Every refusal writes nothing.

**D3. The request** (migration 45, `merge_requests`). Columns: `id`, `watch_id`, `task_id`, `slug`, `number`, `decided_head` (pressed), `head` (the head the lane is bound to now), `state`, `reason`, `detail`, `method`, `attempts`, `refusals`, `updated_from`, `lease_until`, `merge_sha`, `requested_at`, `requested_by`, `via`, `updated_at`, `ended_at`. A partial unique index allows at most one live request per watch (`state IN ('waiting','updating','attempted','queued')`). The press runs in one transaction. Inside it: the watch is re-read (live, open, its head, its task), then the live request is looked up. The same head returns the existing request (`exact`, nothing written). Another head is refused: "A merge of this PR is already under way; cancel it first." Otherwise one row and one event `merge_lane.pressed` are written.

**D4. The drive** (`merge_lane.drive_due`, from the `pr_watch` job every 60 s, after the watches' pass). Requests are driven one at a time under one lock. A press is first driven at the job's next pass, within a minute. Every read comes first. A failed read (`ReadError`) or a rate limit writes only `reason = github`, plus a fixed detail when the detail changed. One pass:

1. `pr view --json number,state,headRefOid,baseRefName,isDraft,mergeStateStatus,reviewDecision` (a new allowlisted field set).
2. `MERGED` → `merged`, with the merge commit (`pr_merge_sha`). `CLOSED` → `stopped`, `closed`.
3. A head that differs from `head`. It is adopted only when the request is `updating`, the new head has exactly two parents, and its first parent is `updated_from`. That commit is the merge of main that Core itself asked for (`update-branch`). The event is `merge_lane.carried`, and the press carries over. Any other move (`attempted` included) → `stopped`, `head_moved`: "The PR's branch moved after your Merge; press Merge again for the new head." New code is never merged on an old press.
4. `attempted`: inside the lease, wait (`reason github`, "GitHub is finishing the merge"). Past the lease, the PR is still open at `head`, so the same head-guarded merge is sent again: at most one call per lease.
5. `queued`: wait. The merge queue lands it, and step 2 records it.
6. Draft → wait, `review`. `mergeStateStatus`:
   - `BEHIND`: `PUT repos/<slug>/pulls/<n>/update-branch -f expected_head_sha=<head>` (GitHub merges main into the branch, head-guarded) → `updating`, `updated_from = head`. Sent once per lease. A 422 (a conflict, or not behind any more) → wait, `behind`.
   - `DIRTY` → wait, `behind` ("conflicts with main: resolve it on the branch").
   - `BLOCKED` → wait, `review` when `reviewDecision` is `REVIEW_REQUIRED` or `CHANGES_REQUESTED`, else `checks`.
   - `UNKNOWN` → wait, `github`.
   - `CLEAN`, `HAS_HOOKS`, `UNSTABLE`: the required checks are read (`pr checks --required`, `classify_checks`). Pending or failed → wait, `checks`. Passed or none → merge (step 7). A cancelled run is pending, never failed (Harness 249).
7. Merge. When the base branch's rules (`github_pr.branch_rules`) hold a `merge_queue` rule, Core enqueues: `gh pr merge <n> --repo <slug> --match-head-commit <head>`, with no method, because the queue sets it → `queued`. Otherwise the method is the first of `squash`, `merge`, `rebase` that both the repo allows (`api repos/<slug>`, `allow_*_merge`) and any ruleset `pull_request` rule's `allowed_merge_methods` allow. When none is allowed → `stopped`, `refused` ("no merge method is allowed"). Before the call, in one transaction: `attempted`, `attempts + 1`, `lease_until`, `method`, and the event `merge_lane.attempted`. Then the call: `api -X PUT repos/<slug>/pulls/<n>/merge -f sha=<head> -f merge_method=<m>`, with a 60 s timeout.

**D5. The merge's outcome** (`classify_merge`, pure; the Harness table):

| gh's answer | kind | what happens |
| --- | --- | --- |
| exit 0 | sent | stays `attempted`; the next read records `merged` |
| timeout, 5xx, 429, a rate-limit 403, a 409, "already in progress", "Base branch was modified", any status not named here, no status at all | wait | stays `attempted` until the lease ends; never failed, never blind |
| 405 (not "in progress") | refused | the PR is re-read once. Merged → `merged`. Open at `head` → `stopped`, `refused`, detail "GitHub refused the merge (HTTP 405)". One call in total |
| 403 (not a rate limit), 422 | refused, bounded | the first one: stays `attempted` with `refusals = 1`, and is sent again after the lease. The second at the same head → `stopped`, `refused`. Two calls in total |

No stderr reaches a row, an event or the operator. Only the kind and the status number are kept.

**D6. "Merge blocked".** A live request older than `merge_blocked_minutes` is shown as `⚠ Merge blocked · <checks | review | behind | GitHub>`, from its `reason`. The first time it is seen so, one notice `merge_blocked:<request id>` (the "needs the operator" kind) says the same in plain words. A `stopped` request shows `Merge stopped: <detail>` and is notified once (`merge_stopped:<id>`). The press is never silent.

**D7. Cancel.** `POST /pr-watches/{id}/merge/cancel` sets the live request `stopped`, `cancelled`. It is refused while `attempted` or `queued`: "The merge was already sent to GitHub; it can't be called back from here." A refusal writes nothing.

**D8. Surfaces.** API: `POST /api/pr-watches/{id}/merge {head_sha}` (201 new, 200 the same press, 409 refused) and `.../merge/cancel`. `PrWatchOut` and the task card's `PrWatchLineOut` gain `head_sha`, `merge_allowed` and `merge {id, state, blocked, reason, detail, cancellable}`. `PrRow` shows Merge, then "Merging…", "⚠ Merge blocked · …" or "Merge stopped: …", and Cancel. The text is Core's fixed phrases; React escapes it.

**D9. Recovery.** All state is the row. After a restart, an `attempted` row inside its lease waits, and past it is reconciled from GitHub first (step 2 before step 4). A merge that landed during the restart is recorded with no second call. Nothing is held in memory.

**D10. Reviewer-fix: the rule it keeps.** The orchestrator chose (2026-11-10) to build it with the reviewer still read-only. The reviewer never writes: its verdict carries a diff. Core never writes in a task worktree (M4S `WORKTREE_WRITERS`). So the orchestrator's "Core commits it in the build agent's worktree" is kept in effect, not in letter: Core builds the commit on the repo side, and the idle build agent takes it in its own worktree with `git merge --ff-only`. The fix is a separate, labelled commit on top of the reviewed head. A fresh review covers it like any other new head.

**D11. Reviewer-fix, step by step** (`compose/reviewer_fix.py`, behind `review.reviewer_fix`, default **false** until 008 judges it, like CC4):
1. **The key.** A review agent's `changes` verdict may carry `fix {patch, note, findings}`: a unified diff (at most 20,000 characters), a one-line note (at most 200), and the numbers of the verdict's own `findings` it fixes (mechanical ones only). `worker_tools.review_keys` checks the shape. A bad shape is refused by the tool, and nothing is written.
2. **When.** After the verdict is recorded (its notebook line, 029, CC4, 070 and 055 are unchanged), and only for a verdict Core recorded, never a pass Core bounced.
3. **The bounds** (Harness's, as code). The diff only modifies existing files: no new, deleted, renamed or binary file and no mode change. It touches at most 3 files and at most 50 changed lines (`+` and `-` lines). Every path is plain, is in the reviewed change (`base...head`, CC4's `changed_paths`), and is not agent config (`gitops.agent_config_paths`).
4. **The target.** The task's build agent whose worktree HEAD is the reviewed commit (`checkout_ref`), and which is idle. With none, or more than one, the fix is not applied.
5. **The commit.** It is built on the repo side, never in the worktree. A temporary index runs `read-tree <head>`, `apply --cached --check`, `apply --cached`, `write-tree`, then `commit-tree -p <head>`. The author is `Switchboard reviewer-fix`. The message is `reviewer-fix: <finding numbers>`, the note as its body, with the trailers `Reviewer-Fix: <review agent id>` and `Reviewed-Head: <head>`. The keep-ref `refs/switchboard/reviewer-fix/<review agent id>` (repo-side `update-ref`, created only when absent) keeps the commit from being collected.
6. **The record.** One transaction: the event `compose.reviewer_fix {agent, build_agent, head, commit, files, lines, findings}` and the Core notebook line `<review id> reviewer-fix: commit <sha12> for <build id> (<n> files, <m> lines): <build id> fast-forwards to it (git merge --ff-only <sha>) and pushes; a fresh review checks only the fix (<head12>..<sha12>)`. The orchestrator hands that to the build agent, which fast-forwards its own worktree and pushes. The next review re-checks only the fix.
7. **A refusal** (a fix on an `approve`, a bound broken, no single idle target, a patch that does not apply) builds no commit, no ref and no event. One Core line, `<review id> reviewer-fix not applied (<why>): findings <n> go to the builder as ordinary findings (<note>)`, hands the fix to the builder as an ordinary finding, and the tool's answer tells the reviewer why. With the setting off, nothing is written: the verdict is as before 002a.

What this does not do: Core never publishes the fix, never counts it as reviewed, and never applies it to a build agent that is running.

## Not changed

The PR watcher's pass, its notices and its stop on merged. `merge_next` and `restack` still run from the watcher's merged pass. Agents' guards. The review gate (CC4, 070).

## Limits and follow-ups

- **071b:** Telegram's Merge button and a `switchboard pr merge` CLI. The dashboard is the one surface now.
- A queued PR that the queue drops (failed checks in the queue) stays `queued` until the operator cancels or 10 minutes show it blocked. Reading `isInMergeQueue` waits for a live check of gh's field.
- A merge of main that someone else pushed is not carried over (D4.3): press again.
- Reviewer-fix's target must be idle, and its HEAD must be the reviewed commit. A fix for a build agent that has moved on is not applied, and the reviewer's findings go to the builder as before.
