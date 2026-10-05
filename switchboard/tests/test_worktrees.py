import contextlib
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

from switchboard.config import RepoConfig
from switchboard.core.worktrees import (
    MAX_CHANGED_FILES,
    WorktreeError,
    _git,
    _run_git,
    changed_files,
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


# M2b: the dashboard's "files changed" list. Failure modes: the query follows
# worker-writable pointers (the worktree's .git file, the admin dir's
# commondir) into a git dir whose config runs a program as the daemon; it
# writes the worktree's index (the agent's next `git add` races it); a huge or
# hung git call blocks the daemon; a closed task (no worktree) errors instead
# of listing its committed files; a path that is not valid UTF-8 makes git's
# output undecodable (a 500 instead of a list).


def commit_all(path: Path, message: str) -> None:
    git("add", "-A", cwd=path)
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", message,
        cwd=path)  # fmt: skip


def test_changed_files_lists_committed_uncommitted_and_untracked(tmp_path):
    repo = make_repo(tmp_path / "repo")
    path, branch = ensure_worktree(repo, tmp_path / "wt", "t_1")
    (path / "done.py").write_text("a\nb\n")
    (path / "logo.bin").write_bytes(b"\0\1\2")
    commit_all(path, "work")
    (path / "done.py").write_text("a\nc\nd\n")  # uncommitted edit
    (path / "notes.md").write_text("new\n")  # untracked
    index = path / ".git"
    before = (repo.path / ".git" / "worktrees" / "t_1" / "index").stat().st_mtime_ns
    result = changed_files(repo, path, branch)
    assert [(f.path, f.added, f.deleted, f.untracked) for f in result.files] == [
        ("done.py", 3, 0, False),
        ("logo.bin", None, None, False),
        ("notes.md", None, None, True),
    ]
    assert result.total == 3 and len(result.base) == 12
    after = (repo.path / ".git" / "worktrees" / "t_1" / "index").stat().st_mtime_ns
    assert before == after and index.is_file()  # read-only
    release_worktree(repo, path)
    closed = changed_files(repo, path, branch)  # only what was committed
    assert [(f.path, f.added) for f in closed.files] == [
        ("done.py", 2), ("logo.bin", None)
    ]  # fmt: skip


def test_changed_files_ignores_worker_planted_git_pointers(tmp_path):
    repo = make_repo(tmp_path / "repo")
    path, branch = ensure_worktree(repo, tmp_path / "wt", "t_1")
    marker = tmp_path / "pwned"
    evil = tmp_path / "evil.git"
    git("init", "--bare", str(evil), cwd=tmp_path)
    (evil / "config").write_text(
        f"[core]\n\tfsmonitor = touch {marker}\n\thooksPath = {tmp_path}\n"
    )
    admin = repo.path / ".git" / "worktrees" / "t_1"
    (path / ".git").write_text(f"gitdir: {evil}\n")
    (path / "x.txt").write_text("x\n")
    result = changed_files(repo, path, branch)  # the .git file is never followed
    assert [f.path for f in result.files] == ["x.txt"]
    assert not marker.exists()
    # A planted admin-dir commondir is refused outright (M3b re-review A1):
    # git's ref store follows it even under the pin.
    (admin / "commondir").write_text(str(evil))
    with pytest.raises(WorktreeError, match="commondir"):
        changed_files(repo, path, branch)
    assert not marker.exists()


def test_changed_files_ignores_global_config_filters(tmp_path, monkeypatch):
    # The worker commits a .gitattributes assigning a filter the daemon user's
    # global config defines (e.g. git-lfs from `git lfs install`); reading
    # the worktree must not run it as the daemon.
    marker = tmp_path / "global-filter-ran"
    global_config = tmp_path / "gitconfig-global"
    global_config.write_text(
        f'[filter "glob"]\n\tclean = "touch {marker}; cat"\n'
        f'\tsmudge = "touch {marker}; cat"\n'
    )
    repo = make_repo(tmp_path / "repo")
    path, branch = ensure_worktree(repo, tmp_path / "wt", "t_1")
    (path / ".gitattributes").write_text("* filter=glob\n")
    (path / "done.py").write_text("a\n")
    commit_all(path, "work")
    (path / "done.py").write_text("a\nb\n")  # uncommitted: diff reads it
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    result = changed_files(repo, path, branch)
    assert "done.py" in [f.path for f in result.files]
    assert not marker.exists()


