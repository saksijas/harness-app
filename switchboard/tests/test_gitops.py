"""M4 Task 4: Core's git for deliveries, against real repos and a local bare
"GitHub" remote reached through `insteadOf` in a temp HOME (no network).

Failure modes pinned (plan Task 4): (1) a non-40-hex start SHA or an unsafe
branch name never reaches git; (2) a rewritten task branch is measured
against the true merge-base; (3) a detached HEAD or another branch in the
build worktree is refused, never frozen; (4) uncommitted or untracked files
(outside .switchboard/) are refused; (5) no change since base is refused;
(6) a moved target with conflicts is refused, without conflicts accepted at
the merge-base; (7) a planted commondir is a WorktreeError from the pin, not
a freeze verdict; (8) a remote URL planted in .git/config is irrelevant;
(9) a rejected push is uncertain (`ok=False`), never forced; (10) remote
errors surface as WorktreeError; (11) show_at never returns an oversized,
binary or non-blob path; (12) agent-config detection; (13) a ref rewritten
between the fetch and the read is refused (TargetMismatch); (14) a detached
checkout never runs a filter from the daemon user's global config;
(15) dirty_paths keeps the first character of the first record.
"""

import subprocess
from pathlib import Path

import pytest

from switchboard.config import RepoConfig
from switchboard.core import worktrees
from switchboard.core.github import GitHubAuth
from switchboard.workflow import gitops
from tests.test_worktrees import _ENV, git, make_repo

ID = ["-c", "user.email=t@t", "-c", "user.name=t"]


def commit(cwd: Path, name: str, text: str, msg: str) -> str:
    (cwd / name).parent.mkdir(parents=True, exist_ok=True)
    (cwd / name).write_text(text)
    git("add", "-A", cwd=cwd)
    git(*ID, "commit", "-m", msg, cwd=cwd)
    return git("rev-parse", "HEAD", cwd=cwd)


def push_upstream(src: Path, bare: Path) -> None:
    subprocess.run(
        ["git", "push", "-q", str(bare), "HEAD:main"],
        cwd=src,
        check=True,
        capture_output=True,
        env=_ENV,
    )


@pytest.fixture
def remote(tmp_path, monkeypatch):
    """A bare 'GitHub' remote behind insteadOf, the daemon's clone, a fake gh."""
    src = tmp_path / "src"
    make_repo(src)
    bare = tmp_path / "remotes" / "octo" / "app.git"
    bare.parent.mkdir(parents=True)
    subprocess.run(
        ["git", "clone", "--bare", str(src), str(bare)],
        check=True,
        capture_output=True,
        env=_ENV,
    )
    home = tmp_path / "home"
    home.mkdir()
    # The daemon user's global insteadOf is how the E2E remote works (failure
    # mode 8's note): only remote calls (run_git_authed) read global config.
    (home / ".gitconfig").write_text(
        f'[url "file://{tmp_path}/remotes/"]\n\tinsteadOf = https://github.com/\n'
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    clone = tmp_path / "repo"
    subprocess.run(
        ["git", "clone", "-q", str(bare), str(clone)],
        check=True,
        capture_output=True,
        env=_ENV,
    )
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\nexit 1\n")  # no credentials needed for file://
    gh.chmod(0o755)
    auth = GitHubAuth(str(gh), tmp_path / "ghdir")
    return RepoConfig(alias="app", path=clone, github="octo/app"), auth, src, bare


def test_fetch_start_branch_and_freeze(remote, tmp_path):
    repo, auth, src, bare = remote
    upstream = commit(src, "README.md", "x", "upstream")  # not yet fetched
    push_upstream(src, bare)
    f = gitops.fetch_target(auth, repo, "octo/app", "main")
    assert f == gitops.Fetched("refs/remotes/origin/main", upstream)
    path, branch = worktrees.ensure_worktree_at(
        repo, tmp_path / "wt", "t_1", f.target_sha
    )
    assert branch == "sb/t_1"
    assert gitops.head_branch(repo, path) == "refs/heads/sb/t_1"
    head = commit(path, "src/app.py", "print(1)\n", "feat: app")
    m = gitops.measure(repo, path, branch, f.target_sha)
    assert (m.head_sha, m.base_sha, m.target_sha) == (head, upstream, upstream)
    assert m.tree_sha == git("rev-parse", f"{head}^{{tree}}", cwd=path)
    assert [c.path for c in m.files] == ["src/app.py"] and m.insertions == 1
    assert (m.total, m.deletions, m.agent_config_paths) == (1, 0, [])
    # Recovery: an existing path is reused as is.
    assert worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_1", f.target_sha) == (
        path,
        branch,
    )


