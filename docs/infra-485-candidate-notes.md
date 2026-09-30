# INFRA-485 candidate notes

Four refusal messages misdescribed the state they refuse in. Items 1 and
2 are message-text corrections with no new state comparisons, so they are
not repeated here. Items 3 and 4 each add a comparison to an existing
write path, so both get a `docs/review-contract.md` section 1 entry.

## Item 1 -- the caller-side repository-mismatch clause is a backstop

`land_aggregate`'s own `pull.repository != repository or ... or
pull.base_repository != repository` comparison (`reviews.py`, the
`AggregatePrHeadDrift` raise right after the live pull read) is NOT the
place a real base-repository mismatch is first observed. The real read,
`GitHubClient.get_pull_request` -> `_parse_common_identity` (called with
`enforce_repository=True` on every read), already refuses a mismatched
`base.repo` during parsing -- now as the typed
`GitHubRepositoryMismatch` (`github.py`), caught in `land_aggregate` and
turned into an `AggregateLandRefused(code="wrong_repository")`.

Review correction c4adadb4 packet 1: the message this raises named
`aggregate-pr release` directly, but `release` itself refuses while any
member is still `'stacked'` (`AggregatePrCoordinator._nonterminal_
obligations`, `include_stacked=True`), and `land` only ever reaches this
branch on a `finalizing` designation -- which requires a nonempty stack
to have been reached at all. Naming `release` first was a closed loop:
following the advice literally always refuses. The message now names
the real sequence -- `aggregate-pr exclude` for every stacked member
(listed by sha, read from `aggregate_stack_members` at the point of the
raise), then `aggregate-pr release`, then `aggregate-pr open` a new
designation -- and
`test_land_refuses_a_foreign_repository_pull_and_names_the_real_recovery`
(`tests/test_aggregate_land.py`) drives that exact sequence through the
real service/CLI path and confirms the designation ends released.

The caller-side clause (the 5-way `AggregatePrHeadDrift` comparison a
few lines below the `GitHubRepositoryMismatch` catch) therefore never
sees a mismatched `base_repository` on a live `PullRequest` through the
real `GitHubClient` -- it is a backstop for a test double or a future
caller that skips that enforcement, not the primary defense. Item 3
below documents that same clause's message fix without changing which
mismatches it can actually reach; review correction c4adadb4 packet 2
additionally dropped that clause's `aggregate-pr reconcile` advice, since
`reconcile` only ever resolves a PENDING combined-head intent and
answers `no_intent` once the designation is `finalizing` (which this
clause requires) without ever rebinding a ref/repository mismatch. It
now names the two real recoveries: fix the binding on GitHub and rerun
`land`, or retire the designation the same way (exclude every stacked
member, then release, then open).

**Follow-up correction: the named recovery was still a closed loop for
a PERSISTENT mismatch.** The stored `pr_number` resolving to a foreign
repository is not transient like a generic `GitHubError` -- nothing
about rerunning a command makes it clear on its own. `aggregate-pr
exclude` itself reads the live pull request too
(`AggregatePrCoordinator.integration_pull_closed`, to decide whether a
rebuild is even owed), and that read used to wrap `GitHubRepositoryMismatch`
in the same generic `except GitHubError` as every other read failure,
raising `AggregatePrConflict(...  "Run the command again")` -- forever,
for a mismatch that never clears on retry. That made the message above
still a closed loop in production: `exclude` was the first named step,
and it could never succeed. `integration_pull_closed` now catches
`GitHubRepositoryMismatch` specifically, before the generic `GitHubError`
branch, and returns `True` -- the integration pull request is treated as
not open in this repository, the same terminal outcome as an
actually-closed one, so the member leaves the ledger with no rebuild and
no push. `AggregatePrCoordinator.release` needed the same fix on its own
GitHub-close step: closing (or commenting on) a pull request this
designation does not own is simply wrong, so a `GitHubRepositoryMismatch`
there is caught before the generic `GitHubError` handling and the close
is skipped -- the DB retirement (the compare-and-set transaction earlier
in `release`) already committed by that point, so nothing is lost by not
raising. `aggregate-pr open` needed no change: it creates a fresh pull
request from this project's own repository and never reads the old one.
`test_land_refuses_a_foreign_repository_pull_and_names_the_real_recovery`
now keeps the mismatch injected through exclude, exclude, release AND
open (never clearing it mid-test, unlike the sibling `base_repository`
test above, which models a genuinely transient stale read), and asserts
no close or edit call ever reached GitHub for the foreign pull request.

## Item 2 -- exclusion replay-conflict wording: no typed escalation exists

`AggregateExcluder._rebuild`'s two replay-conflict refusals (a remaining
member failing to compose on the seed, or still carrying an excluded
sha in its own history) now say the conflict comes from the CURRENT
worktree or git state, not from the members -- the committing run
already proved this exact member set composes cleanly on this exact
seed, so a conflict on an identical replay is the environment, and
re-running the identical `aggregate-pr exclude --candidate <sha>`
command is the correct first recovery. A grep of `aggregate_exclusion.py`
and its callers found no typed escalation beyond that re-run today: if
the conflict persists, there is no dedicated command or exception this
codebase offers to route around a truly corrupted scratch checkout or a
stale lock -- it is a pre-existing gap (not introduced or closed by
this candidate), and both refusal messages say so explicitly ("there is
no further typed recovery today -- escalate as an environment
problem") rather than implying a command that does not exist.

## Item 3 -- `land`'s settling-resume path now honours `--expected-revision`

- **Entry point.** `ReviewService.land_aggregate()` (`src/hermes_orchestrator/reviews.py`),
  the only production caller of which is `cli.py`'s dispatch for
  `args.aggregate_pr_action == "land"` (the `aggregate-pr land` command).
  This note covers the `state == "settling"` branch specifically: the
  resume path reached when a prior `land` crashed after
  `_settle_aggregate_stack` wrote `'settling'` and `landed_merge_sha` but
  before member settlement finished.
- **State change and side effects.** Unchanged from before this fix: on
  a successful resume, `_settle_aggregate_stack` fans the recorded
  `landed_merge_sha` out to the stacked members' review rows. What is new
  is a read-only comparison inserted before that call: `row["revision"]`
  (still the value `finalizing` left behind -- neither of
  `_settle_aggregate_stack`'s UPDATEs touches `revision`) is compared
  against `expected_revision` when the caller supplied one. On mismatch,
  the branch raises before calling `_settle_aggregate_stack` again, so no
  row changes.
- **Identity and revision checks.** `aggregate_pull_requests.revision`,
  the same optimistic-concurrency column the `finalizing` branch already
  checks. This closes the gap where a resumed `land` was the one state a
  caller's `--expected-revision` could not protect.
- **Retry and recovery.** Re-running `aggregate-pr land` with the correct
  `--expected-revision` still resumes and reaches `closed` normally; the
  fix only changes what happens when the supplied revision is stale.
  Since `_settle_aggregate_stack` never advances `revision`, the correct
  value is exactly what `finalizing` last set, so this is a real,
  supported clearing path, not a fail-closed dead end.
- **Refusal behavior.** Typed reason `AggregatePrRevisionStale`, zero
  writes -- verified by `world.snapshot()` equality before/after the
  refusal and `world.github.merge_calls` not growing (the GitHub merge
  itself already happened in the earlier, crashed attempt; the refusal
  makes no new GitHub call).
- **Test.** `test_land_honours_expected_revision_while_resuming_from_settling`
  in `tests/test_aggregate_land.py`: drives a crash inside
  `settle_stacked_members` to leave the row `settling`, then re-runs
  `land` with a stale revision (zero-write refusal, asserted), then with
  the correct revision (resumes to `closed`).

## Item 4 -- `land`'s PR-binding check now compares `base_repository`

- **Entry point.** Same as above: `ReviewService.land_aggregate()`, the
  PR-binding check performed before `land` makes its own GitHub call.
- **State change and side effects.** No new writes. The existing
  `head_ref` / `base_ref` / `repository` / `head_repository` comparison
  against the fetched `PullRequest` gains one more clause,
  `pull.base_repository != repository`, matching the same comparison
  INFRA-403's convergence check already performs in
  `GitHubClient.merge()` (`src/hermes_orchestrator/github.py`, guarded
  adapter: `if pull.head_repository != repository or
  pull.base_repository != repository: raise MergeBlocked(...)`). This
  candidate reuses that exact clause shape (plain string inequality
  against the same `repository` value -- there is no repository-string
  normalization helper anywhere in the codebase to diverge from) rather
  than inventing a second one.
- **Identity and revision checks.** `base_repository` on the fetched
  `PullRequest`, compared against the designation's own `repository`
  identity -- the same identity the pre-existing `repository` and
  `head_repository` clauses already check, just on the base side too.
- **Retry and recovery.** Once the base-repository mismatch is corrected
  upstream (or was a bad read), re-running the identical `aggregate-pr
  land` command lands normally -- no separate recovery path needed.
- **Refusal behavior.** Typed reason `AggregatePrHeadDrift` (the same
  type the other three binding clauses already raise), zero writes,
  before any GitHub call -- verified by `world.snapshot()` equality and
  `world.github.merge_calls == []`.
- **Test.** `test_land_refuses_a_base_repository_mismatch_with_zero_writes`
  in `tests/test_aggregate_land.py`: injects a `base_repository` mismatch
  via the `OriginGitHub` test double (its `_pull()` now reads
  `entry.get("base_repository", REPOSITORY)` instead of a hardcoded
  value), asserts the zero-write refusal, then clears the mismatch and
  asserts the identical command lands normally.
