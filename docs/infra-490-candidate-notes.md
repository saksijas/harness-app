# INFRA-490 candidate: INFRA-428 slices B, C and D, integrated

INFRA-490 carries INFRA-428 slices B to E. Slice A was accepted against
INFRA-428 and landed on main as a squash (`a73e62ee`). This candidate
combines three slices on branch `prep/infra-428-slice-b`:

- slice B (the review lane's checkout under the project folder);
- slice C `e319b464` (Builder scratch under an owned, reclaimable root);
- slice D `870b07bc` (a refused worktree operation names its holder).

It also folds in the critique of C and D (2026-09-22). Slice E, the live
lead checkout move, is not part of this candidate.

Each slice's own notes are still in the tree and remain the detailed
record:

- `docs/infra-428-slice-b-notes.md`
- `docs/infra-428-slice-c-notes.md`
- `docs/infra-428-slice-d-notes.md`

This file covers only what changed when the slices were combined, and how
each critique finding was handled.

## Integration

- `origin/main` was already merged into slice B.
- Merging C and then D was textually clean. The `tests/test_config.py`
  conflict the critique predicted did not occur, because slice B had
  already merged slice A's own commit (`b7bd1880`).
- No test names are duplicated.
- The combined tree was checked before any fix. With the new tests
  deselected, the targeted suite gave `2 failed, 1828 passed`. The 2
  failures are the known pre-existing failures on `origin/main`.

## What each slice delivers (acceptance on INFRA-490)

| Slice | Acceptance | Evidence in this candidate |
| --- | --- | --- |
| B | The review lane resolves under the project root. | `ProjectConfig.review_lane_cwd`, `ensure_lane_checkout(lane_label="review")`, and the `review_cwd` protected slot. This is a production no-op until `worktree_root` is configured. The live lease is an operator step (see slice B notes). |
| C | A scratch worktree has a recorded owner and is reclaimable by the standing cleanup. | `scratch-worktree add\|remove`. A `worktree.cleanup_candidate` nomination is reclaimed by the INFRA-386 sweep once the checkout has work of its own contained in the integration branch (`test_a_nominated_scratch_checkout_is_reclaimed_by_the_ordinary_sweep`). The sweep changed in one place: it defers `no_new_work` while a scratch checkout is still at the head it started at (correction e93e66e1 below). |
| C | `aggregate-pr integrate` no longer builds in the system temp dir. | It now uses `state_dir/integration-worktrees`, the same root its two siblings use (operator decision below). |
| D | A refusal names the holding worktree and the exact command that clears it. | `WorktreeBranchHeld` plus `holder_disposition_hint`. For a scratch holder, the hint names `hermes-orchestrator scratch-worktree remove --project P --name <folder>`. |

## Fixes folded in after the critique

### One obligation check in `scratch-worktree remove` (C-1, C-2, C-3)

`_scratch_remove_obligation_refusal` calls
`WorktreeCustodian.report_remaining(project, git_worktrees=(match,), protected=protected)`.
This is the same read the untracked sweep asks before it removes anything.

`remove` now removes a path only when both of these hold:

- the path's row is `state == 'untracked'`;
- the row has no obligation (`process_active`, `live_process`,
  `packet_pending`, `ports_unavailable`).

Every other case is refused, and the refusal names why:

| Case | Refusal |
| --- | --- |
| A leased lane | Names its issue, lease id and lease state, and the route that clears it. |
| An obligation | Names each obligation's kind, identity and detail. |
| A path leased to another project, or named only by a reclaimed lease row (the report omits both) | Refused as "not an untracked worktree of P". |
| No custodian is composed | Refused as "worktree cleanup is unavailable". |

Real-git tests in `tests/integration/test_worktree_cleanup.py`. Each one
failed before the fix, with `rc=0` and the checkout deleted:

- `test_scratch_remove_refuses_a_symlink_to_a_leased_issue_lane` (C-1)
- `test_scratch_remove_refuses_a_leased_lane_when_scratch_equals_the_issue_root` (C-2)
- `test_scratch_remove_refuses_while_a_process_lease_is_bound_inside` (C-3)

### Cross-slice collisions (M-1, M-2)

- **M-1.** `remove` builds its protected set with
  `review_cwd=project.review_lane_cwd`, as the report and the sweep do.
  `test_scratch_remove_protects_the_reviewer_checkout` failed before the
  fix (`rc=0`). The obligation check alone does not cover this case: the
  Reviewer checkout is untracked and has no obligation.
- **M-2.** `holder_disposition_hint(project_key, holder)` now routes a
  `scratch` row to `scratch-worktree remove --project P --name <holder folder>`.
  The command is spelled through `command_names.render`. A path the report
  does not list at all is a hand-made checkout, and it still goes to the
  raw `git ... worktree remove`. The assertion was added to
  `test_worktrees.py::test_a_held_lane_branch_refuses_with_the_holder_and_both_clearing_routes`.

### Important items (C-4, C-5)

- **C-4.** Every clearing command `scratch-worktree` prints is spelled
  through `command_names.render(...)`, which gives `hermes-orchestrator ...`.
  - **This does not follow the critique's suggested fix of bare `harness`.**
    `command_names`' module docstring (INFRA-394) records that on this
    host and on every seat, bare `harness` is the INFRA-341 bring-up
    script, which restarts the orchestrator. Printing it would swap one
    wrong program for a worse one.
  - Stage 5 flips `CLI_LAUNCHER`, and these messages will follow.
  - Test: `test_scratch_clearing_commands_name_this_cli_not_the_hermes_agent`.
- **C-5, scratch add.** `scratch-worktree add` catches `OSError` from
  creating the derived root. It refuses with "scratch root <p> cannot be
  created (<err>); nothing was created. Set worktree_root ... writable
  ..." and nominates nothing. Test:
  `test_scratch_add_refuses_an_uncreatable_root_with_a_clearing_step`
  (unwritable parent).
- **C-5, aggregate integrate.** `AggregateIntegrator.integrate` wraps the
  `mkdir` and `mkdtemp` of its scratch root. An `OSError` becomes the
  `AggregatePrConflict` the CLI already reports as a non-zero refusal.
  Test: `test_integrate_refuses_when_its_scratch_root_cannot_be_created`.
  It checks zero writes: the snapshot is unchanged, the founder branch
  has not moved, and no extra worktree exists.

## Operator decisions applied

| Decision | Applied as |
| --- | --- |
| D-1: keep `<worktree_root>/../scratch/<project>` | Kept. No layout validator. The obligation check above is what makes the colliding shape (`worktree_root` ending in `scratch`) safe for leased lanes. |
| D-2: aggregate-integrate checkouts | `scratch_root=settings.state_dir / "integration-worktrees"` in cli.py, matching the branch opener and the excluder. That location is protected by the state_dir rule and invisible to the sweep. `test_integrate_builds_its_combined_head_under_the_state_dir_root` pins the `mkdtemp` `dir`; before the change it was `<checkout>-scratch/demo`. |
| D-3: unconfigured default `~/<repo>-scratch/<project>` | Accepted as transitional, matching the legacy `~/<repo>-issue-*` lanes. |
| Slice D minors | The `--force` advice sentence was dropped from `WorktreeBranchHeld`. The malformed-URL redaction edge (D-3) and the stdout fallback (D-4) stay notes only. |

## Critique disposition

| Finding | Severity | Disposition | Where |
| --- | --- | --- | --- |
| C-1 symlink to a leased lane is deleted | Blocker | Fixed by the obligation check. The leased row is refused. | cli.py `_scratch_remove_obligation_refusal`, and its test |
| C-2 `worktree_root: .../scratch` makes scratch equal the issue root | Blocker (config) | Fixed by the same check. The derivation is kept (D-1). | Same |
| C-3 `remove` skips the sweep's obligations | Blocker | Fixed: `report_remaining` is asked, and any obligation refuses. | Same |
| C-4 clearing command runs the Hermes agent | Important | Fixed via `command_names.render`, which gives `hermes-orchestrator`, not `harness` (see above for why). | cli.py `_scratch_worktree_add` |
| C-5 bad derived root raises a traceback | Important | Fixed in scratch add and in aggregate integrate. | cli.py, aggregate_integration.py |
| M-1 `remove` does not protect the Reviewer checkout | Important | Fixed: `review_cwd` is added to the protected set. | cli.py `_scratch_worktree_remove` |
| M-2 D's hint sends a scratch holder to raw git | Important | Fixed: the hint names `scratch-worktree remove --name <holder folder>`. | worktrees.py `holder_disposition_hint` |
| D-2 `--force` advice for any holder | Minor | Fixed: the sentence is dropped. | git.py `_worktree_add` |
| D-3 redaction misses a raw `/` in a malformed URL's password | Minor | Note only (operator). Git anonymises well-formed URLs itself, and GitHub tokens contain no `/`. | This file |
| D-4 stdout fallback carries commit-hook output | Minor | Note only (operator). No hook prints secrets on this host. | This file |
| C-6 `remove` deletes ignored files | Minor | The success message now says so. No check was added. | cli.py `_scratch_worktree_remove` |
| C-7 nomination spelling differs from git's under a symlinked root | Minor | Fixed: the nomination stores `path.resolve()`. `test_a_scratch_root_reached_through_a_symlink_is_still_reclaimed` failed before the fix. | cli.py `_scratch_worktree_add` |
| C-8 AggregateIntegrator `scratch_root` wiring untested | Minor | Fixed as part of D-2, with a test that pins the root. | tests/test_aggregate_integrate.py |
| D-1 / D-2 / D-3 decisions | Decision | Applied as the operator decided (table above). | |

## Residuals, stated plainly

- **A symlink inside the scratch root that points at an untracked,
  unprotected, non-scratch checkout** (for example an operator's own
  extra worktree) can still be retired by `remove`. This needs all of
  the following to be true:
  - someone planted the symlink;
  - that checkout is clean;
  - its head is on the remote;
  - nothing is bound to it.

  So no work can be lost. A containment check was not added: the
  obligation check closes every case the critique found, and the
  operator rule is to add no check that is not needed.
- **In the D-1 colliding shape, `scratch-worktree add --name <repo>-issue-<ID>`**
  can occupy a future lane's path. `target-issue` then refuses with git's
  "already exists" (slice D does not blame a holder here), and
  `scratch-worktree remove` clears it. This is accepted with D-1.
- **No race protection beyond what the sweep has.** A process that
  attaches between the obligation read and `git worktree remove` is the
  same narrow window the sweep's docstring already records.

## Correction e93e66e1

Three Important packets from the Reviewer on `2e9b7a9d`. `origin/main` was
merged first (`ab11abe3`), so `2e9b7a9d` stays an ancestor.

### Packet 1: an untouched scratch checkout was reclaimed on the next tick

A new-branch `scratch-worktree add` starts at the fetched `origin/main`, so its
head is contained in the integration branch from the moment it exists. The
sweep read that as retention and reclaimed it on the next daemon tick.

- `scratch-worktree add` records `head_sha` (the starting head) in its
  `worktree.cleanup_candidate` payload.
- `_cleanup_candidate_paths` now maps each nominated path to the `head_sha` its
  latest nomination recorded. Packet nominations record none, so child scratch
  checkouts are unchanged.
- `_reclaim_untracked_worktrees` defers `no_new_work` for a clean checkout
  whose HEAD still equals that head. The check runs before the fetch. An
  untouched checkout is cleared by `scratch-worktree remove`.
- The earlier "unmodified sweep" claim is corrected in the slice table above.
- Tests: `test_an_untouched_scratch_checkout_survives_the_sweep_until_it_has_work`
  (real git) does an add then a sweep, which leaves the checkout in place
  (`no_new_work`). It then commits, pushes to `main` and sweeps again, and the
  checkout is reclaimed (`integration_contains`). The two existing
  reclaim tests now commit work before they push, because they had pushed an
  untouched head.

### Packet 2: the git layer printed a raw remove for any holder

- `WorktreeBranchHeld` names the holder and git's own stderr only. The raw
  `worktree remove` and `prune` sentences are gone from `git.py`.
- `holder_disposition_hint(project_key, holder, *, repo_path, holder_kind)` is
  now the only place that picks a route:

  | Holder | Route |
  | --- | --- |
  | Directory gone | `git -C <repo> worktree prune` |
  | `issue` or `child` | Never removed by hand. Finish or cancel the work, then `worktree-cleanup`. |
  | `scratch` | `scratch-worktree remove --name <folder>` |
  | `protected` | Never removed |
  | `unmanaged` | Raw `git worktree remove` |
  | `None` (unclassified) | The report, plus the route for each row |

- `scratch-worktree add` catches `WorktreeBranchHeld` and classifies the holder
  with `_branch_holder_kind`. The checks run in this order:
  1. a live lease of any project (three projects share one `repo_path`);
  2. the sweep's protected set;
  3. any packet naming the path;
  4. the project's scratch root;
  5. anything else is `unmanaged`.

  It then prints only that holder's route.
- `target-issue` (`prepare_issue_worktree`) has no database, so it passes no
  kind and gets the report-first text. In that text the raw remove applies
  only to a hand-made checkout.
- Every path in a printed command is `shlex.quote`d. That covers the hint and
  the `scratch-worktree remove` push advice.
- `HOLDER_REPORT_COMMAND` and `HOLDER_RECLAIM_COMMAND` are built with
  `command_names.render(...)`.
- The slice D notes are corrected (`docs/infra-428-slice-d-notes.md`).
- Tests:
  - `test_scratch_add_of_a_leased_lanes_branch_routes_to_the_lease_not_raw_git`
    (real git, a live lease). It checks for the lease route, no
    `worktree remove -- `, and the lease still `active`.
  - `test_scratch_add_of_a_scratch_holders_branch_names_scratch_remove`.
  - `test_the_named_clearing_command_actually_clears_it` now parses the
    printed command with `shlex.split` from a holder path that contains
    spaces (`wt 445 d`), then runs it.
  - The two `test_git.py` holder tests now say that the git layer prints no
    command, and that the prune route comes from the hint and actually clears
    the entry.

### Packet 3: a relocated Reviewer resumed into a missing directory

- `CmuxSurfaceReconciler._reconcile_lead` records a review-lane binding
  `lost` with reason `checkout_missing` when its resolved cwd is not a
  directory. It then attempts no launch and generates no launch material.
- The check covers the review lane only. Its checkout is the only lane
  checkout that a separate recovery provisions. Development and harness
  bindings behave as before.
- Tests:
  - `test_a_review_seat_whose_checkout_is_missing_is_lost_not_resumed`
    covers the migration case. `repo_path` exists and the configured review
    checkout does not. The result is lost with `checkout_missing`, no
    workspace, no resume, and no launch material.
  - `test_a_review_seat_whose_checkout_exists_is_still_resumed_there` is the
    control.
- **Where the packet is wrong about the code.** The packet expects the
  daemon's `ReviewSeatRecovery` tick to then provision the checkout and
  relaunch the seat. It will not, for two reasons:
  - `recover(adopt=False)` proves management through `managed_seat_session`.
    That requires an `active` lead cmux binding, so once the binding is lost
    the tick reports `seat_unmanaged` (review_seat_lane.py
    `managed_seat_session` and `recover`).
  - The existing `project_missing`/`profile_missing` losses already behave
    this way.

  The clearing command is `start-lane --project P --lane review` (`adopt=True`).
  It runs `ensure_checkout` and launches a fresh session. Recovering a
  `checkout_missing` binding automatically on the tick would change the
  opt-in proof that `roles status` shares, so it was not done here. This is
  an operator decision. Recommendation: accept the `start-lane` route.

### Each new test failed at `2e9b7a9d`

The test changes were applied to a throwaway worktree at `2e9b7a9d`, which was
then removed. Seven of the new or changed tests failed there:

- the untouched-sweep test reclaimed the checkout;
- the scratch-holder test got the raw git text;
- the checkout-missing test resumed the session;
- the two `test_git.py` tests found the git-layer command;
- the spaced-path test split the path.

The leased-lane test first failed on the new `state_dir` keyword. Without that
keyword it failed on its assertion: the raw git text, with no lease route.

## Verification

- After correction e93e66e1, the targeted suite (config, worktrees, git,
  issue_targeting, cells, review_seat_lane, cmux_surfaces, runtime,
  integration/worktree_cleanup, cli) gave `2 failed, 2100 passed`.
  The failures are the same two as below.
- Before the correction, the targeted suite (config, worktrees, git,
  issue_targeting, cells, review_seat_lane, runtime,
  integration/worktree_cleanup, aggregate_integrate, cli) gave
  `2 failed, 1837 passed`.
  Both failures are known pre-existing failures on `origin/main`:
  - `test_cli.py::test_orchestrator_workspace_ensure_reconciles_a_title_only_suffix_change`
  - `test_cli.py::test_candidate_ready_still_refuses_a_genuine_mismatch_after_partial_settlement`
- The 9 new tests were each run against the code before their fix and
  failed there.
- `ruff check` is clean on every changed `.py` file. No existing file was
  run through `ruff format`.
- No `candidate submit` was run.