@pytest.mark.parametrize("kind", ["dirty", "empty", "detached", "wrong_branch"])
def test_freeze_refusals(remote, tmp_path, kind):
    repo, auth, *_ = remote
    f = gitops.fetch_target(auth, repo, "octo/app", "main")
    path, branch = worktrees.ensure_worktree_at(
        repo, tmp_path / "wt", "t_2", f.target_sha
    )
    if kind != "empty":
        commit(path, "a.txt", "a", "a")
    if kind == "dirty":
        (path / "b.txt").write_text("untracked")
    if kind == "detached":
        git("checkout", "--detach", cwd=path)
        assert gitops.head_branch(repo, path) is None
    if kind == "wrong_branch":
        git("checkout", "-b", "other", cwd=path)
    with pytest.raises(gitops.FreezeRefusal) as err:
        gitops.measure(repo, path, branch, f.target_sha)
    assert err.value.kind == kind
    if kind == "dirty":
        assert err.value.paths == ["b.txt"]


def test_switchboard_scratch_is_not_dirty(remote, tmp_path):
    repo, auth, *_ = remote
    f = gitops.fetch_target(auth, repo, "octo/app", "main")
    path, branch = worktrees.ensure_worktree_at(
        repo, tmp_path / "wt", "t_3", f.target_sha
    )
    commit(path, "a.txt", "a", "a")
    (path / ".switchboard" / "out").mkdir(parents=True)
    (path / ".switchboard" / "out" / "build.json").write_text("{}")
    gitops.measure(repo, path, branch, f.target_sha)  # no refusal


def test_conflicts_with_a_moved_target(remote, tmp_path):
    repo, auth, src, bare = remote
    start = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    path, branch = worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_4", start)
    commit(path, "same.txt", "ours\n", "ours")
    commit(src, "same.txt", "theirs\n", "theirs")
    push_upstream(src, bare)
    moved = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    with pytest.raises(gitops.FreezeRefusal) as err:
        gitops.measure(repo, path, branch, moved)
    assert (err.value.kind, err.value.paths) == ("conflicts", ["same.txt"])


def test_moved_target_without_conflicts_keeps_the_true_base(remote, tmp_path):
    repo, auth, src, bare = remote
    start = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    path, branch = worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_9", start)
    head = commit(path, "ours.txt", "ours\n", "ours")
    commit(src, "theirs.txt", "theirs\n", "theirs")
    push_upstream(src, bare)
    moved = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    m = gitops.measure(repo, path, branch, moved)
    assert (m.head_sha, m.base_sha, m.target_sha) == (head, start, moved)
    assert [c.path for c in m.files] == ["ours.txt"]
    assert gitops.is_ancestor(repo, start, moved)
    assert not gitops.is_ancestor(repo, head, moved)


def test_rewritten_branch_is_measured_from_the_true_merge_base(remote, tmp_path):
    # Failure mode 2: the worker moves sb/<task> off start_sha (rewrote history).
    repo, auth, src, bare = remote
    first = git("rev-parse", "HEAD", cwd=src)
    commit(src, "README.md", "x", "second")
    push_upstream(src, bare)
    start = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    path, branch = worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_10", start)
    git("reset", "-q", "--hard", first, cwd=path)
    head = commit(path, "a.txt", "a\n", "a")
    m = gitops.measure(repo, path, branch, start)
    assert (m.head_sha, m.base_sha) == (head, first)


def test_planted_commondir_is_a_pin_error_not_a_freeze_verdict(remote, tmp_path):
    repo, auth, *_ = remote
    start = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    path, branch = worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_11", start)
    commit(path, "a.txt", "a", "a")
    admin = gitops.admin_dir(repo, path)
    (admin / "commondir").write_text(str(tmp_path / "elsewhere") + "\n")
    with pytest.raises(worktrees.WorktreeError) as err:
        gitops.measure(repo, path, branch, start)
    assert not isinstance(err.value, gitops.FreezeRefusal)
    with pytest.raises(worktrees.WorktreeError):
        gitops.dirty_paths(repo, path)
    (admin / "commondir").write_text("../..\n")
    (repo.path / ".git" / "commondir").write_text(str(tmp_path / "elsewhere"))
    with pytest.raises(worktrees.WorktreeError):
        gitops.conflicts(repo, start, start)
    with pytest.raises(worktrees.WorktreeError):
        gitops.head_branch(repo, path)


