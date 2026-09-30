# INFRA-469 diagnosis: `no_pull_request` written while the pull request exists

Status: diagnosis, written before any code change. Evidence comes from a
read-only `.backup` of the live state db taken 2026-09-22 21:50 local, and
from `git ls-remote` over the git protocol (no GitHub REST API call).

## 1. Every place that decides "there is no pull request"

| Site | What it queries | Source of truth |
|---|---|---|
| `reviews.ReviewService.close_corrections_pull_request` (the first `no_pull_request` marker, reached when `_published_pr_numbers_in` returns nothing) | `candidate_pull_requests WHERE project_key, repository, head_ref = review.branch, head_sha = review.reviewed_sha, state = 'published'` | **Only the INFRA-381 journal. GitHub is never asked.** |
| same method, the `GitHubPullRequestMissing` branch | `GET /repos/{repo}/pulls/{n}` answered 404 | GitHub (honest: that number does not exist) |
| `github.GitHubClient.discover_pull_request` (the owner used by publication, Merger approval and merge-flow proofs) | `GET /repos/{repo}/pulls?state=all&head={owner}:{branch}&per_page=100`, exact-SHA filter locally, a full read for a closed match | GitHub |
| `pull_request_publication.PullRequestPublisher` (`_discover`, adoption, the authoritative miss) | `discover_pull_request` | GitHub |
| `merger_turns` approval discovery (two sites) | `discover_pull_request` | GitHub |
| `merge_flow` merged-branch proof | `discover_pull_request` | GitHub |

Only the first row decides "no pull request" without asking GitHub. Every
other site already asks GitHub through `discover_pull_request`.

## 2. The suspects, each checked

| Suspect | Verdict | Evidence |
|---|---|---|
| Journal-only lookup: a PR opened before INFRA-381 or outside the journal has no `published` row | **CONFIRMED, the cause** | see section 3 |
| Lookup by head sha after the PR head moved | Not a false negative. The review's own reviewed sha is the only head it may close; a PR that moved on belongs to newer work. That is `head_moved`, not `no_pull_request`, and is out of scope. |
| `head=owner:branch` owner/fork mismatch | Not observed. Both live repositories (`Jo-Solutions-Engineering/harness`, `.../jo-loans`) publish same-repository branches; `discover_pull_request` is not on the failing path at all today. |
| Only the first page of results | Not reachable. The list is filtered to one head branch; the most PRs any branch has in the journal is 4 (limit is 100). |
| Closed-vs-open filtering | The journal query filters `state = 'published'` (publication state, not GitHub state), which is irrelevant here: there is no row at all. `discover_pull_request` already uses `state=all`. |
| Stale cached PR number | `reviews.pr_number` is 0 for every corrections verdict by design (INFRA-443) and is not used as a cache. Not a cause. |
| Race between PR creation and the first read | Not reachable for this path: a reviewed candidate's PR is opened before the review, so it exists before the verdict's close runs. |

## 3. Live occurrences (backup, read-only)

`review.pr_closed` outcomes: `closed` 16, `already_closed` 10,
`no_pull_request` 5. All five `no_pull_request` markers were written in the
first sweep after INFRA-443 deployed (2026-09-22T08:29:54Z..08:30:05Z).

| Review | Repository / branch | Reviewed sha | PR at that sha (git `refs/pull/*/head`) |
|---|---|---|---|
| fable_ready-infra-382-59bbf596440c | harness feature/infra-382 | 59bbf596440c | **#305** |
| fable_ready-1all-3003-b7091eee032e (pr2-reboot) | jo-loans feature/1all-3003 | b7091eee032e | **#3652** |
| fable_ready-infra-379-8e5511a8f55b | harness feature/infra-379 | 8e5511a8f55b | none whose current head is that sha |
| fable_rework_ready-infra-284-49d1086e8ca2 | harness feature/infra-284 | 49d1086e8ca2 | none whose current head is that sha |
| fable_ready-1all-3283-fc571eb95ec5 (pr2) | jo-loans feature/1all-3283 | fc571eb95ec5 | none whose current head is that sha |

Two of five are confirmed false negatives: a pull request whose head is
exactly the reviewed sha exists. (`refs/pull/N/head` shows only a PR's
current head, so the other three may have had a PR at that sha whose head
later moved; if so, `head_moved` would have been the honest outcome, still
not a missed close.)

Why the journal has no row: all five reviews were created
2026-09-16T04:26..2026-09-18T19:55, and the first `candidate_pull_requests`
row in the database is 2026-09-18T23:25. These PRs predate the journal.
feature/infra-382 has three rows today (pending at 32ef3224, published #389
at 05b283bd, published #393 at e9c0439c), none at 59bbf596.

Both confirmed PRs are closed today, so the wrong marker cost nothing on
these rows. The same path on a still-open hand-opened or pre-journal PR
seals the one publication slot: `no_pull_request` is terminal, hidden from
`status`, and `retry_pr_close` returns None for it.

## 4. Fix (smallest)

In `close_corrections_pull_request`, when neither `reviews.pr_number` nor a
published journal row names a PR, ask GitHub with the owner that already
exists: `discover_pull_request(repository, branch=review.branch,
head_sha=review.reviewed_sha)`, outside any transaction, after every
zero-GitHub-call fence (superseded, administrative, held, ambiguous). A
found PR goes through the ordinary path (custody check, comment + PATCH under
the reviewed-sha head fence). A GitHub failure during discovery takes the
existing deferral path (`merge-settle --project <key>` re-drives it). A miss
is the genuine `no_pull_request`, after exactly one GitHub read.

No new table, mechanism or check. `no_pull_request` stays terminal because
after this change it means GitHub itself has no PR at the reviewed head:
nothing holds the slot, so there is nothing to clear.
