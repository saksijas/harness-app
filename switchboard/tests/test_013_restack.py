"""013 Task 3: Core restacks a plan task's branch onto the default branch
after its base squash-merged (`compose/restack_onto.py`), repo-side only.

Ways it could fail, written before the code:
1. the base's own commits are replayed again (not --onto: the squash and
   the originals both land, or conflict with each other);
2. a conflicting replay leaves the branch moved or half-moved;
3. the agent's worktree or index is written (M4S: the daemon never runs a
   worktree-writing git command in a task worktree);
4. a branch that moved meanwhile is overwritten (no compare-and-set).
"""

import subprocess
from pathlib import Path

import pytest

from switchboard.compose import restack_onto
from tests.test_worktrees import make_repo


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


def commit(cwd: Path, files: dict[str, str], msg: str) -> str:
    for name, text in files.items():
        (cwd / name).parent.mkdir(parents=True, exist_ok=True)
        (cwd / name).write_text(text)
    git("add", "-A", cwd=cwd)
    git("commit", "-q", "-m", msg, cwd=cwd)
    return git("rev-parse", "HEAD", cwd=cwd)


@pytest.fixture
def world(tmp_path):
    """main; A (two commits) on main; B (one commit) on A; then A squash-
    merged into main as one commit, with another change on main too."""
    repo = make_repo(tmp_path / "repo")
    p = repo.path
    root = git("rev-parse", "HEAD", cwd=p)
    git("checkout", "-q", "-b", "a", cwd=p)
    commit(p, {"a.txt": "a1\n"}, "A one")
    a_tip = commit(p, {"a.txt": "a1\na2\n"}, "A two")
    git("checkout", "-q", "-b", "b", cwd=p)
    commit(p, {"b.txt": "b\n"}, "B")
    git("checkout", "-q", "main", cwd=p)
    commit(p, {"other.txt": "o\n"}, "other")
    git("merge", "-q", "--squash", "a", cwd=p)
    git("commit", "-q", "-m", "A (squash)", cwd=p)
    landed = git("rev-parse", "HEAD", cwd=p)
    return repo, root, a_tip, landed


def test_only_the_branchs_own_commits_are_replayed(world):
    repo, _, a_tip, landed = world
    p = repo.path
    old = git("rev-parse", "b", cwd=p)
    new = restack_onto.replay_onto(repo, "b", old_base=a_tip, new_base=landed)
    assert git("rev-parse", "b", cwd=p) == new != old
    log = git("log", "--format=%s", f"{landed}..b", cwd=p).splitlines()
    assert log == ["B"]
    assert git("rev-parse", "b^", cwd=p) == landed
    assert git("show", "b:a.txt", cwd=p) == "a1\na2"
    assert git("show", "b:other.txt", cwd=p) == "o"
    assert git("log", "-1", "--format=%an <%ae>", "b", cwd=p) == "t <t@t>"


def test_a_conflict_leaves_the_branch_where_it_was(world):
    repo, _, a_tip, _ = world
    p = repo.path
    git("checkout", "-q", "main", cwd=p)
    clash = commit(p, {"b.txt": "main's b\n"}, "clash")
    old = git("rev-parse", "b", cwd=p)
    with pytest.raises(restack_onto.Conflict, match=r"b\.txt"):
        restack_onto.replay_onto(repo, "b", old_base=a_tip, new_base=clash)
    assert git("rev-parse", "b", cwd=p) == old


def test_a_branch_that_moved_is_not_overwritten(world, monkeypatch):
    repo, _, a_tip, landed = world
    p = repo.path
    real = restack_onto._update_ref

    def moved(repo, branch, new, old):
        git("branch", "-f", "b", "main", cwd=p)  # someone moved it meanwhile
        return real(repo, branch, new, old)

    monkeypatch.setattr(restack_onto, "_update_ref", moved)
    with pytest.raises(restack_onto.Conflict, match="moved"):
        restack_onto.replay_onto(repo, "b", old_base=a_tip, new_base=landed)


def test_the_worktree_is_never_written(world, tmp_path):
    repo, _, a_tip, landed = world
    p = repo.path
    wt = tmp_path / "wt"
    git("worktree", "add", "-q", str(wt), "b", cwd=p)
    before = (wt / "b.txt").read_text(), git("status", "--porcelain", cwd=wt)
    restack_onto.replay_onto(repo, "b", old_base=a_tip, new_base=landed)
    assert (wt / "b.txt").read_text() == before[0]
    assert not (wt / "other.txt").exists()  # files untouched: the ref moved only


def test_a_merge_commit_on_the_branch_is_refused(world):
    repo, root, a_tip, landed = world
    p = repo.path
    git("checkout", "-q", "-b", "side", root, cwd=p)
    commit(p, {"s.txt": "s\n"}, "side")
    git("checkout", "-q", "b", cwd=p)
    git("merge", "-q", "--no-ff", "-m", "merge side", "side", cwd=p)
    git("checkout", "-q", "main", cwd=p)
    with pytest.raises(restack_onto.Conflict, match="merge commit"):
        restack_onto.replay_onto(repo, "b", old_base=a_tip, new_base=landed)
