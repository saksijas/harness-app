# INFRA-428 slice D — name the holder when git refuses a worktree operation

Slice D of the decomposition in `docs/infra-428-diagnosis.md` (§"Slice D"), on
top of slice A (`b7bd1880`). **Error path only.** Nothing that succeeded before
changes: no new refusal, no new check, no new durable state, no change to any
derived path, and the only production lines that execute on a success path are
the `already_occupied = path.exists()` sample and one extra `try:` in
`prepare_issue_worktree`.

---

## The defect, exactly

`git.py`'s `WorktreeGit._run` was:

```python
    def _run(self, args: tuple[str, ...], cwd: Path) -> GitResult:
        result = self._runner.run(args, cwd)
        if result.returncode != 0:
            raise GitError(
                f"git {args[1]} failed with exit code {result.returncode}"
            )
        return result
```

`GitResult.stderr` is captured and then **discarded**, so every failure of every
worktree operation reads identically. On 2026-09-21 `target-issue INFRA-479
--branch prep/infra-445-slice-d-exclude` failed twice with a bare `git worktree
failed with exit code 128`; git itself had named both the cause and the holding
checkout, and the Coordinator had to find and remove that worktree by hand.

It was worse than unreadable on the `target-issue` path: `prepare_issue_worktree`
raised a raw `GitError`, `compose_issue_target` catches only
`IssueWorktreeRefused` and `ValueError`, and the `target-issue` CLI catches only
`IssueTargetingRefused` — so the `GitError` escaped all three as a traceback
rather than a refusal.

---

## What changed

### 1. `git.py` — the failure carries git's own account

`failure_detail(result)` is a new module-level helper: `stderr` (or `stdout` when
stderr is empty), whitespace-collapsed to one line and bounded at 400 characters
— the same bound `push_with_lease` has always used. `_run` now raises
`f"git {args[1]} failed with exit code {rc}: {detail}"`, falling back to the old
text verbatim when git said nothing.

**Secrets.** `_run` also carries `git push` and `git fetch`, whose failures echo
the remote URL back; a remote configured with an embedded token would otherwise
put that token into an exception message and from there into a log. Paths are
kept verbatim — they are the whole point of this slice — but any
`scheme://userinfo@` in git's output is rewritten to `scheme://<redacted>@`
(`_URL_USERINFO`). The one other site that already echoed a push failure
verbatim, `push_with_lease`, was routed through the same helper — the same 400
bound, the same prefix, now redacted. One deliberate difference there: it used to
concatenate `stdout + stderr`, and now takes stderr and falls back to stdout only
when stderr is empty. `git push` writes its rejections to stderr, so the detail
is the same in practice; the change is recorded here rather than left implicit.
No test asserted on that text (`GitPushRefused` appears nowhere in `tests/`).

### 2. `git.py` — `worktree_holder_of(repo_path, branch)`

Reads `git worktree list --porcelain` and returns the `Path` of the registered
worktree whose record carries `branch refs/heads/<branch>`, else `None`.