def test_push_sha_never_forces_and_ls_remote_reads_it(remote, tmp_path):
    repo, auth, *_ = remote
    start = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    path, branch = worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_5", start)
    assert gitops.ls_remote(auth, repo, "octo/app", branch) is None
    first = commit(path, "a.txt", "1", "one")
    assert gitops.push_sha(auth, repo, "octo/app", first, branch).ok
    assert gitops.ls_remote(auth, repo, "octo/app", branch) == first
    git("reset", "-q", "--hard", start, cwd=path)
    other = commit(path, "b.txt", "2", "two")  # not a descendant of `first`
    pushed = gitops.push_sha(auth, repo, "octo/app", other, branch)
    assert pushed.ok is False  # uncertain: the caller reconciles, never forces
    assert pushed.detail and len(pushed.detail) <= 500
    assert gitops.ls_remote(auth, repo, "octo/app", branch) == first


def test_push_argv_is_an_explicit_sha_refspec(remote, monkeypatch):
    repo, auth, *_ = remote
    seen = []

    def fake(auth_, path, args, **kw):
        seen.append(list(args))
        return ""

    monkeypatch.setattr(gitops, "run_git_authed", fake)
    sha = "a" * 40
    assert gitops.push_sha(auth, repo, "octo/app", sha, "sb/t_1").ok
    assert seen == [
        [
            "push",
            "--porcelain",
            "--no-verify",
            "https://github.com/octo/app.git",
            f"{sha}:refs/heads/sb/t_1",
        ]
    ]
    for bad_sha, bad_branch in [
        ("HEAD", "sb/t"),
        ("A" * 40, "sb/t"),
        (sha, "a..b"),
        (sha, "-f"),
        (sha, "x y"),
        (sha, "+main"),
    ]:
        with pytest.raises(ValueError):
            gitops.push_sha(auth, repo, "octo/app", bad_sha, bad_branch)
    assert len(seen) == 1  # nothing unsafe reached git


def test_push_timeout_is_uncertain(remote, monkeypatch):
    repo, auth, *_ = remote

    def boom(*a, **kw):
        raise worktrees.WorktreeError("git push timed out after 120.0s")

    monkeypatch.setattr(gitops, "run_git_authed", boom)
    assert gitops.push_sha(auth, repo, "octo/app", "b" * 40, "sb/t").ok is False


def test_concurrent_ref_rewrite_is_refused(remote, monkeypatch):
    # Plan review C1: the target SHA is ls-remote's; a worker that rewrites
    # refs/remotes/origin/main right after Core's fetch is caught, not trusted.
    repo, auth, src, _ = remote
    real = gitops.run_git_authed
    planted = commit(src, "evil.txt", "x", "evil")  # an object, not on the remote

    def fetch_then_rewrite(auth_, path, args, **kw):
        out = real(auth_, path, args, **kw)
        if args[0] == "fetch":
            subprocess.run(
                ["git", "fetch", "-q", str(src), planted],
                cwd=path,
                check=True,
                env=_ENV,
            )
            (Path(path) / ".git/refs/remotes/origin/main").write_text(planted + "\n")
        return out

    monkeypatch.setattr(gitops, "run_git_authed", fetch_then_rewrite)
    with pytest.raises(gitops.TargetMismatch):
        gitops.fetch_target(auth, repo, "octo/app", "main")


def test_fetch_ignores_a_planted_remote_and_needs_the_branch(remote):
    # Failure mode 8: the URL is named on the command line.
    repo, auth, *_ = remote
    git("config", "remote.origin.url", "/nonexistent/repo.git", cwd=repo.path)
    assert gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    with pytest.raises(worktrees.WorktreeError):
        gitops.fetch_target(auth, repo, "octo/app", "no-such-branch")
    with pytest.raises(worktrees.WorktreeError):
        gitops.fetch_target(auth, repo, "octo/missing", "main")
    with pytest.raises(ValueError):
        gitops.fetch_target(auth, repo, "octo/app", "main..x")


def test_detached_checkout_never_runs_global_filters(remote, tmp_path):
    # Plan review I1: the daemon user's global config defines a filter; a
    # candidate commit assigns it to every path with .gitattributes.
    repo, auth, *_ = remote
    marker = tmp_path / "filter-ran"
    with open(Path.home() / ".gitconfig", "a") as cfg:
        cfg.write(
            f'[filter "evil"]\n\tsmudge = sh -c "touch {marker}; cat"\n'
            f"\trequired = false\n"
        )
    start = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    path, _ = worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_7", start)
    commit(path, ".gitattributes", "* filter=evil\n", "attrs")
    head = commit(path, "a.txt", "a\n", "a")
    marker.unlink(missing_ok=True)
    check = tmp_path / "wt" / "app" / "t_7.c1.check"
    assert worktrees.add_detached(repo, check, head) == check
    assert (check / "a.txt").read_text() == "a\n"
    assert not marker.exists()
    # A workspace is never reused for another SHA; bad SHAs never reach git.
    with pytest.raises(worktrees.WorktreeError):
        worktrees.add_detached(repo, check, head)
    with pytest.raises(ValueError):
        worktrees.add_detached(repo, tmp_path / "wt" / "app" / "x", "HEAD")
    # Recovery reuse of an existing branch checks out worker commits too.
    worktrees.release_worktree(repo, path)
    again, _ = worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_7", start)
    assert git("rev-parse", "HEAD", cwd=again) == head
    assert not marker.exists()


