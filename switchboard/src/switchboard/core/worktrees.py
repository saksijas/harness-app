import os
import subprocess
from pathlib import Path

from switchboard.config import RepoConfig


class WorktreeError(Exception):
    pass


# Workers can write inside the repo's .git (sandboxed commits); the daemon must
# never execute anything from there as its own user: command-line -c beats the
# repo's .git/config, so a planted core.hooksPath / core.fsmonitor is ignored.
_SAFE = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")


def _git(repo: Path, *args: str) -> str:
    # .git itself stays group-writable, so a worker could also plant
    # .git/commondir pointing at a git dir it controls; git would then read
    # that dir's config and info/attributes (a filter driver runs during our
    # checkout). Only the GIT_COMMON_DIR variable overrides a commondir file,
    # so both GIT_DIR and GIT_COMMON_DIR are pinned to the repo's own .git.
    # With GIT_DIR set the work tree is the cwd, which -C makes the repo.
    # Pinning keeps config (filter drivers) on the real, immutable .git/config,
    # but git's ref store still follows a commondir file (git 2.54), so a main
    # repository that has one is refused outright: it is never legitimate.
    git_dir = repo.absolute() / ".git"
    if os.path.lexists(git_dir / "commondir"):
        raise WorktreeError(
            f"{git_dir}/commondir exists: a main repository never has one, so "
            "it was planted; remove it (and review the repo) before continuing"
        )
    env = {
        **os.environ,
        "GIT_DIR": str(git_dir),
        "GIT_COMMON_DIR": str(git_dir),
        # A system-wide filter (`git lfs install --system`) would run for any
        # path a committed .gitattributes assigns to it.
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    proc = subprocess.run(
        ["git", *_SAFE, "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
    )
    if proc.returncode != 0:
        raise WorktreeError(proc.stderr.strip() or f"git {' '.join(args)} failed")
    return proc.stdout.strip()


def ensure_worktree(repo: RepoConfig, root: Path, task_id: str) -> tuple[Path, str]:
    branch = f"sb/{task_id}"
    path = root / repo.alias / task_id
    if path.exists():
        return path, branch
    path.parent.mkdir(parents=True, exist_ok=True)
    # Drop registrations whose directory was deleted out from under git.
    _git(repo.path, "worktree", "prune")
    if _git(repo.path, "branch", "--list", branch):
        _git(repo.path, "worktree", "add", str(path), branch)
    else:
        # --no-track: never record upstream tracking in .git/config (immutable
        # on the host), even if default_branch names a remote-tracking ref.
        _git(
            repo.path,
            *("worktree", "add", "--no-track", "-b", branch),
            *(str(path), repo.default_branch),
        )
    return path, branch


def release_worktree(repo: RepoConfig, path: Path) -> None:
    if not path.exists():
        return
    # --force must stay: without it git first runs `git status` in the worktree
    # to look for changes, following the worktree's .git file, commondir and
    # config, all of which the worker can write. With --force git deletes the
    # directory without that check (the branch keeps every commit).
    _git(repo.path, "worktree", "remove", "--force", str(path))