**It reads the registry, not git's prose.** This is not a preference: probing the
real messages showed git says *`'<branch>' is already used by worktree at
'<path>'`* on this host's git and *`'<branch>' is already checked out at
'<path>'`* on others. Scraping either sentence would have been version- and
locale-dependent. The registry is also the exact thing `git worktree add`
refuses against.

Any failure of the probe itself returns `None` (broad `except Exception`). It
runs only on an error path, to add detail to a refusal that is being raised
anyway; a probe that cannot answer must never replace or mask the original
failure.

### 3. `git.py` — `_worktree_add`, used by both branch-taking adds

`worktree_add_branch` and `worktree_add_new_branch` (the only two callers are
`worktrees.py:588` and `:596`) now go through one helper that, on failure,
re-raises `WorktreeBranchHeld` — a new `GitError` subclass carrying `.branch` and
`.holder` — **only when all three hold**:

1. the requested path did **not** already exist before the call;
2. the registry names a holder for the branch;
3. that holder is not the requested path itself (compared via `resolve()`, since
   `git worktree list` reports the real path and macOS `/tmp` is a symlink).

Anything else propagates as the plain `GitError` with its own stderr.

Condition (1) was **found by probing, not designed**: an add onto a path that
already exists fails with git's `'<path>' already exists` whatever the branch is
doing, and the branch will commonly be held somewhere — `main` is always held by
the primary checkout. Without the guard, that failure was reported as a held
branch and printed a `worktree remove` for a checkout that was not the obstacle
and that nobody should remove. `worktree_add_detached` is untouched: it takes a
sha, not a branch, so it has no holder to name.

### 4. `worktrees.py` — one conversion point, not three catch arms

The materialization block of `prepare_issue_worktree` is wrapped once:

* `IssueWorktreeRefused` (from `_prove_registered_checkout`) re-raises unchanged;
* `WorktreeBranchHeld` becomes an `IssueWorktreeRefused` naming the issue, the
  lane path, the git-level message, and `holder_disposition_hint(project_key)`;
* any other `GitError` becomes an `IssueWorktreeRefused` carrying its own cause.

Converting here rather than adding a `GitError` arm at each of the three call
sites keeps one conversion point, and covers the `git fetch` in the same block —
which had the identical escape problem and is not mentioned in the diagnosis.

### 5. Call sites — already consistent, verified rather than edited

| Call site | Before | After |
| --- | --- | --- |
| `issue_targeting.py:1926` (`compose_issue_target`, the `target-issue` path) | `except IssueWorktreeRefused` only, so a `GitError` escaped as a traceback | the failure IS an `IssueWorktreeRefused` now, so it becomes `IssueTargetingRefused` and the three CLI handlers (`cli.py:15920`, `:23622`, `:23703`) print it as a refusal |
| `cli.py` `reconcile --bind-issue-lane` (diagnosis's `:25745`, now `cli.py:26080`) | `except Exception` → printed | unchanged; prints the better message |
| `cells.py:5568` (idle activation binding) | `except Exception` → printed, issue stays queued | unchanged; prints the better message |
| `worktrees.py:588` / `:596` | raised raw | the conversion point |

No handler was added anywhere. The diagnosis named `cli.py:23571` as the
`target-issue` handler; on this base that line is the `worktree-cleanup`
dispatch, and the real `target-issue` handlers are `cli.py:23622` (harness lane)
and `cli.py:23703` (development lane). Both already catch
`IssueTargetingRefused`, which is why no CLI edit was needed.

---

## What the new messages say

> **Superseded by INFRA-490 correction e93e66e1.** The git layer now names
> the holder ONLY, with no clearing command, and the route is chosen solely by
> `holder_disposition_hint`, on the `target-issue` path and the
> `scratch-worktree add` path alike. Paths in printed commands are
> shell-quoted, and the report/reclaim commands are spelled through
> `command_names.render`. The messages below are the current ones.

Held branch, git layer (`WorktreeBranchHeld`):

```
branch 'prep/infra-445-slice-d-exclude' is already checked out in the worktree
at /private/tmp/.../scratchpad/wt445d, so it cannot also be checked out at
/private/tmp/.../lane. git reported: git worktree failed with exit code 128:
Preparing worktree (checking out 'prep/infra-445-slice-d-exclude') fatal:
'prep/infra-445-slice-d-exclude' is already used by worktree at
'/private/tmp/.../scratchpad/wt445d'
```

Held branch, harness layer (`IssueWorktreeRefused`, and via
`compose_issue_target` the `target-issue` refusal). This caller cannot
classify the holder, so it names the report and the route for each row:

```
issue 'INFRA-479' lane cannot be created at <lane path>: <the above> Which route
clears it depends on who owns the holder -- run `hermes-orchestrator
worktree-cleanup --project agent-orchestration --report`: an `issue` or `child`
row is another lane's checkout, never removed by hand and cleared by finishing
or cancelling that work, which queues the cleanup `hermes-orchestrator
worktree-cleanup --project agent-orchestration` drains; `hermes-orchestrator
worktree-cleanup --project agent-orchestration --report` shows its lease; a
`scratch` row made by `scratch-worktree add` is retired by `hermes-orchestrator
scratch-worktree remove --project agent-orchestration --name wt445d`; a
`protected` row is never removed, and that branch has to be checked out
somewhere else; only a hand-made checkout (a path the report does not list, or
lists as `scratch` outside the scratch root) is cleared by `git -C <repo> worktree
remove -- /private/tmp/.../scratchpad/wt445d`.
```

`scratch-worktree add` classifies the holder first (a live lease of any
project, then the protected set, then a packet, then the scratch root) and
prints only that holder's route, e.g. for a leased lane: "The holder is a
leased issue lane; never remove it by hand. It is cleared by finishing or
cancelling that work ...".

Unrelated failure — same code path, no relabelling:

```
issue 'INFRA-9' lane cannot be created at <lane path>: git worktree failed with
exit code 128: Preparing worktree (checking out 'feature/infra-9') fatal:
invalid reference: origin/main
```

---

## Which command clears which case

The operator rule is that every fail-closed state has a clearing command that
actually clears it. A holder can be owned four different ways and they do not
share a route, so the refusal does not guess: it names the route for the case it
can see, plus the one read-only command that says which case you are in.

| Case | What the refusal names | Why that one |
| --- | --- | --- |
| Holder is a hand-made checkout nothing owns (the 2026-09-21 case) | `git -C <repo_path> worktree remove -- <holder>` (shell-quoted) | It is the only thing that clears it. Nothing in the harness owns it: it has no `worktree_leases` row and no `worktree.cleanup_candidate` event, so `worktree-cleanup`'s untracked sweep never nominates it (diagnosis §4). This is exactly what the Coordinator ran by hand. No `--force` advice (INFRA-490 D-2). |
| Holder is a checkout `scratch-worktree add` made (slice C; INFRA-490 M-2) | `hermes-orchestrator scratch-worktree remove --project <p> --name <holder folder>` | Not raw git: `remove` checks the work is pushed and journals the reclaim. |
| Holder is another lane (`issue` / `child` in the report) | finish or cancel that work, which queues the cleanup that `hermes-orchestrator worktree-cleanup --project <p>` drains | Removing a live lane's checkout by hand orphans its lease. `reclaim_requested` drains the lease row's cleanup REQUEST queue, so it clears the lane once — and only once — the work that owns it is done. |
| Holder's directory is **gone** but its registry entry is not (deleted without a prune) | `git -C <repo_path> worktree prune` | `git worktree remove` answers `is not a working tree` there and clears nothing, so naming it would be a command that does not work. The discriminator is `holder.exists()`, checked at refusal time. |
| Holder is `protected` (`repo_path`, `lead_cwd`, the main working tree, anything under the state dir) | nothing removes it; the branch has to be checked out somewhere else | `_worktree_cleanup_command`'s report never calls these eligible and the sweep would never act on them; a refusal that told an agent to remove the primary checkout would be worse than the bare exit code. |
| Which of the four applies | `hermes-orchestrator worktree-cleanup --project <p> --report` | Strictly read-only. It lists every live lease of the project plus every registered git worktree no lease names, each classified `protected`/`issue`/`child`/`scratch` with its owning obligations — the one existing surface that answers the question, so this adds no new command. |

`tests/test_worktrees.py::test_the_named_clearing_command_actually_clears_it`
proves the first row rather than asserting it: it runs the exact argv the refusal
spells out and then makes the same `prepare_issue_worktree` call succeed.

---

## Tests

All of them drive **real git in temporary directories**. The behaviour is
produced by git's own worktree registry, so a runner double would prove the
double.

`tests/test_git.py` (8 new):

* `test_worktree_holder_of_reads_the_registry_not_gits_prose` — the holding path
  for a held branch, `None` for an unheld one and for one that does not exist.
* `test_an_already_checked_out_branch_names_the_holder_and_no_clearing_command`
  (renamed by INFRA-490 correction e93e66e1)
  — the 2026-09-21 reproduction: branch A held in a scratch checkout, add in B.
  Asserts the holder path, that no `worktree remove`/`prune` command is in the
  git-layer message, that
  git's own `fatal:` and exit code survived, and that nothing was created at the
  requested path.
* `test_a_held_branch_is_named_on_the_new_branch_add_too` — the `-b`
  (first-assignment) path is covered too, not just the reuse path.
* `test_an_unrelated_worktree_failure_surfaces_its_own_stderr` — **the
  not-mislabelled test.** Occupied path, branch held nowhere: plain `GitError`,
  git's `already exists` present, holder sentence absent.
* `test_an_occupied_path_is_not_blamed_on_the_branchs_holder` — the harder half
  of the same requirement: occupied path **and** the branch genuinely held
  elsewhere (`main`, by the primary checkout). Still the plain failure.
* `test_a_stale_holder_names_prune_because_remove_would_not_clear_it` — a
  holder whose directory was deleted without a prune: `holder_disposition_hint`
  names `git worktree prune`, not `worktree remove`, and the test then runs that
  command and proves the same add succeeds.
* `test_a_failed_run_carries_gits_own_stderr` — the general `_run` improvement,
  through `worktree_remove` rather than `worktree add`.
* `test_a_failure_detail_never_carries_url_credentials` — a failing push whose
  stderr contains `https://x-access-token:<token>@github.com/…`: the token is
  gone, `https://<redacted>@github.com/o/r/` and git's `403` remain.