def test_changed_files_is_bounded(tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    path, branch = ensure_worktree(repo, tmp_path / "wt", "t_1")
    for i in range(MAX_CHANGED_FILES + 5):
        (path / f"f{i:03}.txt").write_text("x\n")
    result = changed_files(repo, path, branch)
    assert len(result.files) == MAX_CHANGED_FILES and result.total == 205

    # M3c security review: _run_git uses Popen (to kill the process group on
    # timeout), so the timeout is injected there instead of subprocess.run.
    def hang(self, *args, timeout=None, **kwargs):
        raise subprocess.TimeoutExpired(self.args, timeout)

    monkeypatch.setattr(subprocess.Popen, "communicate", hang)
    with pytest.raises(WorktreeError, match="timed out"):
        changed_files(repo, path, branch)


def test_changed_files_survives_a_path_that_is_not_utf8(tmp_path):
    # macOS refuses such file names, so the commit is built with plumbing.
    repo = make_repo(tmp_path / "repo")
    path, branch = ensure_worktree(repo, tmp_path / "wt", "t_1")
    release_worktree(repo, path)

    def raw(*args: str, data: bytes = b"") -> str:
        return subprocess.run(
            ["git", *args], cwd=repo.path, input=data, check=True,
            capture_output=True, env={**_ENV, "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t"},
        ).stdout.decode().strip()  # fmt: skip

    blob = raw("hash-object", "-w", "--stdin", data=b"x\n")
    tree = raw("mktree", "-z", data=b"100644 blob " + blob.encode() + b"\tcaf\xe9\0")
    commit = raw("commit-tree", tree, "-p", branch, "-m", "latin-1 name")
    raw("update-ref", f"refs/heads/{branch}", commit)
    result = changed_files(repo, path, branch)
    assert [(f.path, f.added) for f in result.files] == [("caf\ufffd", 1)]


def test_artifacts_dir_is_excluded_from_git_status_once(tmp_path):
    repo = make_repo(tmp_path / "repo")
    path, _ = ensure_worktree(repo, tmp_path / "wt", "t_1")
    ensure_worktree(repo, tmp_path / "wt", "t_1")  # idempotent
    (path / ".switchboard").mkdir()
    (path / ".switchboard" / "plan.md").write_text("x")
    assert git("status", "--porcelain", cwd=path).strip() == ""
    exclude = (repo.path / ".git" / "info" / "exclude").read_text()
    assert exclude.count(".switchboard/") == 1


def test_a_planted_exclude_symlink_does_not_stop_a_worktree(tmp_path):
    repo = make_repo(tmp_path / "repo")
    target = tmp_path / "elsewhere"
    target.write_text("keep\n")
    exclude = repo.path / ".git" / "info" / "exclude"
    exclude.unlink(missing_ok=True)
    exclude.symlink_to(target)
    path, _ = ensure_worktree(repo, tmp_path / "wt", "t_1")
    assert path.is_dir()
    assert target.read_text() == "keep\n"  # never written through the link


# M3b security re-review A1. Failure modes: GIT_COMMON_DIR pins config, but
# git's ref store still follows `.git/worktrees/<task>/commondir` (git 2.54),
# so a build run that points it at a git dir of its own makes
# `refs/heads/<branch>` (and HEAD) resolve there: the daemon's query and a
# reviewer's `git log`/`diff` see a commit that is not the branch's. Variants:
# commondir missing, a symlink, an absolute path to the real .git (legitimate),
# `../..` with surrounding whitespace (legitimate), a relative path elsewhere.


def plant_fake_branch(tmp_path: Path, repo: RepoConfig, worktree: Path) -> str:
    """Point the task's admin commondir at a git dir whose sb/<task> ref names a
    commit that exists in the real object store but is not the branch's."""
    tree = git("rev-parse", "main^{tree}", cwd=repo.path)
    fake = git(
        "-c", "user.email=t@t", "-c", "user.name=t",
        "commit-tree", "-m", "FAKE", tree,
        cwd=repo.path,
    )  # fmt: skip
    other = tmp_path / "other.git"
    git("init", "-q", "--bare", str(other), cwd=tmp_path)
    (other / "refs" / "heads" / "sb").mkdir(parents=True)
    (other / "refs" / "heads" / "sb" / worktree.name).write_text(fake + "\n")
    admin = repo.path / ".git" / "worktrees" / worktree.name
    (admin / "commondir").write_text(f"{other}\n")
    return fake


def test_admin_commondir_is_checked_before_the_pin_is_trusted(tmp_path):
    from switchboard.core.worktrees import _pinned_env, admin_commondir_ok

    repo = make_repo(tmp_path / "repo")
    path, branch = ensure_worktree(repo, tmp_path / "wt", "t_1")
    git_dir = (repo.path / ".git").absolute()
    admin = git_dir / "worktrees" / "t_1"
    assert admin_commondir_ok(git_dir, admin)  # git writes `../..`
    real = git("rev-parse", branch, cwd=repo.path)
    fake = plant_fake_branch(tmp_path, repo, path)
    # Control: under the full pin the branch resolves to the planted commit.
    env = {**_ENV, **_pinned_env(git_dir, admin, path)}
    shown = subprocess.run(
        ["git", "-C", str(path), "rev-parse", branch],
        env=env, capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    assert shown == fake != real, "the plant did not work: the test proves nothing"
    assert not admin_commondir_ok(git_dir, admin)
    with pytest.raises(WorktreeError, match="commondir"):
        changed_files(repo, path, branch)
    for content, ok in (
        ("../..", True),
        ("  ../..\n\n", True),
        (f"{git_dir}\n", True),  # absolute, resolves to the real .git
        ("../../../../repo/.git", True),
        ("..", False),
        ("../../worktrees", False),
        ("", False),
        ("../..\n" + "x" * 5000, False),
    ):
        (admin / "commondir").write_text(content)
        assert admin_commondir_ok(git_dir, admin) is ok, content
    (admin / "commondir").unlink()
    assert not admin_commondir_ok(git_dir, admin)  # missing: never legitimate
    (tmp_path / "cd").write_text("../..\n")
    (admin / "commondir").symlink_to(tmp_path / "cd")
    assert not admin_commondir_ok(git_dir, admin)  # a symlink: refused
    (admin / "commondir").unlink()
    (admin / "commondir").write_text("../..\n")
    assert changed_files(repo, path, branch).total == 0


# M3c security review: `subprocess.run(timeout=...)` kills git only; a
# credential helper git started (git-remote-https -> gh auth git-credential)
# survives and keeps the pipes open. _run_git puts git in its own session and
# kills the whole process group (SIGTERM, then SIGKILL) on timeout.
FORKER = """#!{py}
import os, signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)  # inherited: needs SIGKILL
if os.fork() == 0:
    with open({pidfile!r}, "w") as f:
        f.write(str(os.getpid()))
    time.sleep(300)
    os._exit(0)
time.sleep(300)
"""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_a_timed_out_git_takes_its_helpers_with_it(tmp_path):
    repo = make_repo(tmp_path / "repo")
    pidfile = tmp_path / "grandchild.pid"
    helper = tmp_path / "helper.py"
    helper.write_text(FORKER.format(py=sys.executable, pidfile=str(pidfile)))
    helper.chmod(0o755)
    started = time.monotonic()
    with pytest.raises(WorktreeError, match="timed out"):
        _run_git(
            repo.path, ["hang"], timeout=1, config_args=["-c", f"alias.hang=!{helper}"]
        )
    assert time.monotonic() - started < 30  # did not wait for the helper
    deadline = time.monotonic() + 10
    while not pidfile.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    pid = int(pidfile.read_text())
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    if _alive(pid):  # never leave it behind, even when the test fails
        os.kill(pid, 9)
        pytest.fail("the forked helper survived the timeout")


# M4 Task 10: read-only runs trust exactly this run's checkout and repo.
# Failure modes: (1) no safe.directory at all, so with GIT_CONFIG_GLOBAL=
# /dev/null (which hides the worker user's own entries) git refuses the
# switchboard-owned repo as "dubious ownership" for sbworker/sbcodex; (2) a
# wildcard `*` or another path that widens what the worker's git trusts; (3)
# a relative path (git compares absolute paths; codex-worker refuses it);
# (4) the fixed hooks/fsmonitor/pager pairs dropped or displaced; (5) the
# pinned env no longer runs a plain `git status` in the checkout.
def test_readonly_env_trusts_exactly_this_worktree_and_repo(tmp_path, monkeypatch):
    from switchboard.core import worktrees

    repo = make_repo(tmp_path / "repo")
    wt = tmp_path / "wt" / "t_0123456789ab.c1.review"
    git("worktree", "add", "--detach", str(wt), "HEAD", cwd=repo.path)
    monkeypatch.chdir(tmp_path)  # relative arguments come out absolute
    env, pinned = worktrees.readonly_git_env(
        Path("repo") / ".git", Path("wt") / wt.name
    )
    # M4 security review: READONLY_GIT_CONFIG gained core.useReplaceRefs=false;
    # M4 final security review (I1): and core.commitGraph=false.
    assert pinned and env["GIT_CONFIG_COUNT"] == "7"
    pairs = [
        (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(7)
    ]
    assert pairs[:5] == list(worktrees.READONLY_GIT_CONFIG)
    assert pairs[5:] == [
        ("safe.directory", str(wt.absolute())),
        ("safe.directory", str(repo.path.absolute())),
    ]
    assert ("safe.directory", "*") not in pairs
    # the constant changed only by the M4 security review's fourth pair and
    # the final security review's fifth
    assert len(worktrees.READONLY_GIT_CONFIG) == 5
    assert worktrees.READONLY_GIT_CONFIG[3] == ("core.useReplaceRefs", "false")
    assert worktrees.READONLY_GIT_CONFIG[4] == ("core.commitGraph", "false")
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=wt,
        env={**_ENV, **env},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
