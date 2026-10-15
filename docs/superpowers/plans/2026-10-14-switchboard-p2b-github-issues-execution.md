# Switchboard Phase 2b (GitHub Issues intake): execution record

Companion to the [Phase 2b plan](2026-10-14-switchboard-p2b-github-issues.md) and the [roadmap](../followups/README.md). The plan says what was intended. This record says what was built, how the build ran, what the reviews and gates found, and what is still open. Where the plan and the code differ, this record describes the code.

Phase 2b is follow-up 010: a labelled GitHub issue assigned to the operator becomes a delivery, the same way a Linear issue does (M4L). Switchboard checks who added the label, gives the agents the issue only as fenced, cleaned, untrusted text, posts its comments back exactly once, and closes the issue only through its own `Closes #N` line in the PR. It ships as one PR from `switchboard-p2b`, cut from `main` at `cd6f852` and stacked on Phase 2e (PR #61), because its dashboard task is built on 2e's components.

## What was built

| Task | What | Size | Notes |
| --- | --- | --- | --- |
| 1 | Migration 17 (`gh_issues` and friends, `tasks.github_issue`), `GitHubIssuesSettings`, per-repo `github_issues: true`, the intake seams, `IssuesWorld` | M | A per-repo flag needs the repo's `github` slug; the global switch needs `gh_config_dir` |
| 2 | `github_issues/api.py`: issue, comment and label-event reads on Phase 2a's `gh` reader, the one comment POST, fake_gh `issues` state | M | A POST that fails in a way that may have landed is "uncertain", never "failed" |
| 3 | `github_issues/brief.py`: the fenced brief, hidden-comment removal, size caps, `owner/repo#N` parsing, label provenance | M | Pure code, table-tested |
| 4 | `github_issues/writeback.py`: which comments a delivery owes, and their text | S | The text is rendered at send time (R2) |
| 5 | Closing words: `Closes #N` (or `Refs #N`) in the PR body, and the `github_refs` freeze for every delivery | M | No commit message may close any issue, the delivery's own included (R9); over 1,000 commits is refused (R10) |
| 6 | `github_issues/intake.py` and `records.py`: the poller and the intake states | L | Truncated windows advance page by page (R14); a junk read is an outage, never a detach (R15) |
| 7 | `github_issues/outbox.py`: exactly-once comments | M | A hidden marker, a reconcile read before any retry, a compare-and-set on each attempt |
| 8 | Wiring: the `github_issues` job, the intake source, the `deliver_github_issue` orchestrator tool, the snapshot, `doctor`, the CLI | M | In a non-user wake the tool refuses and creates nothing (R17) |
| 9 | API: `/api/github-issues` (status, issues, Start, manual pick, poll now, retry) | S | |
| 10 | Dashboard: the Settings card, Home's "From GitHub" rows, the New task pick, the task badge, `e2e:p2b` | L | Built on 2e's components (R13, X5); Home's Needs you count includes intake rows (R26, R27) |
| 11 | Resilience and secrecy scenarios, and the live checklist `tests/live/test_p2b_live.py` | M | A lost answer plus a restart still posts once |
| 12 | Docs: HOW-IT-WORKS §4b, the README, the roadmap, follow-ups 022 and 023 | S | |

## Method

- **Subagents.** Implementers ran on Sonnet, with Opus for Task 6. Each task had its own review: Opus for Tasks 5, 6 and 7, Sonnet for most of the rest, Haiku for the docs task. One final whole-branch review ran on Opus.
- **Parallel worktrees.** Each task had its own `p2b-tN` branch, cut from `switchboard-p2b`, with fenced edits (`# P2b Task n`) to shared files.
- **Waves.** A: 1 · B: 2, 3, 4, 5 · C: 6, 7 · D: 8 · E: 9, 11 · F: 10 · G: 12 (R3). Each task started as soon as its own dependencies had merged.
- **Phase 2e first for the UI.** Task 10 waited for Phase 2e's Tasks 1 to 5 and was built on its components, after `switchboard-p2e` was merged into this branch (R13, X5). The 2e PR lands on `main` first; 2b is stacked on it.
- **Gate.** The controller ran the full suite in 8 groups (`tests/live` excluded), plus ruff, tsc, vitest and the browser E2E projects.

## Gates

| Gate | Result |
| --- | --- |
| Wave B | 5 failed: four migration tests compared whole `tasks` rows and one inserted a task into a pre-17 schema, both broken by Task 1's new `github_issue` column. Fixed by a conditional insert and new expectations (R12) |
| Merge of `switchboard-p2e` (X5) | 205 p2b, p2e and openapi tests passed; ruff and tsc clean |
| Phase gate (all tasks) | Full pytest: 7,304 passed, 1 failed. The failure was `test_m4r_long_command`, a CPU-timing test that is a load flake: it passed 2 of 2 times alone and does not touch 2b code. Ruff, tsc and vitest (994) green. Every browser E2E project green (p2e, p2b, m4, m4l, m4b, m4r, m5, rp, p1, p2) after m2b's selector `region "GitHub"`, which also matched the new "GitHub issues" region, was made exact. The p2b scenarios ran 5 times, all green |
| Final fixes | 89 p2b and closing-words tests green, ruff clean |
| Re-merge of the 2e tip (with Phase 3) | Ruff clean; imports load; `test_openapi`, the Phase 3 eval-instance E2E and `test_p2b_api` (136) pass; tsc clean. The full suite runs once on the final stacked branch (5a), at the operator's request |

## What the reviews found

The task reviews caught a real problem in 9 of the 12 tasks:

- **Task 2:** a comment POST that failed with a 5xx or a transport error was reported as certainly not posted, so a retry could post it twice. The first fix then made definite 4xx answers uncertain too; the second round got both right.
- **Task 4:** an agent could plant Switchboard's own comment marker in its text, and a "stopped" comment could follow a plan comment that had failed or been skipped.
- **Task 5:** the plan let a commit message close the delivery's own issue, which would close it even through a `Refs` draft. And a branch over the 1,000-message cap silently passed its older commits (R9, R10).
- **Task 6** (5 Important): a relabelled issue was lost after a failed read; a junk or not-found single read closed waiting rows forever; more than 4 pages stalled the poller for every repo; draft retries stopped at 200; the label-event choice was written twice. The second round also found that a later auth pause would be silent.
- **Task 7:** a retry could POST without first looking for the comment; the attempt counter did not pin the state it saw, so two instances could both post; one target's 4xx stopped all write-back; and an outage counted against each comment instead of pausing.
- **Task 8:** in server mode, `doctor` and the CLI ran `gh` as the invoking user, not the daemon's user, and a non-user wake refused where the plan said draft (R17 kept the refusal).
- **Task 10:** the server sent two different event subjects for issue rows and comment ops, so the live refresh missed one; unified on `gh_issue`, like Linear.
- **Task 11:** nothing proved the exactly-once claim for a POST that lands and then times out, followed by a restart. A scenario now does.
- **Task 12:** the docs claimed agents write the issue's title; in fact the orchestrator and Telegram see only a label, and the dashboard shows the cleaned title.

**The final review** (Opus) found 0 Critical and 3 Important code issues, all fixed in one round and re-reviewed with nothing left open:

- **Important:** the brief had no GitHub layout, so the issue body and every comment were credited to "Orchestrator" and the authors were lost.
- **Important:** Telegram's `/inbox` printed the task's raw title (the issue's own title) instead of the agent-safe label. This also leaked Linear titles before 2b.
- **Important:** the closing-words check missed `Fixes:#7`. It now fails closed on it.

After the re-review, the controller tightened the separator once more so that `Fixes#7` (no space at all) is refused as well. The same round fixed the review's minors: the dashboard link in public comments is now opt-in (R28), the size caps have floors, the reconcile lead is 10 minutes, the source-title guard covers GitHub issues, `daemon_hop` passes only `GH_CONFIG_DIR` and `PATH`, and refused rows back off per row. The review's other items were merge and docs work: re-merge the 2e tip, write this record, fill follow-up 022, and turn GitHub issues off in Phase 3's eval instances (done at the re-merge, below).

## Rulings

R1 to R28 are in the build ledger, each with what it costs if wrong. The ones that change behaviour:

- **R9:** no commit message may close any issue, the delivery's own included. Only Switchboard's own PR-body line closes the issue, so `Refs` drafts and `close_via_pr: false` hold.
- **R10:** more than 1,000 commits is refused ("squash the branch") instead of passing the unread ones.
- **R14:** a truncated issue list advances its cursor page by page, so a busy repo catches up.
- **R15:** a junk single-issue read is an outage (back off); only not-found, gone or moved to another repo detaches it.
- **R17:** `deliver_github_issue` in a non-user wake refuses and creates nothing (the Linear rule).
- **R18:** the dashboard may show the captured issue text, as plain text only.
- **R19:** in a long GitHub outage a comment is tried 6 times (about 31 minutes), then waits for the operator's retry. A delivery never waits on it.
- **R26, R27:** Home's Needs you count includes the intake rows listed under it, refused ones too, so the number matches the list.
- **R28:** the dashboard link in issue comments is off by default, so the operator's private host name is not published on a public issue.
- **P3-R6:** an eval instance (Phase 3) turns GitHub issues intake off, globally and on every repo. Done at the re-merge in `evals/instance.py`, fenced `# P2b x P3`, and asserted in the Phase 3 eval-instance E2E, including from a live config that has the intake on.

## Merge notes

- **Re-merge of the 2e tip** (which already holds `main` with Phase 3). Conflicts were resolved by keeping both sides: `build()` takes both `github_issues_autopoll` and `on_core`; `RepoConfig` has both `github_issues` and `eval_harvest`; the intake source list has both `github_issue` and `eval`; fake_gh carries both the issues state and the merged-PR list; `LiveEvents` keeps the `gh_issue` case and the `pr_watch` mapping; the plan page shows the stale-data notice and the GitHub badge. Home counts Linear and GitHub intake rows once each. In HOW-IT-WORKS, GitHub issues keeps §4b and Evals became §4c (links updated). The roadmap and follow-ups were unioned: the Phase 0 row lists every L-item, the Phase 7 row lists 021, 022, 023, 025 and 026.
- **Migrations:** 2b adds 17. Phase 2e and Phase 3 add none. Phase 2c will add 18.
- **Phase 2c:** helper agents must be off in eval runs too. That is done when 2c merges, in the same `eval_config`.

## Still open

- **Live checks (Phase 0, L-P2b):** L1 to L6 in `tests/live/test_p2b_live.py` against a scratch repo you own (`SWITCHBOARD_LIVE_GH_REPO` and `SWITCHBOARD_LIVE_GH_CONFIRM`), including GitHub's real behaviour for `Fixes:#7` and the secondary rate limit's wait. Then one real labelled issue taken through to a merged PR by hand.
- **Deferred minors** are collected as roadmap item 022. The shared `tracker/` base for Linear and GitHub issues is item 023.
- **The PR number** is still `#TBD` in HOW-IT-WORKS, the roadmap plan and the follow-ups until the PR is opened.
