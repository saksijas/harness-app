# Deliver's prompt strings

Core's own sentences that `workflow/prompting.py` put into Deliver's
prompts (removed from it in 031 Task 14). Reference only: nothing loads
this file.

## FIXUP_KINDS

The fix-up step's one instruction per freeze refusal (`fixup-v1`'s `$instruction`).

### `dirty`

Commit the changes that belong to the task and remove the rest, so that `git status` shows a clean tree (files under `.switchboard/` do not count).

### `detached`

HEAD is detached. Check out the task branch again and make sure every commit of the task is on it.

### `wrong_branch`

A different branch is checked out. Check out the task branch again and make sure every commit of the task is on it.

### `empty`

The task branch has no commit since its base. Commit the work on the task branch.

### `conflicts`

The task branch conflicts with the target. Integrate the target commit named above into the task branch: rebase onto the target and resolve every conflict.

### `status_timeout`

Core could not check the worktree because `git status` did not finish in time: the worktree holds too many files. Delete generated files (or add them to .gitignore), commit the work on the task branch, and make sure `git status` is clean and quick.

### `objects`

Core could not verify the objects of the task branch: an object's content does not match its id, or one is missing. Never write inside .git yourself. Recreate the task's commits from the files: save your changes outside .git, reset the task branch to the target commit named above, re-apply the changes and commit them with git.

### `linear_refs`

Commit messages must not reference other Linear issues: Linear's GitHub integration would link (or close) them. Reword the task's commits so no message names a Linear issue other than this delivery's own (the identifiers are listed in the reason), keeping the changes the same, and leave the task branch checked out with a clean tree.

### `github_refs`

Commit messages must not close GitHub issues: GitHub closes an issue named after a closing word (close, fix, resolve) when the commit lands on the default branch. Reword the task's commits so no message uses a closing word with an issue reference (the issues are listed in the reason; plain mentions such as 'see #7' are fine), keeping the changes the same, and leave the task branch checked out with a clean tree.

## FIXUP_CONFLICTS_PUSHED

The `conflicts` instruction for a branch already on GitHub.

The task branch conflicts with the target. Integrate the target commit named above into the task branch: the branch is already on GitHub: merge the target in, never rewrite pushed commits, and resolve every conflict.

## CORRECTION_SOURCES

Who sent a build back (`correction-v1`'s `$source`).

- `review`: the independent review
- `validation`: Core's validation of the required commands
- `agent_config`: the operator, who denied the change to agent or CI configuration
- `exfil_scan`: the operator, who sent the change back after the pre-PR scan found a possible secret or data leak

## DELTA_KINDS

The re-review's instruction per delta kind (`rereview-v1`'s `$delta_kind`).

### `semantic`

The delta changes code: replay the review only over the changed paths.

### `administrative`

The delta changes documentation or other administrative files only: do not replay a semantic review; check only the prior packets.
