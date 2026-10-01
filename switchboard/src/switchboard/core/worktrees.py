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
    proc = subprocess.run(
        ["git", *_SAFE, "-C", str(repo), *args], capture_output=True, text=True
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
        _git(
            repo.path, "worktree", "add", "-b", branch, str(path), repo.default_branch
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
