"""What a pair run knows about its task (Pair Task 1). Lives here so the
policy and the runtimes import it without reaching into the workflow."""

from dataclasses import dataclass
from pathlib import Path


# 091 Task 3: the native lane's rules for runtimes/pair_guard (native/floor.py)
@dataclass(frozen=True)
class NativeRules:
    """A native session's own publishes: any branch of `origin` but
    `default_branch`; gh's PR writes but never a merge."""

    default_branch: str


# end 091 Task 3


@dataclass(frozen=True)
class PairContext:
    task_id: str
    repo_slug: str
    default_branch: str
    pr_number: int | None
    cwd: Path
    scratch: tuple[Path, ...]
    # 091 Task 3: set only by native/floor.py; None keeps every Pair verdict
    native: NativeRules | None = None
    # end 091 Task 3
