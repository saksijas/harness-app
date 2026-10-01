import contextlib
import os
import shutil
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from switchboard.config import RepoConfig
from switchboard.core.worktrees import (
    WorktreeError,
    _git,
    ensure_worktree,
    release_worktree,
)

# Isolate from the developer's global/system git config.
_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch):
    for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"):
        monkeypatch.setenv(k, _ENV[k])


def git(*args, cwd):
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env=_ENV,
    ).stdout.strip()


def make_repo(path: Path) -> RepoConfig:
    path.mkdir()
    git("init", "-b", "main", cwd=path)
    git(
        "-c", "user.email=t@t", "-c", "user.name=t",
        "commit", "--allow-empty", "-m", "init",
        cwd=path,
    )  # fmt: skip
    return RepoConfig(alias="app", path=path)


def test_create_reuse_release(tmp_path):
    repo = make_repo(tmp_path / "repo")
    root = tmp_path / "wt"
    path, branch = ensure_worktree(repo, root, "t_1")
    assert branch == "sb/t_1" and path == root / "app" / "t_1"
    assert git("branch", "--show-current", cwd=path) == "sb/t_1"
    assert ensure_worktree(repo, root, "t_1") == (path, branch)
    release_worktree(repo, path)
    assert not path.exists()
    assert "sb/t_1" in git("branch", "--list", "sb/t_1", cwd=repo.path)
    path2, _ = ensure_worktree(repo, root, "t_1")  # branch exists, re-attached
    assert git("branch", "--show-current", cwd=path2) == "sb/t_1"
    release_worktree(repo, path2)
    release_worktree(repo, path2)  # no-op


def test_missing_default_branch_raises(tmp_path):
    repo = make_repo(tmp_path / "repo")
    repo = repo.model_copy(update={"default_branch": "nope"})
    with pytest.raises(WorktreeError):
        ensure_worktree(repo, tmp_path / "wt", "t_1")
    assert "sb/t_1" not in git("branch", "--list", cwd=repo.path)


def test_non_git_repo_raises(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(WorktreeError):
        ensure_worktree(RepoConfig(alias="app", path=plain), tmp_path / "wt", "t_1")


def test_manually_deleted_worktree_can_be_recreated(tmp_path):
    repo = make_repo(tmp_path / "repo")
    root = tmp_path / "wt"
    path, _ = ensure_worktree(repo, root, "t_1")
    shutil.rmtree(path)  # git still has a stale registration
    path2, branch = ensure_worktree(repo, root, "t_1")
    assert git("branch", "--show-current", cwd=path2) == branch


def test_release_failure_raises_worktree_error(tmp_path):
    repo = make_repo(tmp_path / "repo")
    stray = tmp_path / "stray"
    stray.mkdir()  # exists but is not a registered worktree
    with pytest.raises(WorktreeError):
        release_worktree(repo, stray)


def _plant_hook(hooks_dir: Path, name: str, marker: Path) -> None:
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook = hooks_dir / name
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)


def test_daemon_git_calls_never_run_repo_hooks(tmp_path):
    repo = make_repo(tmp_path / "repo")
    marker = tmp_path / "hook-ran"
    _plant_hook(repo.path / ".git" / "hooks", "post-checkout", marker)
    path, _ = ensure_worktree(repo, tmp_path / "wt", "t_1")
    release_worktree(repo, path)
    assert not marker.exists()


def test_daemon_git_ignores_planted_hooks_path_and_fsmonitor(tmp_path):
    # A sandboxed worker can write <repo>/.git (commits); if it rewrote
    # .git/config to point core.hooksPath / core.fsmonitor at its own scripts,
    # the daemon would run them as its own user.
    repo = make_repo(tmp_path / "repo")
    marker = tmp_path / "hook-ran"
    planted = tmp_path / "planted-hooks"
    for name in ("post-checkout", "reference-transaction"):
        _plant_hook(planted, name, marker)
    fsmonitor = tmp_path / "fsmonitor"
    fsmonitor.write_text(f"#!/bin/sh\ntouch {marker}\n")
    fsmonitor.chmod(0o755)
    git("config", "core.hooksPath", str(planted), cwd=repo.path)
    git("config", "core.fsmonitor", str(fsmonitor), cwd=repo.path)
    root = tmp_path / "wt"
    path, _ = ensure_worktree(repo, root, "t_1")
    release_worktree(repo, path)
    # Reuse an existing branch too (the branch --list path).
    ensure_worktree(repo, root, "t_1")
    assert not marker.exists()


