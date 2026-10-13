"""The operator's copy-list (roadmap 018 W3): files a repo's checkout holds
outside git (a `.env.test`, a local fixture) that a new build worktree gets a
copy of, right before its `after_create` hooks.

Only what `repos.yaml` (`workspace.copy`) names is copied. The repo's own
`.worktreeinclude` or any other file in the checkout is never read: the
checkout is the builder's input, and the operator's list is not. Every entry
is validated before the first byte is copied, so a refusal copies nothing.
"""

import shutil
from pathlib import Path


class WorkspaceCopyError(Exception):
    """A copy-list entry that cannot be copied; `entry` and `reason` are
    Switchboard's own words (the operator sees them in the question)."""

    def __init__(self, entry: str, reason: str) -> None:
        super().__init__(f"workspace.copy entry {entry!r}: {reason}")
        self.entry = entry
        self.reason = reason


def _plan(
    repo_root: Path, worktree: Path, entries: list[str]
) -> list[tuple[Path, Path]]:
    root = repo_root.resolve()
    tree = worktree.resolve()
    pairs: list[tuple[Path, Path]] = []
    for entry in entries:
        src = repo_root / entry
        if src.is_symlink():
            raise WorkspaceCopyError(
                entry, "it is a symlink (links are never followed)"
            )
        if not src.exists():
            raise WorkspaceCopyError(entry, "it does not exist in the repo checkout")
        if not src.resolve().is_relative_to(root):
            raise WorkspaceCopyError(entry, "it resolves outside the repo checkout")
        if not src.is_file():
            raise WorkspaceCopyError(entry, "it is not a regular file")
        dst = worktree / entry
        if not dst.parent.resolve().is_relative_to(tree):
            raise WorkspaceCopyError(entry, "its destination is outside the worktree")
        if dst.exists() or dst.is_symlink():
            raise WorkspaceCopyError(
                entry, "the worktree already has it (a tracked file?)"
            )
        pairs.append((src, dst))
    dsts = [d for _, d in pairs]
    if len(set(dsts)) != len(dsts):
        dup = next(e for e in entries if entries.count(e) > 1)
        raise WorkspaceCopyError(dup, "it is listed twice")
    return pairs


def copy_workspace_files(
    repo_root: Path, worktree: Path, entries: list[str]
) -> list[str]:
    """Copy `entries` (relative paths in `repo_root`) into `worktree`, keeping
    file modes. Raises WorkspaceCopyError for the first entry that is missing,
    a symlink, outside `repo_root` after resolve(), not a regular file, or
    already present in the worktree; nothing is copied then. Returns the
    copied entries. Blocking."""
    pairs = _plan(repo_root, worktree, entries)
    for src, dst in pairs:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(src, dst, follow_symlinks=False)
    return list(entries)
