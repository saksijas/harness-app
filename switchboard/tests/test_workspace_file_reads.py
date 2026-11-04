"""workspace Tasks 8 and 9 review follow-ups: the worktree file readers in
core/worktrees, tested directly (the E2Es cover them through the API).

Ways they can fail, written before the fixes:
1. `_untracked` (an untracked file's diff) follows a symlinked parent
   directory and shows a file outside the worktree.
2. A `.git` path in another case (`.GIT/config`, `.Git/HEAD`) passes the
   check: on a case-insensitive file system (macOS by default) it opens
   the real `.git`. The same for a nested `.git` (a submodule's).
3. A file over the 8 MiB cap is read (or one at the cap refused).
"""

import os

import pytest

from switchboard.core import worktrees
from switchboard.core.worktrees import (
    FILE_READ_CAP,
    FileRefused,
    WorktreeError,
    read_worktree_file,
    worktree_relpath,
)


@pytest.fixture
def tree(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("do not show\n")
    (wt / "linked").symlink_to(outside)
    (wt / "real").mkdir()
    (wt / "real" / "ok.txt").write_text("fine\n")
    return wt


def test_untracked_refuses_a_symlinked_parent_directory(tree):  # 1
    with pytest.raises(WorktreeError):
        worktrees._untracked(tree, "linked/secret.txt")
    got = worktrees._untracked(tree, "real/ok.txt")
    assert got.diff.splitlines()[-1] == "+fine"


@pytest.mark.parametrize(
    "path",
    [".git", ".git/config", ".GIT/config", ".Git/HEAD", "src/.git/config",
     "src/.GIT", "a/../b", "/etc/passwd", "", "a//b"],
)  # fmt: skip
def test_git_and_free_paths_are_refused(path):  # 2
    assert worktree_relpath(path) is None


@pytest.mark.parametrize("path", [".gitignore", "src/.github/ci.yml", "a.git"])
def test_names_that_only_look_like_git_pass(path):
    assert worktree_relpath(path) == tuple(path.split("/"))


def test_the_8_mib_cap(tmp_path):  # 3
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "at.txt").write_bytes(b"a" * FILE_READ_CAP)
    (wt / "over.txt").write_bytes(b"a" * (FILE_READ_CAP + 1))
    assert len(read_worktree_file(wt, ("at.txt",))) == FILE_READ_CAP
    with pytest.raises(FileRefused, match="too large"):
        read_worktree_file(wt, ("over.txt",))
    assert os.path.getsize(wt / "over.txt") == FILE_READ_CAP + 1
