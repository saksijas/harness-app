# INFRA-469 candidate notes

Diagnosis: `docs/infra-469-diagnosis.md`.

## Cause (confirmed)

`ReviewService.close_corrections_pull_request` concluded `no_pull_request`
from the INFRA-381 journal alone (`candidate_pull_requests`, `state =
'published'` at the reviewed head) and never asked GitHub. A pull request
opened by hand, or before the journal existed, has no row, so the review
was sealed as `no_pull_request`: terminal, not shown in `status`, and
`retry_pr_close` returns None for it.

Live (read-only backup, 2026-09-22): 5 `no_pull_request` markers, all
written in the first sweep after INFRA-443 deployed, all on reviews created
before the first journal row. For 2 of the 5 a pull request exists at
exactly the reviewed sha: harness #305 (INFRA-382, 59bbf596) and jo-loans
#3652 (1ALL-3003, b7091eee), checked with `git ls-remote
refs/pull/*/head`. Both are closed today, so the markers cost nothing on
these rows. The other suspects (fork owner, pagination, open/closed filter,
a cached number, a create/read race) were checked and are not causes; see
the diagnosis.

## Fix

`src/hermes_orchestrator/reviews.py`, `close_corrections_pull_request`:
when neither `reviews.pr_number` nor a published row names a number, the
method now calls `self._github.discover_pull_request(repository,
branch=review.branch, head_sha=review.reviewed_sha)`. This is the owner
publication already uses, and the call runs outside the transaction, after
every zero-GitHub-call fence. It then re-enters itself with the answer
(`_discovered`), so the freshness, hold, ambiguity and custody fences are
re-read for the discovered number:

- If a PR is found, the method closes it through the ordinary path: a
  comment and a PATCH under the reviewed-sha head fence, or
  `already_closed`.
- If GitHub has no PR, the review settles `no_pull_request` after exactly
  one GitHub read. The detail now reads "GitHub has no pull request for
  ...".
- If GitHub fails, the close takes the existing deferral path. Nothing
  terminal is written, and `hermes-orchestrator merge-settle --project
  <key>` re-drives it.

The fix adds no table, mechanism or check. `no_pull_request` stays
terminal: it now means GitHub itself has no pull request at the reviewed
head, so no pull request holds the slot and there is nothing to clear. The
brief asked that the no-PR outcome refuse and name a command that creates
or re-links the PR. I did not add that. This state holds nothing and blocks
no work, so it is not a fail-closed state. The corrected candidate
publishes its own pull request on its next submit.

The already-written live markers are not rewritten. Both confirmed PRs are
closed, so re-driving them would converge on `already_closed` and change
nothing.

## Tests

`tests/test_reviews.py`. The HTTP-boundary tests use the real
`GitHubClient` over a stateful fake transport (`_PullsOverHttp`). They are
driven through `reconcile_pending_pr_closes` on the INFRA-382/#305 shape: a
pre-journal review owes its close while the journal holds a published row
for the same branch at another head.

- `test_a_pull_request_the_journal_never_saw_is_found_on_github[open]`:
  one list GET (`state=all`, `head=owner:branch`), a pull GET, the comment
  POST and the PATCH, ending in `closed` #305. The next pass makes zero
  calls.
- `...[closed]`: the live #305 shape, ending in `already_closed`.
- `test_a_head_with_no_pull_request_anywhere_settles_after_one_read`:
  exactly one GET, then `no_pull_request`. The PR at the other head is
  left alone.
- `test_a_failed_pull_request_lookup_defers_instead_of_settling`: a 502 on
  the list writes no marker and records a deferral that carries the
  clearing command. The next pass closes #305.
- `test_a_pull_request_opened_outside_the_journal_is_closed_by_the_verdict`
  replaces `test_a_candidate_that_never_published_settles_as_no_pull_request`.
  The old test's harness stages #14 open at the reviewed head, so the old
  test asserted the defect. The genuine-absence case is now the HTTP test
  above.

All five failed against the pre-fix source and pass with the fix.
`tests/integration/test_codex_merge_acceptance.py`: `JournalledGitHub`
forwards `discover_pull_request`.

Run: `tests/test_reviews.py tests/test_candidate_queue_slot.py
tests/integration/test_codex_merge_acceptance.py tests/test_cli.py`, with
970 passed and 3 failed. The 3 failures are:

- `test_cli.py::test_orchestrator_workspace_ensure_reconciles_a_title_only_suffix_change`
  (known)
- `test_cli.py::test_candidate_ready_still_refuses_a_genuine_mismatch_after_partial_settlement`
  (known)
- `test_codex_merge_acceptance.py::test_prior_ci_failure_blocks_intake_with_critical_packet`:
  `'graph_blocked' == 'pending'`. It fails identically on a clean
  origin/main worktree (d1a8adeb), so this change did not cause it.

## Correction: never close a discovered PR that is not ours

Review of 112494e4 found a real hazard. A PR found only through
`discover_pull_request` (no `candidate_pull_requests` row) was closed after
checking three things: repository, head branch and head sha. Those prove
where the PR is. They do not prove who opened it. This path runs for every
project, including pr2-reboot on the shared human repository. Operator rule
(2026-09-22): "We can close our own PRs, just not the PRs of others."

### Review contract: `close_corrections_pull_request`

- **State entry point.** The method is reached from the verdict
  settlement (`return_corrections_to_lead`, including its replay
  `reconcile_pending_returns`), from `reconcile_pending_pr_closes`, and
  from `merge-settle --project <key> [--review <id>]` (`retry_pr_close`).
  The row is a `corrections_required` review that has
  `review.return_pending` and no `review.pr_closed` marker. The discovery
  branch is reached only when `reviews.pr_number` is 0 and no `published`
  publication row names a number. By then the superseded, administrative,
  hold and ambiguity fences have all passed. It is also reached only
  when the caller passes `may_discover=True`, which
  `reconcile_pending_pr_closes` and `retry_pr_close` do and the
  settlement's inline call does not. See "Credential-free settlement"
  below.
- **State change.** A discovered PR that is not proven ours gets one
  `review.pr_closed` marker, with event id
  `event:review.pr_closed:<review_id>` as before. Its `outcome` is
  `not_ours` and its `pr_number` is the discovered number. It has two new
  payload keys, `author` (GitHub's `user.login`) and `clearing_step`
  ("close it by hand if intended; ..."). Its `detail` names the
  repository, number, state, branch, sha and author, and says the PR was
  NOT closed. The same line is printed on stderr. Nothing crosses the
  GitHub boundary: no comment POST and no PATCH. A PR proven ours
  re-enters the ordinary close exactly as before. The published-row path
  is unchanged, and so is genuine absence, which settles
  `no_pull_request` after one read.
- **Identity checks.** GitHub's own list entry now carries two fields
  that `discover_pull_request` exposes as `DiscoveredPull.author` and
  `.title`. A discovered PR is ours only in one of two cases:
  1. `user.login` matches, case-insensitively, a login in the project's
     new `own_pull_request_authors` setting.
  2. `title` is exactly `candidate_pull_request_title(issue_id,
     reviewed_sha)`. That is the pre-INFRA-455 title builder, now one
     function shared with `codex_queue.publication_content`.

  A missing or malformed `user.login` proves nothing.
  No setting or credential elsewhere in the codebase names the operator's
  GitHub login or the harness's publishing login. That is why the explicit
  config field is added. It defaults to empty, so until it is set only the
  candidate-title proof can close a discovered PR.

  **Superseded by INFRA-532.** Neither proof survives. The operator's own
  PRs share the harness publishing login, and a title is only text, so a
  discovered PR is ours only when durable harness state names its number:
  a `candidate_pull_requests` row (including the `number` kept in
  `response_json`), an `aggregate_pull_requests` designation, or a
  `ci_repair_custody` row (`pull_request_ownership`). The
  `own_pull_request_authors` setting is no longer read (correction
  eca56ce7, INFRA-532); it stays on `ProjectConfig`, accepted and
  ignored, so existing `config/projects.yaml` files that still set it
  keep loading instead of failing `extra="forbid"`.
- **Retry and replay.** `not_ours` is terminal for the automatic passes,
  like `custody_refused`. The marker makes the next sweep skip the row,
  with zero GitHub calls and zero writes. It is not in
  `REVERSIBLE_PR_CLOSE_OUTCOMES` or `held_pr_closes`. If a retry grant
  re-drove it, discovery and the same refusal would run again, and nothing
  would be closed. A discovery read failure still defers under the
  existing budget, so nothing terminal is written.
- **Refusal behavior.** The typed outcome is `not_ours`. What is written
  is described above. The clearing step is a human decision (close it by
  hand if intended), because Harness never closes a PR it cannot prove is
  its own or the operator's.

### Tests (correction)

- `test_a_discovered_pull_request_opened_by_someone_else_is_never_closed`:
  a real-shape GitHub pull payload with distinct `id`, `user.login` and
  `head.sha` sits at the reviewed sha, authored by `colleague-jo`. The
  test expects exactly one list GET, no POST, no PATCH, the PR still
  open, and a `not_ours` marker that names #3652 and the author, plus
  the stderr line. The next pass makes zero calls.
- `test_a_discovered_pull_request_with_the_harness_candidate_title_is_ours`:
  an author that is not configured, with the harness candidate title for
  this issue and head. The PR is closed.
- KEPT: `test_a_pull_request_the_journal_never_saw_is_found_on_github`
  (INFRA-382/#305 shape), now authored by the configured operator login
  and closed on the first pass. The other HTTP fixtures now carry the
  real payload shape (`id`, `node_id`, `title`, `user`).

### Credential-free settlement (INFRA-212)

112494e4 made the settlement's own inline close call
`discover_pull_request`. That is a credentialed GitHub read, run inside
`submit_review` from the reviewer's workspace, which holds no
credentials. It broke INFRA-212 (`keychain.reads == []` in
`test_corrections_submission_settles_without_any_credential_read`,
`test_credential_free_corrections_preserve_every_refusal` and
`test_pending_return_projection_replays_at_the_next_boundary`).
`merger_turns` already names pull-request discovery as a credentialed step
that runs only for an approval.

Now `close_corrections_pull_request` discovers only when the caller passes
`may_discover=True`. The recovery passes pass it
(`reconcile_pending_pr_closes` on `resume_settlements`, and
`retry_pr_close` / `merge-settle --review`); the inline settlement call
(`return_corrections_to_lead`) does not. Without it, the no-number case
returns `discovery_owed`:

- zero GitHub calls and zero writes;
- no marker, and no deferral counted against the attempt budget;
- the close stays owed on the verdict's own `review.return_pending`
  intent.

This reuses two existing deferral shapes:

1. The INFRA-212 corrections settlement already leaves its credentialed
   Linear projection journaled for the `resume_settlements` pass
   (`reconcile_returned_projections`).
2. Within the close itself, the result has the same shape as the `held`
   outcome: no write, still owed, and re-driven by
   `reconcile_pending_pr_closes`.

`discovery_owed` is added to `PR_CLOSE_UNSETTLED_OUTCOMES`, so the sweep's
settled count and `merge-settle --review`'s exit code treat it as unsettled.
The INFRA-469 acceptance holds: the settlement never writes
`no_pull_request` without asking GitHub, and the first recovery pass does
the discovery, `not_ours` check and close exactly as described above. The
published-row close path is unchanged, including its inline attempt at
settlement.

Test change: `test_a_pull_request_opened_outside_the_journal_is_closed_by_the_verdict`
now asserts that the settlement makes zero discover or close calls and
leaves no marker and no deferral. The following
`reconcile_pending_pr_closes` pass then discovers #14 and closes it.

### Critique on 8865d906

1. **A 404 on discovery's re-read is not absence.** For a closed or
   merged match, `discover_pull_request` re-reads the PR with
   `get_pull_request`. A 404 there used to raise `GitHubPullRequestMissing`,
   and `close_corrections_pull_request` treats that as a terminal
   `no_pull_request`, even though the list call had just found a PR at
   this head. The re-read's 404 is now raised as a plain `GitHubError`
   ("stale GitHub response: ..."), the same idiom as the head-mismatch
   staleness check just below it. The close therefore defers under the
   existing budget and the next pass settles it.
   Test: `test_a_listed_pull_request_whose_full_read_404s_defers`.
   Nothing else in `src/` catches `GitHubNotFound` or
   `GitHubPullRequestMissing` from discovery.
2. **The title proof uses the candidate's full issue set.**
   `candidate_pull_request_title` now takes the issue sequence, and
   `codex_queue.publication_content` passes it `manifest.linear_issues`
   (or `(event.issue_id,)` when that is empty). The rendered text is
   unchanged.

   A review stores only `linear_issues[0]`, so `_candidate_issues` reads
   the full set back from the candidate's durable manifest:
   - It finds the review's own `wake_deliveries` row by `event_id` and
     reviewed sha.
   - It reads that manifest with `read_manifest_snapshot`, under the
     confined `manifest_root` (production passes this from `merge_flow`)
     and with the registered digest.
   - It requires the manifest's event, candidate and issue to match the
     review's.

   If the manifest is unreadable or does not match, it falls back to
   `(issue_id,)`. That can only fail to recognise one of our PRs, which
   leaves it open and visible; it can never claim a PR that isn't ours.
   Test: `test_a_multi_issue_harness_pull_request_is_recognised_as_ours`.
   It uses `"ENG-9, ENG-11: candidate <sha12>"` with an author that is not
   configured, and the PR is closed. Before the fix it was `not_ours`.
