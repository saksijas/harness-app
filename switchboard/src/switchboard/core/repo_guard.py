"""No task starts on an unhardened repo (M3c Task 9 fixes).

Server mode on Linux: `repo add` hardens a clone as the daemon user, but only
root can make `.git/config` and `.git/hooks` immutable (`chattr +i`), and the
repo is live as soon as it is in the repo list. Until root ran both commands
a worker that can write `.git` could plant a config filter or a hook that the
daemon's own git (worktree add) runs. So a task on such a repo is refused
before any claim, worktree or run (RunManager._start: the API answers 409,
the queue parks it) with the two commands as the fix.

The check is doctor's (`doctor._immutable`, `lsattr -d`): a subprocess, so
it runs in a thread, and its answer is cached per repo for TTL seconds (a
start right after root ran the commands waits at most that long). macOS (no
chattr) and laptop mode (no worker users) never run it.
"""

import asyncio
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from switchboard.config import Config, RepoConfig

TTL = 30.0
# The platform the daemon runs on; a module value so tests can stand in Linux.
PLATFORM = sys.platform


def enforced(config: Config, platform: str | None = None) -> bool:
    """Whether tasks need the chattr +i flags: server mode on Linux."""
    return bool(config.settings.worker_user) and (platform or PLATFORM).startswith(
        "linux"
    )


def guarded_paths(repo_path: Path) -> tuple[Path, Path]:
    git_dir = repo_path / ".git"
    return git_dir / "config", git_dir / "hooks"


def chattr_steps(repo_path: Path) -> list[str]:
    """The commands only root can run (also printed by `repo add`)."""
    return [f"chattr +i {p}" for p in guarded_paths(repo_path)]


class RepoGuard:
    def __init__(
        self,
        config: Config,
        *,
        runner: Callable[[list[str]], Any] | None = None,
        platform: str | None = None,
        ttl: float = TTL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.runner = runner  # None: doctor.run_command
        self.platform = platform
        self.ttl = ttl
        self.clock = clock
        self._cache: dict[Path, tuple[float, str | None]] = {}

    def _check(self, repo_path: Path) -> str | None:
        """Blocking: lsattr both paths. The problem, or None."""
        # Imported here: doctor imports the runtimes and the orchestrator.
        from switchboard import doctor

        runner = self.runner or doctor.run_command
        problems: list[str] = []
        for path in guarded_paths(repo_path):
            doctor._immutable(path, runner, problems)
        if not problems:
            return None
        return (
            f"repo at {repo_path} is not hardened yet: {'; '.join(problems)}. "
            "No task starts on it until root runs: "
            + " && ".join(chattr_steps(repo_path))
            + " (fix: run those as root, then start the task again)"
        )

    async def problem(self, repo: RepoConfig) -> str | None:
        """Why no task may start on `repo` now, or None."""
        if not enforced(self.config, self.platform):
            return None
        now = self.clock()
        hit = self._cache.get(repo.path)
        if hit is not None and now - hit[0] < self.ttl:
            return hit[1]
        result = await asyncio.to_thread(self._check, repo.path)
        self._cache[repo.path] = (self.clock(), result)
        return result
