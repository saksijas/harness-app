# INFRA-484 candidate notes: three unfenced writes

Written against `docs/review-contract.md` sections 1 and 2. Two
operations change (the exclusion rebuild's two writes, and
`push_new_branch`). The third item, the `land` window for a project with
no merge obligation, is declared out of scope below with the reason.

## 1. Exclusion rebuild writes are checked compare-and-set

`src/hermes_orchestrator/merge.py`, `AggregatePrCoordinator.exclude_in`
(the intent journal) and `AggregatePrCoordinator._reconcile_exclusion_in`
(the head record).

### 1a. `exclude_in`: journalling the rebuild intent

- **Entry point.** `hermes aggregate-pr exclude` (`cli.py`) ->
  `AggregateExcluder` (`aggregate_exclusion.py`) `_commit` ->
  `AggregatePrCoordinator.exclude_in`, on the one `BEGIN IMMEDIATE`
  transaction that also runs `ReviewService.rework_approved_unmerged_in`.
- **State change.** Unchanged in the success case: ledger row
  `'stacked' -> 'excluded'`, `reviews.stack_state` cleared, the rebuild
  journalled as a `'pending'` intent on `aggregate_pull_requests`, the
  `aggregate_pr.member_excluded` receipt, then (after commit) the leased
  push.
- **Identity check.** The intent UPDATE was already guarded on
  `project_key`, `revision` and `intent_state = 'none'`; its rowcount was
  never read. It now must be exactly 1, like the member move and mirror
  clear directly above it.
