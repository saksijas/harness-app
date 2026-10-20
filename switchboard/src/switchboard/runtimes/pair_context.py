"""What a pair run knows about its task (Pair Task 1). Lives here so the
policy and the runtimes import it without reaching into the workflow."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PairContext:
    task_id: str
    repo_slug: str
    default_branch: str
    pr_number: int | None
    cwd: Path
    scratch: tuple[Path, ...]