`tests/test_worktrees.py` (3 new):

* `test_a_held_lane_branch_refuses_with_the_holder_and_both_clearing_routes` —
  real `prepare_issue_worktree`: typed `IssueWorktreeRefused`, holder path, git
  command, `worktree-cleanup --project demo --report`, git's own `fatal:`, and
  no lane materialized.
* `test_the_named_clearing_command_actually_clears_it` — the operator rule,
  proven.
* `test_an_unrelated_git_failure_becomes_a_refusal_carrying_its_own_cause` — a
  missing `origin/main` is a refusal carrying git's own stderr, with no holder
  sentence and no `worktree-cleanup` hint.

`tests/test_issue_targeting.py` (1 new):

* `test_target_issue_refuses_naming_the_holder_instead_of_a_bare_git_error` —
  real git with a real `origin`, real `WorktreeGit`, through
  `compose_issue_target`: `IssueTargetingRefused` (not an escaping `GitError`)
  naming the holder and both clearing routes, with `_write_counts` proving zero
  writes.

One assertion was deliberately weakened after probing: the tests do **not**
assert on git's English `already checked out` / `already used by worktree`
wording, only on the exit code and `fatal:`. An earlier draft asserted
`"already checked out" in message` and passed by accident — git's actual
sentence here is `is already used by worktree at`, and the substring matched the
unrelated `Preparing worktree (checking out '…')` progress line. That accident
is the case for reading the holder from the registry.

## Out of scope, named

* **Making a scratch worktree owned and reclaimable** is slice C (a
  `scratch_root`, a supported creation command, and the
  `worktree.cleanup_candidate` event that admits it to the existing sweep).
  Slice D is the safety net the diagnosis calls it: it makes the failure
  legible and clearable, not impossible.
* `cli.py:9476` and `emission.py:1529` have their own private `_run` helpers
  with the same discarded-stderr shape. They are not worktree operations and no
  observed cost points at them; left alone rather than widened into a
  refactor.
