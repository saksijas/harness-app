"""013 Task 3 (spec 2026-11-04-013 D6): restack a branch onto a new base,
repo-side, as `git rebase --onto <new_base> <old_base> <branch>` would, but
without touching any worktree (M4S: the daemon never runs a worktree-writing
git command in a task worktree).

Each of the branch's own commits (`old_base..branch`, oldest first) is
replayed with `merge-tree --write-tree` and `commit-tree`, keeping its
author and message; the branch then moves with `update-ref` only if it is
still where it was read (compare-and-set). A merge commit on the branch, a
conflict or a branch that moved raises `Conflict` and moves nothing.
Blocking (git): call it from a thread.
"""

import os
from pathlib import Path

from switchboard.config import RepoConfig
from switchboard.core import worktrees
from switchboard.workflow import gitops

COMMITTER = {
    "GIT_COMMITTER_NAME": "Switchboard",
    "GIT_COMMITTER_EMAIL": "switchboard@localhost",
}
TIMEOUT = 60.0


class Conflict(Exception):
    """The restack could not be done; nothing moved. str is why."""


def _git(
    repo: RepoConfig, args: list[str], env: dict[str, str] | None = None
) -> tuple[int, str, str]:
    """`gitops._git_raw` with extra environment (the replayed commit's
    author and Core's committer): the same pin, safe flags, no global or
    system config and no merge drivers."""
    git_dir = repo.path.absolute() / ".git"
    worktrees.refuse_planted(git_dir, None)
    full = {
        **os.environ,
        **worktrees.NO_GLOBAL_GIT_CONFIG,
        **worktrees._pinned_env(git_dir, None, None),
        **(env or {}),
    }
    argv, full = worktrees.daemon_git(
        (), args, full, cwd=Path(repo.path), work_tree=None
    )
    return worktrees._run_bounded(argv, full, TIMEOUT)


def _out(repo: RepoConfig, args: list[str], env: dict[str, str] | None = None) -> str:
    code, out, err = _git(repo, args, env)
    if code != 0:
        raise Conflict(f"git {args[0]} failed: {(err or out).strip()[:300]}")
    return out.strip()


def _meta(repo: RepoConfig, sha: str) -> tuple[dict[str, str], str]:
    """The commit's author environment and its raw message."""
    fmt = "%an%x00%ae%x00%ad%x00%B"
    raw = _out(repo, ["show", "-s", f"--format={fmt}", "--date=raw", sha])
    name, email, date, message = raw.split("\x00", 3)
    env = {
        "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
        "GIT_AUTHOR_DATE": date, **COMMITTER,
    }  # fmt: skip
    return env, message


def _update_ref(repo: RepoConfig, branch: str, new: str, old: str) -> None:
    code, out, err = _git(repo, ["update-ref", f"refs/heads/{branch}", new, old])
    if code != 0:
        raise Conflict(
            f"{branch} moved while Core restacked it; nothing changed "
            f"({(err or out).strip()[:200]})"
        )


def replay_onto(repo: RepoConfig, branch: str, *, old_base: str, new_base: str) -> str:
    """Restack `branch` (see the module docstring); its new tip."""
    old_base, new_base = gitops._sha(old_base), gitops._sha(new_base)
    tip = _out(repo, ["rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}"])
    listed = _out(
        repo, ["rev-list", "--reverse", "--parents", f"{old_base}..{tip}"]
    ).splitlines()
    head = new_base
    for line in listed:
        sha, *parents = line.split()
        if len(parents) != 1:
            raise Conflict(
                f"{branch} has a merge commit ({sha[:12]}): restack it by hand"
            )
        code, out, _ = _git(
            repo,
            ["merge-tree", "--write-tree", "--name-only", "--no-messages",
             f"--merge-base={parents[0]}", head, sha],
        )  # fmt: skip
        if code == 1:
            files = ", ".join(out.split("\n")[1:6]).strip(", ")
            raise Conflict(
                f"replaying {sha[:12]} onto {new_base[:12]} conflicts: {files}"
            )
        if code != 0:
            raise Conflict(f"git merge-tree failed on {sha[:12]}")
        tree = out.split("\n", 1)[0].strip()
        env, message = _meta(repo, sha)
        head = _out(
            repo, ["commit-tree", tree, "-p", head, "-m", message.rstrip("\n")], env
        )
    _update_ref(repo, branch, head, tip)
    return head
