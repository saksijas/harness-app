# INFRA-478 candidate notes

Diagnosis: `docs/infra-478-diagnosis.md`. In short, the ticket's incident
(1ALL-3538, 404 fenced `attempted` for ever) ran on a runtime older than
INFRA-403. On current main an `attempted` row always converges, and the
agent-runnable exit for the ambiguous case already exists
(`merge-reconcile --resolve`, plus the daemon's `resume_pending_merges`).
Two gaps were still real: 404/401 retried the merge PUT every lease for ever,
and 403/405/422 ended `blocked` with no way back except a fresh verdict.

## What changed

* `github.py`: `MergeRefused(MergeBlocked)` with `status`.
  `_classify_refused_merge` treats 400/401/403/404/405/422 as definitive
  when the message is not a rate limit or "in progress" and the re-read shows
  the pull request open and unmerged at the bound head. The row is released
  to `pending` and `MergeRefused` is raised on the FIRST PUT. The
  `claim.reclaimed` two-PUT rule now covers only a 405 with no message
  (`gh` said nothing).
* `reviews.py`: `_drive_merge` parks a `MergeRefused` review as `blocked`
  with the reason `merge_refused:<status>: <GitHub message>; fix the cause,
  then run hermes-orchestrator merge-settle --project P --review R` (spelled
  through `command_names.render`; bare `hermes` is the Hermes agent on this
  host). The settlement goes
  `failed` with the same reason, and the Reviewer wake is released (existing
  path). A consumed legacy gate intent is superseded, as `aggregate-pr land`
  already does. New `ReviewService.reopen_refused_merge(review_id)`: in one
  transaction it compare-and-sets review `blocked` (reason starting with
  `merge_refused:`) -> `approved` and settlement `failed` -> `recorded`
  (`reopen_failed_in`), and journals `review.approved` with `from: blocked`
  and the refusal. It is scoped to the command's `--project`. When the
  Reviewer that approved the park was replaced it raises
  `MergeRefusalReopenRefused` (`merge_refused_reviewer_replaced`) with
  nothing written, so the park stays.
* `gh_merge_transport.py`: failure text with no `HTTP nnn` token is a 405
  (an answer) only when it is GitHub's `GraphQL:` answer or `gh`'s own
  `is not mergeable:` refusal. Anything else (connection reset, TLS
  timeout, EOF, GitHub's generic GraphQL "Something went wrong ...
  timeout") is a 502, the ambiguous wait. `github.py` `_RATE_LIMITED`
  also matches "submitted too quickly" (the GraphQL secondary limit).
* `aggregate-pr land`: a `MergeRefused` 401/403/404 names the credential
  fix and the land to rerun, not `aggregate-pr exclude`.
* `cli.py`: `merge-settle --review` calls `reopen_refused_merge` once
  before its drive. For any other review it is a no-op.

No table, no migration, no new command.

## What happens now, per merge PUT answer

| Answer | Effect | Review / settlement | Retry |
|---|---|---|---|
| 200 merged | `completed` | merged / settled | -- |
| 400/403/404/405/422, definitive | `pending` after 1 PUT | `blocked` `merge_refused:<status>` / `failed` | `merge-settle --review R` once the cause is fixed (one PUT per run) |
| 405 with no message (gh) | `attempted` one lease, then as above | as above after the 2nd PUT | as above |
| 401 revoked token | `attempted`: the re-read uses the same credential and answers 401 too, so nothing proves the PR unmerged | `approved` / `recorded` | no PUT while the credential is out (each tick's read fails); once restored, the daemon converges it with no command |
| `gh`: no status token and no `GraphQL:`/`is not mergeable:` answer (connection reset, TLS timeout, EOF), or GraphQL "Something went wrong" | as 5xx below | as 5xx below | as 5xx below |
| 409 head moved | `pending` | `blocked` / `failed` | none: new head (unchanged) |
| 429, rate-limit 403, 5xx, timeout, in-progress 405/422, unreadable re-read | `attempted` under lease | `approved` / `recorded` | automatic convergence every tick; `merge-reconcile --resolve` by hand (merged -> completes and settles; unmerged -> retry_safe; lease live -> refuses) |
| aggregate `land` | same classification | `AggregateLandRefused(merge_blocked)` now on the first definitive 4xx; a 401/403/404 names the credential fix instead of `exclude` | rerun `aggregate-pr land` (unchanged) |

## Decisions for the operator (with recommendation)

1. **`--release-attempted` is not added.** `merge-reconcile --resolve`
   already reads GitHub and converges both ways, and it reopens the legacy
   park. It completes a PR that merged instead of refusing it, which is
   stricter than the ticket asked for. Recommend: close that part of the
   acceptance as delivered by INFRA-403.
2. **A retry still passes the Reviewer-channel fence.** A released
   `pending` row is deliberately not exempt from `_stale_settlement_reason`
   (INFRA-403 I1). Recommend: keep it. A new merge under a retired Reviewer
   binding is exactly what that fence exists to stop. Correction (critique
   F-stale): `merge-settle --review` no longer reopens a park whose
   approving Reviewer was replaced only to hit that fence. At bfddf59d the
   reopen committed first and the drive then answered `stale_settlement`,
   leaving an approved/recorded review nothing cleared: the park had
   already completed the wake, so INFRA-397's re-offer (which needs an
   outstanding wake) never fired, and the review was no longer a park the
   command could reopen. The binding is now checked first; when it is
   stale the command refuses with `merge_refused_reviewer_replaced`,
   writes nothing and the park stays. How a parked review reaches the
   replacement Reviewer is a follow-up (below).
3. **A 403 with no body now parks on the first PUT** instead of waiting a
   lease. It is clearable now, so the second PUT bought nothing. Only the
   wordless 405, which `gh` produces when it could not tell what happened,
   keeps the one-lease wait.

4. **Required checks "in progress" / "expected" park after one PUT**
   (405 `Required status check "ci" is in progress.`, `N of M required
   status checks are expected.`, 422 `... is expected.`), rather than
   waiting. Accepted. They would resolve by themselves when CI reports, but
   waiting risks one merge PUT per lease on a check that never reports (a
   misconfigured required check, the livelock INFRA-403 C2 bounded), while
   parking costs one `merge-settle --review` once CI is green. Live
   evidence (read-only, both projects): 181 merges, 181 `merge.proven`,
   zero `review.blocked` events ever. The Merger merges only after the
   Reviewer's CI-green verdict, so this shape has never occurred.

## Follow-up issues (not solved here)

* **A parked review under a replaced Reviewer.** `merge-settle --review`
  now refuses and keeps the park (`merge_refused_reviewer_replaced`), but
  nothing re-offers the parked candidate to the replacement Reviewer. The
  park reason is truthful, and the fix is a lead decision: the Builder
  resubmits the same head, or the runtime re-offers the candidate the way
  INFRA-397's `reoffer_stale_admitted_wake` does for an outstanding wake.
* **`mergeable: null` before the PUT** (`github.py`, the pre-PUT check
  `mergeable is not True`). A PR GitHub is still computing raises a plain
  `MergeBlocked("pull request is not cleanly mergeable")`: the review ends
  `blocked` / `failed` with no PUT, and `merge-settle --review` cannot
  reopen it (it is not `merge_refused:`). Never observed live (0 blocked
  reviews). Candidate fix: `None` -> `MergeOutcomePending`.
* Precedent debt: `aggregate_exclusion.py` and
  `aggregate_integration_open.py` still print bare `hermes`.

## Tests

`tests/test_merge_refused.py` (new, 20 after the critique fold): the real CLI and daemon sweeps,
real `ReviewService`/journal/settlements, and the real `GitHubClient` over
a fake GitHub at the HTTP boundary.

* The client, for 404/403/405/422: row `pending` after 1 PUT,
  `MergeRefused.status`. For 502/timeout: row `attempted`.
* Settle, for 404/403/405/422: parked with status, reason and command
  (asserting the printed program is `hermes-orchestrator`, never `hermes`);
  12 daemon lease cycles send no PUT; after the fix, `merge-settle --review`
  merges (2 PUTs total, effect `completed`, review `merged`, settlement
  `settled`, wake completed, one ledger row).
* A retry refused again parks again after exactly one PUT. A 409 is never
  reopened. A superseded refused review is not reopened.
* A park whose approving Reviewer was replaced: `merge-settle --review`
  refuses `merge_refused_reviewer_replaced`, zero writes (event count
  unchanged), park intact, no PUT, twice and across daemon ticks. Fails on
  bfddf59d (the review ends `approved`).
* `merge-settle --project other --review R` reopens nothing and sends no
  PUT. Fails on bfddf59d (a second PUT is sent).
* A revoked token (PUT and every read 401): `attempted`, one PUT, three
  daemon ticks send nothing; restored, the sweeps merge it with no command.
* 502/timeout: fenced. `--resolve` refuses while the lease is live, then
  gives retry_safe and `merge-settle` merges. If GitHub merged, `--resolve`
  records it with no second PUT.

Against unfixed main (eee1dc21, with the import aliased to `MergeBlocked`),
12 of the 19 fail. They are every definitive-4xx client and settle case,
the retry case and the superseded case. The 7 that pass there are the
ambiguous-fence and 409 cases, which INFRA-403 already delivered. They stay
as regression coverage.

Updated to the new semantics: `test_merge_convergence.py` (the refusal
block: one PUT; the daemon bound uses both sweeps; the wordless 403 parks
on the first PUT) and `test_gh_merge_transport.py` (a gh-printed 403/422
ends on the first merge).

Updated for the critique: `test_gh_merge_transport.py` (transport prose
with no answer is a 502 and the client waits on it; GraphQL answers and
`gh`'s own refusal stay 405; "submitted too quickly" waits; 9 cases fail on
bfddf59d) and `test_aggregate_land.py` (a 401/403/404 at land names the
credential and the rerun, never `exclude`; 3 cases fail on bfddf59d).

Runs after the critique fold (lock wrapper, merged with origin/main):

* `test_merge_refused`, `test_merge_convergence`, `test_merge_resolve`,
  `test_github`, `test_gh_merge_transport`, `test_aggregate_land`,
  `test_settlement`, `test_reviews`: 606 passed.
* `test_cli`: 777 passed, 2 failed, the known pre-existing two
  (title_only_suffix_change, genuine_mismatch_after_partial_settlement).
* `test_aggregate_exclude`, `test_aggregate_integration_open`,
  `test_aggregate_integrate`: 48 passed.

## Critique (bfddf59d) disposition

| Finding | Severity | Disposition |
|---|---|---|
| F-launcher: park reason prints bare `hermes` | Important | Fixed: `command_names.render`; `assert_parked` asserts `hermes-orchestrator merge-settle` and not `` `hermes merge-settle `` |
| F-stale: reopen under a replaced Reviewer destroys the park | Important | Fixed: binding checked in the reopen transaction; `merge_refused_reviewer_replaced`, zero writes, park kept. Regression test fails on bfddf59d. Re-offer to the new Reviewer filed as a follow-up |
| F-gh: transport prose parks as a definitive 405 | Important | Fixed: no status token and no answer -> 502 (ambiguous wait); GraphQL "Something went wrong" -> 502; "submitted too quickly" -> rate limit. Kept definitive: GitHub's `GraphQL:` answers and `gh`'s own `is not mergeable:` refusal, which `gh` prints from its read before any mutation (the existing `POLICY` shape, "the base branch policy prohibits the merge"). Treating that as ambiguous would send one PUT per lease for ever on a protected branch. `unknown flag` is now ambiguous |
| F-checks: checks in progress/expected park | Decision | Accepted: parks after one PUT (Decision 4, live evidence) |
| F-reread: 401 test path unreachable | Minor | Fixed: 401 removed from the definitive cases; a production-shaped test (every read 401) proves the self-healing wait; notes row corrected |
| F-project: `--project` ignored by the reopen | Minor | Fixed: `AND r.project_key = ?`; tested |
| F-agg-advice: land advises `exclude` for 401/403/404 | Minor | Fixed: names the credential fix and the land to rerun; tested per status |
| gh docstring drift ("bounded on the second merge") | Minor | Fixed |
| F-mergeable-null | Minor, pre-existing | Follow-up issue (above) |