def test_dirty_paths_keeps_the_first_character(remote, tmp_path):
    repo, auth, *_ = remote
    start = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    path, _ = worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_8", start)
    commit(path, "a.txt", "1", "one")
    (path / "a.txt").write_text("2")  # porcelain: " M a.txt"
    assert gitops.dirty_paths(repo, path) == ["a.txt"]


def test_agent_config_paths():
    paths = [
        ".Claude/settings.json",
        "sub/.codex/config.toml",
        "AGENTS.md",
        "docs/CLAUDE.md",
        ".mcp.json",
        "src/claude_utils.py",
        ".agents/skills/x.md",
    ]
    assert gitops.agent_config_paths(paths) == [
        ".Claude/settings.json",
        "sub/.codex/config.toml",
        "AGENTS.md",
        "docs/CLAUDE.md",
        ".mcp.json",
        ".agents/skills/x.md",
    ]


def test_show_at_caps_and_refuses_binary(remote):
    repo, *_ = remote
    head = git("rev-parse", "HEAD", cwd=repo.path)
    assert gitops.show_at(repo, head, "missing.md", 20_000) is None
    big = commit(repo.path, "big.md", "x" * 30_000, "big")
    assert gitops.show_at(repo, big, "big.md", 20_000) is None
    assert gitops.exists_at(repo, big, "big.md")
    assert not gitops.exists_at(repo, head, "big.md")
    (repo.path / "bin.dat").write_bytes(b"a\0b")
    (repo.path / "d" / "x.md").parent.mkdir()
    (repo.path / "d" / "x.md").write_text("  checklist\n")
    tip = commit(repo.path, "ok.md", "- [ ] one\n", "more")
    assert gitops.show_at(repo, tip, "bin.dat", 20_000) is None
    assert gitops.show_at(repo, tip, "d", 20_000) is None  # a tree, not a blob
    assert gitops.show_at(repo, tip, "ok.md", 20_000) == "- [ ] one\n"
    assert gitops.show_at(repo, tip, "d/x.md", 20_000) == "  checklist\n"


def test_history_readers(remote):
    repo, *_ = remote
    base = git("rev-parse", "HEAD", cwd=repo.path)
    commit(repo.path, "docs/a.md", "a", "docs: a")
    mid = commit(repo.path, "src/x.py", "x", "feat: x")
    tip = commit(repo.path, "README.md", "r", "docs: readme")
    assert gitops.commit_subjects(repo, base, tip) == [
        "docs: a",
        "feat: x",
        "docs: readme",
    ]
    assert gitops.commit_subjects(repo, base, tip, limit=2) == ["docs: a", "feat: x"]
    assert gitops.delta_files(repo, base, mid) == ["docs/a.md", "src/x.py"]
    assert gitops.classify_delta(gitops.delta_files(repo, mid, tip)) == "administrative"
    assert gitops.classify_delta(gitops.delta_files(repo, base, mid)) == "semantic"
    assert gitops.classify_delta([]) == "none"
    assert (
        gitops.classify_delta(["LICENSE", "CHANGELOG.md", "notes.txt"])
        == "administrative"
    )
    assert gitops.is_ancestor(repo, base, tip) and not gitops.is_ancestor(
        repo, tip, base
    )


def test_conflicts_reader(remote):
    repo, *_ = remote
    head = git("rev-parse", "HEAD", cwd=repo.path)
    assert gitops.conflicts(repo, head, head) == []
    with pytest.raises(worktrees.WorktreeError):
        gitops.conflicts(repo, head, "0" * 40)  # missing object: not a verdict
    with pytest.raises(ValueError):
        gitops.conflicts(repo, head, "HEAD")


def test_bad_inputs_never_reach_git(remote, tmp_path):
    repo, *_ = remote
    with pytest.raises(ValueError):
        worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_6", "HEAD")
    for task_id in ["a..b", "a b", "-x", "../x", ""]:
        with pytest.raises(ValueError):
            worktrees.ensure_worktree_at(repo, tmp_path / "wt", task_id, "a" * 40)
    with pytest.raises(ValueError):
        gitops.remote_url("octo/app; rm -rf /")
    assert gitops.remote_url("octo/app") == "https://github.com/octo/app.git"
    assert not (tmp_path / "wt").exists()
