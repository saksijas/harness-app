# 055 Review conversation on GitHub between the crew members of a task

**Date:** 2026-11-03. **Roadmap:** 055. **Operator:** *"i wanna be go back n forth on reviews on gh between crew member on the task"*, and "don't wait on me". **Base:** `spend/s1` (#171, migration 38). **Migration:** 39. **Flag:** `review.github_conversation`, default **false**.

## Problem

A composed task's review agent gives its verdict with the `verdict` tool (approve, changes or escalate, plus text). It lands in the task's notebook and nowhere else. The builder fixes it in a new turn inside Core, and the PR on GitHub shows none of the back-and-forth. The parts exist but are not joined: the PR watcher reads comments, the builder's gh may comment on its own PR, CC9 re-reviews deltas (off), and crew's `finding #n` / `delta #n at <sha>` grammar gates `crew merge`.

## Identity (operator, 2026-11-03): comments now, a GitHub App later

Every PR is opened by the operator's `gh` login, and GitHub blocks Approve and Request changes on your own PR. So Core posts the reviewer's verdict with that login as a **COMMENT review**. The review has one inline comment per finding and ends with `verdict: approve at <sha>` or `verdict: changes at <sha>`. Core and crew read that line as the verdict. 036's GitHub App later gives the reviewer its own identity.

## Decisions

**D1. Which reviews.** Only composed tasks' review agents (`compose/agents.py`). Deliver's M4 verdict (`VerdictOut`) is retired with Deliver (031 Task 14), so there is nothing to post from it. The PR is the task's bottom PR (`composed_tasks.pr_number`). A verdict on a task with no PR yet stays notebook-only, with a Core line saying so. Stacks of more than one PR are not conversed (the bottom PR only); this is recorded as a limit.

**D2. The verdict tool carries findings.** The compose `verdict` tool gets optional keys. Existing calls are unchanged: a body without the keys is exactly `{kind, text}`.
- `findings`: up to 20 items `{severity: Critical|Important|Minor, path?, line?, text}`. `path` is relative, `line` ≥ 1 and needs a path. Text is at most 1000 characters.
- `accept`: finding numbers whose delta the reviewer accepts.
- `followups`: `{n, text}` for answers it does not accept.

`pair_body` checks the shapes. With the flag off, Core ignores the keys.

**D3. Core posts, never the agent, once per (PR, reviewed SHA).** Migration 39 adds three tables:
- `gh_review_rounds`: one row per posted verdict, `UNIQUE(slug, number, reviewed_sha)`;
- `gh_review_findings`: one row per finding, keyed by `(slug, number, n)`;
- `gh_review_seen`: the GitHub items already read.

The reviewed SHA is the reviewer's checkout commit (`compose_agents.checkout_ref`) on round 1, and the head Core asked it to recheck after that. A second verdict at the same SHA posts nothing and returns "already posted at <sha7>". The post is `gh api -X POST repos/<slug>/pulls/<n>/reviews --input <file>` with `event: COMMENT`, `commit_id`, the body, and one `comments[]` entry per finding that has a path and line (`side: RIGHT`). A timeout or an unreadable reply is reconciled by reading the PR's reviews for the body's marker. Core never posts twice blindly. A failure is a Core line, and no round row is written, so the next verdict can try again.

**D4. The body.** The plain summary (the verdict's text, cut to 2000 characters) comes first. Then one line per open finding, `finding #n · severity · path:line — text` (`general` when there is no line), so crew's `FINDING` regex (line start, review bodies) sees every one. Then one line per delta accepted this round, `delta #n at <sha7> accepted`, which crew's `DELTA` regex sees. The last line is `verdict: approve at <sha>` or `verdict: changes at <sha>` (`escalate` posts as `changes`). A hidden marker, `<!-- switchboard:review sha=<sha> round=<r> -->`, closes it. Each inline comment is `finding #n · severity · path:line — text` with `<!-- switchboard:finding n=<n> -->`. Numbers are per PR and never reused.

**D5. Who wrote what.** Every writer is the same login, so the author never tells them apart. Core's own posts carry a `switchboard:` marker. A builder's answer starts with `delta #n at <sha>` or `disagree #n`. Anything else on the PR, after Core's first post, is **the operator's**, and it counts as a finding (D9). Items that were on the PR before the first post are marked seen at that post (a baseline).

**D6. The builder is woken with the open findings.** After a `changes` post, Core messages the task's newest live build agent (`agents.message`, queued). For each open finding the note gives the text and the exact reply command, then this rule: fix it, commit, then reply in the finding's thread with `gh api -X POST repos/<slug>/pulls/<n>/comments/<id>/replies -f body='delta #n at <sha>: what changed'`, or with `disagree #n: why`. A finding without a thread is answered with `gh pr comment <n> --body '…'`. The Pair guard, which a composed builder runs under, now allows that one replies POST on the task's own PR only, with only a `body` field (`runtimes/pair_guard.py`). With no live builder, Core writes a Core line and wakes the orchestrator (`compose_waker.invariant`).

**D7. The same reviewer rechecks only the deltas (CC9's rule, on for this flow).** Core runs a conversation pass on three triggers: the builder goes idle, a composed push, and a PR-watcher pass of a watched PR. The pass reads the PR's items with the watcher's own allowlisted reads (`gh_reads.pr_items`) and records answers and operator comments. A round waiting on the builder moves to recheck once every open finding has an answer and either the PR head has moved past the reviewed SHA or every answer is a disagreement. Core then messages **the same review agent** with the range `git diff <reviewed>..<head>` (both commits are in the shared clone), each finding and its answer, and how to answer. It does not spawn a fresh stack review, as `pr_watch.delta_enabled` would. The reviewer ended (030 rotation, 050 stop)? Core respawns it (`agents.respawn`, the same capability, runtime and brief) with `checkout_ref` set to the head, then sends the recheck. If the respawn is refused, Core writes a Core line and wakes the orchestrator. One recheck per (round, head).

**D8. The recheck verdict.** Core acts on the recheck verdict as follows:
- **Accepted:** Core resolves the finding's thread (GraphQL `resolveReviewThread`, the thread found by its first comment's id) and marks the finding `accepted`.
- **Follow-up:** Core replies in the thread (or with an issue comment) with the reviewer's text, and the finding is open again.
- **New findings:** they get new numbers.
- **Approve:** accepts every finding still open.

Core then posts the new verdict review at the rechecked head (D3, D4).

**D9. The operator's comments are findings.** The operator can write in three places:
- **A reply in a finding's thread:** that finding opens again, with the operator's words added.
- **A new inline comment:** it becomes a finding, `source = operator`, with its path and line.
- **An issue comment, or a review with a body:** it becomes a general finding.

When a builder is live, Core sends it the new findings. When not (the task finished), Core posts one issue comment, `finding #n · operator · …`, so crew's merge check sees it, and writes a Core line.

**D10. The round cap.** `review.github_rounds`, default 3, range 1 to 5, is also registered as a 054 knob [1..5]. It is the number of `changes` verdicts the builder is asked to fix. When a further `changes` verdict comes, Core still posts it, but it does not wake the builder. The open threads go to the operator as **one** question (`questions.raise_ask_tx`), listing the open finding numbers and links. The options are "Fix it on GitHub myself", "Merge with the open threads" and "Stop the task", and the answer goes to the orchestrator as any ask does. When a question is already open, Core writes a Core line instead.

**D11. The finish waits.** With the flag on, `finish(pr)` is refused while the PR has open findings or a recheck pending ("N review findings are open on PR #n: …"), unless the round is capped (the operator owns it then).

**D12. crew: never ready for the captain with unanswered findings.** With the flag on, `open_pr` still runs `crew ready` (the PR counts toward its lane), but it skips `crew captain check --enqueue`. Core enqueues the PR for the captain only when it posts `verdict: approve at <head>` and no finding is open. `crew merge` keeps its own check, so every `finding #n` line in a review body needs a `delta #n at <sha>`, and Core writes that line only for accepted deltas. crew's "approval at head" check still wants an `APPROVED` review, which this login cannot give. That waits for 036's GitHub App, or for a crew change that reads the verdict line (crew repo, not this PR).

**D13. The flag off changes nothing.** With `review.github_conversation: false`, the conversation pass returns at once, the verdict tool's extra keys are ignored, `crew ready` enqueues as before, `finish` does not wait, and no gh write is made. The E2E world checks that the gh fake saw no review write.

## Not in scope

The GitHub App identity (036), crew reading the verdict line, stacks beyond the bottom PR, a dashboard view of the conversation (the PR on GitHub is the view), and Deliver's M4 reviewers.

## Tests

The fake gh learns review POSTs, replies, `reviewThreads`, and resolve. Every test uses it and the fake runtimes, never real GitHub. There are unit tests per module and one E2E world (`tests/e2e/test_review_conversation_world.py`) on `ComposeWorld`:
1. two findings are posted inline;
2. the builder replies with two deltas;
3. the reviewer resolves one thread and follows up on the other;
4. after a second delta, approve at the new head (the captain enqueue comes then);
5. re-posting at the same SHA posts nothing;
6. the round cap reached gives one operator question;
7. an operator comment becomes a finding;
8. with the flag off, nothing changes.