- **Refusal.** `AggregatePrRevisionStale` ("... changed before the
  exclusion rebuild <sha> could be journalled; nothing was written. Re-read
  its revision and run aggregate-pr exclude again"), the same type and
  wording as the function's own designation re-read refusal. Raising inside
  the transaction rolls back the ledger move, the mirror clear and the
  rework, and happens before the push, so nothing is written or pushed.
- **Retry/recovery.** Re-run `aggregate-pr exclude`. The test shows the
  identical uncontested command then succeeds.

### 1b. `_reconcile_exclusion_in`: recording the pushed rebuild

- **Entry point.** `AggregatePrCoordinator.reconcile`, reached from
  `hermes aggregate-pr reconcile` (`cli.py`), from `aggregate-pr exclude`
  (pre-flight, and the post-push recording pass) and from
  `aggregate-pr integrate` (`aggregate_integration.py`).
- **State change.** Unchanged in the success case: `head_sha` = the
  rebuilt head, `revision + 1`, intent cleared.
- **Identity check.** Already guarded on `intent_state = 'pending' AND
  intent_head_sha = <the head just proven>`; the rowcount must now be 1.
- **Refusal.** `AggregatePrRevisionStale` ("... changed before it could be
  recorded; nothing was written. Run aggregate-pr reconcile again"). The
  intent stays `'pending'` and keeps fencing `prepare`/`finalize`/`release`
  as the docstring requires. The CLI already maps this type to its typed
  JSON refusal and exit 1.
- **Retry/recovery.** The next `aggregate-pr reconcile` (or `exclude`
  replay) records it. The test shows this.

### Cases (section 2)

- **Competing mutation.** Tested for both writes. These run under
  `BEGIN IMMEDIATE`, so a second connection cannot commit between the read
  and the write at all: it gets `database is locked`. A zero-row result
  therefore needs the guarded column to move inside the holder's own
  transaction. The tests force exactly that through the real CLI:
  - `test_an_exclusion_journal_that_misses_refuses_with_zero_writes`: a
    second connection installs a trigger that fires on `exclude_in`'s
    mirror clear, which comes after its designation read and before the
    journal, and advances `revision`. The test asserts the typed refusal,
    a whole-table snapshot equal to the one before, an unchanged origin
    head, no leftover scratch worktree, and a clean re-run.
  - `test_an_exclusion_record_that_misses_refuses_with_zero_writes`: after
    a crash that follows the push, `_prove_remaining_ledger`, the last
    call before the record, is wrapped so that a competing re-journal
    moves `intent_head_sha` on the transaction's own connection. The test
    asserts the typed refusal, an unchanged snapshot, the intent still
    pending, and that the next reconcile completes the record.
- **Normal success / replay / interrupted external action / follow-on.**
  Behaviour is unchanged. The existing tests in
  `tests/test_aggregate_exclude.py` stay green. Nothing new was added
  because the success path writes exactly what it did before.
- **Stale input.** Skipped: the `--expected-revision` refusal is decided
  earlier and is unchanged (covered by
  `test_a_stale_revision_and_a_non_member_refuse_with_zero_writes`).

## 2. `WorktreeGit.push_new_branch` is leased on absence

`src/hermes_orchestrator/git.py`.

- **Entry point.** `hermes aggregate-pr open` ->
  `IntegrationBranchOpener._seed` -> `_push_seed`
  (`aggregate_integration_open.py`), after the `remote_head` probe answered
  "absent". This is the only caller.
- **State change.** One remote ref is created. The argv is now
  `git push --force-with-lease=refs/heads/<branch>: -- <remote>
  <sha>:refs/heads/<branch>`. The empty expected value asks the server to
  check atomically that the ref does not exist. The lease never forces: it
  only narrows what a plain push accepts. Before this change, a ref created
  after the probe at an ancestor of the seed was silently fast-forwarded.
  Now any existing ref (an ancestor, a different seed, the same commit)
  rejects the push.
- **Identity check.** "The ref must not exist", checked by the server.
- **Refusal.** A nonzero push exit raises `GitError` through `_run`, as
  before. `open` maps it to `IntegrationBranchRefused` ("could not be
  seeded"). No row is written, because the push comes before any durable
  write, and the remote ref is untouched.
- **Retry/recovery.** Re-run `aggregate-pr open`. Its probe now sees the
  ref and applies the existing adopt-or-refuse rule: an empty seed of this
  base is reused, and a foreign commit is refused with
  `IntegrationBranchRefused`.
- **Tests** (`tests/test_git.py`, real bare remote):
  `test_push_new_branch_argv_leases_on_absence` (exact argv),
  `test_push_new_branch_creates_an_absent_branch` (success),
  `test_a_ref_created_after_the_probe_at_an_ancestor_rejects_the_push`
  (probe says absent, then the ref is created at the seed's parent, which a
  plain push would fast-forward; the push is rejected and the ref is
  unchanged), and `test_a_branch_already_at_a_different_seed_rejects_the_push`
  (the existing "different seed is rejected" behaviour). All of
  `tests/test_aggregate_integration_open.py` stays green.
- **Skipped cases.** Replay and interrupted action are unchanged:
  `open`'s crash-after-seed test still passes because the replay probes
  and adopts, and never re-pushes. There is no follow-on transition for a
  git call.

## 3. `land` window for a project with no merge obligation: out of scope

**Decision: not fixed.** No small fence built on an existing identity
check closes the window.

**The window.** `ReviewService.land_aggregate` (`reviews.py`) reads the
designation (`'finalizing'`, `revision`, `finalized_head_sha == head`) and
then calls `AggregateMergeGate.prove`. For a project whose
`_default_merge_obligations` is empty (CI policy not `'circleci'` and no
preview provider), `prove` returns `None`. No `'merging'` intent is
consumed, and `land` goes straight to `IntegrationMerge.merge_approved`
-> `GitHubClient.merge`, whose `MergeEffectJournal.claim` (`github.py`) is
the first durable fence. Between the designation read and that claim,
`aggregate-pr exclude` (`exclude_in` -> `_reopen_integration_in`) and
`aggregate-pr redesignate` (`_redesignate_integration_in` ->
`_reopen_integration_in`) consult only `_land_in_flight_in`. That check
looks for a `'merging'` intent or a land effect row, and neither exists
yet, so both are allowed to reopen the designation.

**What already bounds it.** The merge PUT carries
`expected_head_sha = head`. An `exclude` whose rebuilt head has been
pushed therefore makes GitHub refuse the merge. `land` then raises
`AggregateLandRefused(code="merge_blocked")` and nothing merges. Once the
claim exists, `exclude`/`redesignate` refuse.

**What remains.** GitHub can still merge `head` when either of these
lands inside the window: `redesignate` (it withdraws finalization without
moving the head), or an `exclude` that has committed but not yet pushed.
The durable row then says `'accepting'` while the pull request is merged.

**Why this is out of scope.**
- Closing the window needs the designation's `revision`/`state`
  compare-and-set to commit in the same transaction as the merge-effect
  claim. That claim lives inside `GitHubClient.merge` in `github.py`, two
  layers below `land_aggregate`, behind `IntegrationMerge.merge_approved`.
  Threading a designation precondition through that path is a
  cross-module interface change, not a small fence.
- A re-check of the designation in `land` just before `merge_approved`
  would only narrow the window, not close it. Section 5 of the review
  contract counts a guard like that as a finding.
- The other option is to have `land` always consume a `'merging'` gate
  intent, even with zero obligations. That changes gate policy, and it is
  the question the issue itself raises: should a project with no merge
  obligation reach `aggregate-pr land` at all? That decision belongs to the
  lead or operator, not to this candidate.

**Who can reach it.** Only an operator or Reviewer running
`hermes aggregate-pr land` (`cli.py` -> `ReviewService.land_aggregate`)
on a project whose CI policy is not `circleci` and whose `preview` is
`none`, while `hermes aggregate-pr exclude` or `hermes aggregate-pr
redesignate` runs concurrently on the same designation. No daemon tick
drives `land`, `exclude` or `redesignate`.

## Caveats

- In the same file, `_record_member_in`'s head-advance UPDATE and
  `_resolve_unlanded_intent_in`'s intent clear also ignore rowcount. The
  issue did not name them, and they are left as they are.
- The competing-mutation tests inject the mutation inside the holder's
  transaction (a trigger, or a wrapped call). As explained above, a
  concurrent second connection cannot interleave under `BEGIN IMMEDIATE`,
  so both guards are defence-in-depth against divergence within the
  transaction.