def _commit_file(repo: Path, name: str) -> None:
    (repo / name).write_text("hello\n")
    git("add", name, cwd=repo)
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", name, cwd=repo)


def _plant_commondir(tmp_path: Path, repo: RepoConfig) -> tuple[Path, Path]:
    """A worker-controlled git dir with a filter driver, as <repo>/.git/commondir."""
    marker = tmp_path / "filter-ran"
    evil = tmp_path / "evil.git"
    shutil.copytree(repo.path / ".git", evil)
    (evil / "config").write_text(
        (evil / "config").read_text()
        + f'[filter "evil"]\n\tsmudge = "touch {marker}; cat"\n'
        + f'\tclean = "touch {marker}; cat"\n'
    )
    (evil / "info").mkdir(exist_ok=True)
    (evil / "info" / "attributes").write_text("* filter=evil\n")
    (repo.path / ".git" / "commondir").write_text(f"{evil}\n")
    return marker, evil


def test_daemon_git_refuses_a_planted_commondir(tmp_path):
    # .git stays group-writable, so a worker can create <repo>/.git/commondir
    # pointing at a git dir it controls. Git would read that dir's config and
    # info/attributes, so its filter driver ran inside the daemon's checkout.
    # A main repository never has a commondir: every daemon git call refuses.
    repo = make_repo(tmp_path / "repo")
    _commit_file(repo.path, "README")
    root = tmp_path / "wt"
    path, _ = ensure_worktree(repo, root, "t_1")
    marker, _ = _plant_commondir(tmp_path, repo)
    with pytest.raises(WorktreeError, match="commondir"):
        release_worktree(repo, path)
    with pytest.raises(WorktreeError, match="commondir"):
        ensure_worktree(repo, root, "t_2")
    assert not marker.exists()


def test_pinned_git_dir_ignores_a_commondir_planted_after_the_check(tmp_path):
    # The file can appear between the check and git's own read of it: pinning
    # GIT_DIR and GIT_COMMON_DIR keeps git on the real config, so the planted
    # filter driver still never runs (the worktree may come out broken).
    repo = make_repo(tmp_path / "repo")
    _commit_file(repo.path, "README")
    marker, _ = _plant_commondir(tmp_path, repo)
    with mock.patch("switchboard.core.worktrees.os.path.lexists", return_value=False):
        wt = tmp_path / "wt" / "t_1"
        with contextlib.suppress(WorktreeError):
            _git(repo.path, "worktree", "add", "-b", "sb/t_1", str(wt), "main")
    assert not marker.exists()


def test_new_branch_does_not_write_repo_config(tmp_path):
    # .git/config is immutable on the host; branching from a remote-tracking
    # ref would otherwise record upstream tracking in it.
    repo = make_repo(tmp_path / "repo")
    git("config", "remote.origin.url", str(tmp_path / "nowhere"), cwd=repo.path)
    git(
        "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*",
        cwd=repo.path,
    )  # fmt: skip
    git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=repo.path)
    before = (repo.path / ".git" / "config").read_bytes()
    repo = repo.model_copy(update={"default_branch": "origin/main"})
    ensure_worktree(repo, tmp_path / "wt", "t_1")
    assert (repo.path / ".git" / "config").read_bytes() == before


def test_daemon_git_ignores_system_config_filters(tmp_path, monkeypatch):
    # A system-wide filter (e.g. `git lfs install --system`) would run for any
    # path a committed .gitattributes assigns to it; the daemon's git calls set
    # GIT_CONFIG_NOSYSTEM so worker commits cannot trigger it.
    marker = tmp_path / "system-filter-ran"
    system = tmp_path / "gitconfig-system"
    system.write_text(f'[filter "sys"]\n\tsmudge = "touch {marker}; cat"\n')
    repo = make_repo(tmp_path / "repo")
    (repo.path / ".gitattributes").write_text("* filter=sys\n")
    git("add", ".gitattributes", cwd=repo.path)
    _commit_file(repo.path, "README")
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(system))
    path, _ = ensure_worktree(repo, tmp_path / "wt", "t_1")
    assert (path / "README").read_text() == "hello\n"
    assert not marker.exists()
