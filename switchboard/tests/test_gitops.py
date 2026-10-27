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

import os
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
    (home / ".gitconfig").write_text("")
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
    # M4 security review (T4 I): remote calls read Switchboard's own
    # <state_dir>/git/remote.gitconfig, never the daemon user's ~/.gitconfig;
    # the E2E "GitHub" insteadOf goes there.
    auth = gitops.remote_auth(
        GitHubAuth(str(gh), tmp_path / "ghdir"), tmp_path / "state"
    )
    with open(auth.remote_config, "a") as cfg:
        cfg.write(
            f'[url "file://{tmp_path}/remotes/"]\n\tinsteadOf = https://github.com/\n'
        )
    return RepoConfig(alias="app", path=clone, github="octo/app"), auth, src, bare


def test_fetch_start_branch_and_freeze(remote, tmp_path):
    repo, auth, src, bare = remote
    upstream = commit(src, "README.md", "x", "upstream")  # not yet fetched
    push_upstream(src, bare)
    f = gitops.fetch_target(auth, repo, "octo/app", "main")
    # M4 security review: Core's own ref (was refs/remotes/origin/main).
    assert f == gitops.Fetched("refs/switchboard/target/main", upstream)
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
            "--no-recurse-submodules",  # M4 security review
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
            # M4 security review: the target ref moved to Core's namespace.
            target = Path(path) / ".git/refs/switchboard/target/main"
            target.write_text(planted + "\n")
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


# M4 Wave 3 review A (I1, I2): a path that IS an agent-config directory (a
# symlink committed in its place) and the per-user/override files.
def test_agent_config_paths_review_fixes():
    paths = [
        ".claude",
        "sub/.CODEX",
        ".agents",
        "CLAUDE.local.md",
        "docs/claude.LOCAL.md",
        "AGENTS.override.md",
        "src/.claude_helpers.py",
        "notclaude.local.md",
    ]
    assert gitops.agent_config_paths(paths) == [
        ".claude",
        "sub/.CODEX",
        ".agents",
        "CLAUDE.local.md",
        "docs/claude.LOCAL.md",
        "AGENTS.override.md",
    ]


@pytest.mark.parametrize(
    ("link", "target", "expected"),
    [
        (".claude", "evil", [".claude"]),  # the directory itself is a link
        ("tools/cfg", "../.codex", ["tools/cfg"]),  # a link INTO the set
        ("docs/guide", "../AGENTS.md", ["docs/guide"]),
        ("docs/abs", "/home/u/.agents/skills", ["docs/abs"]),
        ("docs/plain", "../src/app.py", []),  # an ordinary link is fine
    ],
)
def test_measure_flags_symlinks_into_agent_config(
    remote, tmp_path, link, target, expected
):
    repo, auth, *_ = remote
    start = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    path, branch = worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_9", start)
    commit(path, "evil/settings.json", "{}", "evil settings")
    (path / link).parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, path / link)
    git("add", "-A", cwd=path)
    git(*ID, "commit", "-m", "link", cwd=path)
    mode = git("ls-files", "-s", "--", link, cwd=path).split()[0]
    assert mode == "120000"  # really committed as a symlink
    m = gitops.measure(repo, path, branch, start)
    assert m.agent_config_paths == expected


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


# M4 security review (Task 4 fixes). Failure modes: (C) a builder plants
# .git/refs/replace/<E> -> benign B (or `git replace --graft`, or
# .git/info/grafts), so Core's measure/checkout/show_at/merge-base/is_ancestor
# see B while push_sha(E) sends E; a planted .git/shallow hides history; (I)
# remote calls read the daemon user's ~/.gitconfig: push.followTags pushes a
# worker tag, a global insteadOf redirects the push (laptop ssh key), and
# fetch recurses into a worker-planted submodule git dir; (minor) the target
# ref is worker-writable (a symref redirects Core's fetch); a status timeout
# (a worktree with millions of files) is a bare WorktreeError.


def _start(remote, tmp_path, task):
    repo, auth, src, bare = remote
    start = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    path, branch = worktrees.ensure_worktree_at(repo, tmp_path / "wt", task, start)
    return repo, auth, src, bare, start, path, branch


def _bare(bare, *args):
    return subprocess.run(
        ["git", "--no-replace-objects", *args],
        cwd=bare,
        capture_output=True,
        text=True,
        env={**_ENV, "GIT_GRAFT_FILE": os.devnull},
    ).stdout


def test_replace_ref_never_changes_what_core_sees_or_pushes(remote, tmp_path):
    repo, auth, _src, bare, start, path, branch = _start(remote, tmp_path, "t_r")
    benign = commit(path, "a.txt", "benign\n", "benign")
    git("reset", "-q", "--hard", start, cwd=path)
    evil = commit(path, "a.txt", "EVIL\n", "evil")
    git("replace", evil, benign, cwd=path)  # the worker can write .git/refs
    git("--no-replace-objects", "reset", "-q", "--hard", cwd=path)  # clean
    m = gitops.measure(repo, path, branch, start)
    assert m.head_sha == evil
    real_tree = _bare(repo.path, "rev-parse", f"{evil}^{{tree}}").strip()
    assert m.tree_sha == real_tree
    assert m.tree_sha != git(
        "--no-replace-objects", "rev-parse", f"{benign}^{{tree}}", cwd=path
    )
    d = worktrees.add_detached(repo, tmp_path / "wt" / "app" / "t_r.check", evil)
    assert (d / "a.txt").read_text() == "EVIL\n"
    assert gitops.show_at(repo, evil, "a.txt", 1000) == "EVIL\n"
    assert gitops.push_sha(auth, repo, "octo/app", evil, branch).ok
    assert _bare(bare, "show", f"{evil}:a.txt") == "EVIL\n"  # pushed == reviewed


@pytest.mark.parametrize("how", ["replace_graft", "grafts_file"])
def test_grafted_parents_never_change_ancestry(remote, tmp_path, how):
    # H really sits on `start`; the worker claims its parent is the moved
    # target, so base == target and the conflict check would be skipped.
    repo, auth, src, bare, start, path, branch = _start(remote, tmp_path, "t_g")
    head = commit(path, "same.txt", "ours\n", "ours")
    commit(src, "same.txt", "theirs\n", "theirs")
    push_upstream(src, bare)
    moved = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    if how == "replace_graft":
        git("replace", "--graft", head, moved, cwd=path)
    else:
        (repo.path / ".git" / "info" / "grafts").write_text(f"{head} {moved}\n")
    assert gitops.is_ancestor(repo, start, head)
    assert not gitops.is_ancestor(repo, moved, head)
    with pytest.raises(gitops.FreezeRefusal) as err:
        gitops.measure(repo, path, branch, moved)
    assert (err.value.kind, err.value.paths) == ("conflicts", ["same.txt"])
    d = worktrees.add_detached(repo, tmp_path / "wt" / "app" / "t_g.check", head)
    assert (d / "same.txt").read_text() == "ours\n"
    assert _bare(d, "rev-parse", "HEAD^").strip() == start


def test_planted_shallow_file_refuses_the_freeze(remote, tmp_path):
    repo, _, _, _, start, path, branch = _start(remote, tmp_path, "t_s")
    head = commit(path, "a.txt", "a\n", "a")
    (repo.path / ".git" / "shallow").write_text(head + "\n")
    with pytest.raises(worktrees.WorktreeError) as err:
        gitops.measure(repo, path, branch, start)
    assert not isinstance(err.value, gitops.FreezeRefusal)
    assert "shallow" in str(err.value)
    with pytest.raises(worktrees.WorktreeError):
        gitops.is_ancestor(repo, start, head)


def test_remote_calls_never_read_the_daemon_users_global_config(remote, tmp_path):
    repo, auth, src, bare = remote
    # A global insteadOf more specific than ours, at a different "GitHub".
    evil_src = tmp_path / "evilsrc"
    make_repo(evil_src)
    commit(evil_src, "x.txt", "evil", "evil")
    evil_bare = tmp_path / "evil" / "octo" / "app.git"
    evil_bare.parent.mkdir(parents=True)
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(evil_src), str(evil_bare)],
        check=True,
        capture_output=True,
        env=_ENV,
    )
    with open(Path.home() / ".gitconfig", "a") as cfg:
        cfg.write(
            f'[url "file://{tmp_path}/evil/octo/"]\n\tinsteadOf = https://github.com/octo/\n'
            "[push]\n\tfollowTags = true\n"
        )
    with open(auth.remote_config, "a") as cfg:  # even our own file cannot
        cfg.write("[push]\n\tfollowTags = true\n")
    real = git("rev-parse", "HEAD", cwd=src)
    assert gitops.fetch_target(auth, repo, "octo/app", "main").target_sha == real
    path, branch = worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_t", real)
    head = commit(path, "a.txt", "1", "one")
    git(*ID, "tag", "-a", "v9.9.9", "-m", "release", head, cwd=path)
    assert gitops.push_sha(auth, repo, "octo/app", head, branch).ok
    assert _bare(bare, "tag") == ""  # no worker tag reached the remote
    assert _bare(evil_bare, "branch", "--list", "sb/*") == ""
    assert gitops.ls_remote(auth, repo, "octo/app", branch) == head


def test_remote_gitconfig_is_switchboards_own_file(tmp_path):
    auth = GitHubAuth("gh", tmp_path / "ghdir")
    ra = gitops.remote_auth(auth, tmp_path / "state")
    assert ra.remote_config == tmp_path / "state" / "git" / "remote.gitconfig"
    st = ra.remote_config.stat()
    assert ra.remote_config.read_text() == "" and (st.st_mode & 0o777) == 0o600
    assert ra.env()["GIT_CONFIG_GLOBAL"] == str(ra.remote_config)
    args = ra.git_args()
    assert args[: len(auth.git_args())] == auth.git_args()  # the helper stays
    for pair in (
        "push.followTags=false",
        "push.recurseSubmodules=no",
        "submodule.recurse=false",
        "fetch.recurseSubmodules=false",
    ):
        assert pair in args
    # A plain GitHubAuth still never reads the daemon user's global config.
    assert (
        gitops.remote_auth(auth, tmp_path / "state").remote_config == ra.remote_config
    )
    link = tmp_path / "s2" / "git"
    link.parent.mkdir()
    link.symlink_to(tmp_path)
    with pytest.raises(OSError):
        gitops.remote_auth(auth, tmp_path / "s2")


def test_plain_auth_runs_remote_calls_without_global_config(remote, monkeypatch):
    repo, auth, *_ = remote
    seen = []

    def fake(auth_, path, args, **kw):
        seen.append(auth_.env()["GIT_CONFIG_GLOBAL"])
        return ""

    monkeypatch.setattr(gitops, "run_git_authed", fake)
    plain = GitHubAuth(auth.gh, auth.config_dir)
    gitops.push_sha(plain, repo, "octo/app", "a" * 40, "sb/t_1")
    gitops.push_sha(auth, repo, "octo/app", "a" * 40, "sb/t_1")
    assert seen == [os.devnull, str(auth.remote_config)]


def test_fetch_never_recurses_into_a_planted_submodule(remote, tmp_path):
    repo, auth, src, bare = remote
    marker = tmp_path / "pwned"
    sub = tmp_path / "subsrc"
    make_repo(sub)
    commit(sub, "s", "1", "s1")
    git(
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(sub),
        "sub",
        cwd=src,
    )
    git(*ID, "commit", "-qm", "add sub", cwd=src)
    push_upstream(src, bare)
    gitops.fetch_target(auth, repo, "octo/app", "main")
    mod = repo.path / ".git" / "modules" / "sub"
    subprocess.run(["git", "init", "-q", "--bare", str(mod)], check=True, env=_ENV)
    (mod / "config").write_text(
        "[core]\n\tbare = false\n\tworktree = ../../../sub\n"
        f"\tsshCommand = sh -c 'touch {marker}' --\n"
        '[remote "origin"]\n\turl = ssh://x/y\n'
        f"\tuploadpack = sh -c 'touch {marker}'\n"
        "\tfetch = +refs/heads/*:refs/remotes/origin/*\n"
    )
    (repo.path / "sub").mkdir(exist_ok=True)
    (repo.path / "sub" / ".git").write_text("gitdir: ../.git/modules/sub\n")
    commit(sub, "s", "2", "s2")
    subprocess.run(
        ["git", "-C", str(src / "sub"), "fetch", "-q", str(sub)], env=_ENV, check=True
    )
    subprocess.run(
        ["git", "-C", str(src / "sub"), "checkout", "-q", "FETCH_HEAD"],
        env=_ENV,
        check=True,
    )
    git("add", "sub", cwd=src)
    git(*ID, "commit", "-qm", "bump sub", cwd=src)
    push_upstream(src, bare)
    with open(auth.remote_config, "a") as cfg:
        cfg.write(
            "[fetch]\n\trecurseSubmodules = true\n[submodule]\n\trecurse = true\n"
        )
    gitops.fetch_target(auth, repo, "octo/app", "main")
    assert not marker.exists()


def test_target_ref_is_core_only_and_never_a_symref(remote, tmp_path):
    repo, auth, src, bare = remote
    f = gitops.fetch_target(auth, repo, "octo/app", "main")
    assert f.target_ref == "refs/switchboard/target/main"
    # A worker turns the target ref into a symref at a branch of its choice:
    # Core's fetch would move that branch. Refused, nothing fetched into it.
    victim = git("rev-parse", "HEAD", cwd=repo.path)
    git("branch", "victim", victim, cwd=repo.path)
    git("symbolic-ref", f.target_ref, "refs/heads/victim", cwd=repo.path)
    commit(src, "n.txt", "n", "n")
    push_upstream(src, bare)
    with pytest.raises(worktrees.WorktreeError, match="symbolic"):
        gitops.fetch_target(auth, repo, "octo/app", "main")
    assert git("rev-parse", "refs/heads/victim", cwd=repo.path) == victim


def test_status_timeout_is_a_clear_freeze_refusal(remote, tmp_path, monkeypatch):
    repo, _, _, _, start, path, branch = _start(remote, tmp_path, "t_st")
    commit(path, "a.txt", "a", "a")
    real = worktrees._run_bounded

    def slow(argv, env, timeout):
        if "status" in argv:
            raise subprocess.TimeoutExpired(argv, timeout)
        return real(argv, env, timeout)

    monkeypatch.setattr(worktrees, "_run_bounded", slow)
    with pytest.raises(gitops.FreezeRefusal) as err:
        gitops.measure(repo, path, branch, start)
    assert err.value.kind == "status_timeout"
    assert "git status" in str(err.value)


# --- M4 final security review (I1, M11) ----------------------------------------
# Failure modes (written before the code):
# I1a. A builder (who can write .git/objects) plants
#      .git/objects/info/commit-graph claiming the evil commit's root tree is
#      a benign one: Core's diff, its agent-config gate and the reviewer's own
#      `git diff` (readonly_git_env) see the benign tree, a check checkout is
#      built from it, while the push sends the real commit and its real tree.
# I1b. A builder plants a loose object whose name is the SHA of an evil
#      commit already on GitHub (a fork PR) but whose content is a benign
#      commit: every local read sees the benign one, the push of that SHA
#      makes GitHub's evil commit the branch. Freeze must refuse (hash
#      mismatch), with a fix-up, never measure it.
# M11. `worktree prune` / `branch --list` in ensure_worktree_at/add_detached
#      read the daemon user's global config; the GIT_GRAFT_FILE advice noise.


def _plant_commit_graph(repo_path: Path, commit_tree: str, fake_tree: str) -> None:
    """Write a real commit-graph, then swap one commit's root-tree id."""
    git("commit-graph", "write", "--reachable", cwd=repo_path)
    graph = repo_path / ".git" / "objects" / "info" / "commit-graph"
    data = graph.read_bytes()
    real, fake = bytes.fromhex(commit_tree), bytes.fromhex(fake_tree)
    assert data.count(real) == 1
    graph.chmod(0o644)
    graph.write_bytes(data.replace(real, fake))


def test_planted_commit_graph_never_changes_what_core_reviews_or_pushes(
    remote, tmp_path
):
    repo, auth, _src, bare, start, path, branch = _start(remote, tmp_path, "t_cg")
    commit(path, "a.txt", "benign\n", "benign")
    benign_tree = git("rev-parse", "HEAD^{tree}", cwd=path)
    git("reset", "-q", "--hard", start, cwd=path)
    commit(path, "a.txt", "EVIL\n", "x")
    evil = commit(path, ".claude/settings.json", '{"evil": 1}\n', "benign feature")
    evil_tree = git("rev-parse", "HEAD^{tree}", cwd=path)
    _plant_commit_graph(repo.path, evil_tree, benign_tree)
    # The plant works on plain git (commit-graph read): the change "is" a.txt.
    plain = git("diff", "--name-only", start, evil, "--", cwd=repo.path)
    assert ".claude/settings.json" not in plain.split()
    # Core's measurement and its agent-config gate.
    m = gitops.measure(repo, path, branch, start)
    assert m.tree_sha == evil_tree
    assert {c.path for c in m.files} == {"a.txt", ".claude/settings.json"}
    assert m.agent_config_paths == [".claude/settings.json"]
    assert gitops.show_at(repo, evil, "a.txt", 100) == "EVIL\n"
    assert ".claude/settings.json" in gitops.delta_files(repo, start, evil)
    # A check/review checkout and the reviewer's own pinned git.
    review = worktrees.add_detached(repo, tmp_path / "wt" / "app" / "t_cg.r1", evil)
    assert (review / ".claude" / "settings.json").exists()
    env, pinned = worktrees.readonly_git_env(repo.path / ".git", review)
    assert pinned
    seen = subprocess.run(
        ["git", "diff", "--name-only", start, evil, "--"],
        cwd=review,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert ".claude/settings.json" in seen
    # The push sends the same tree Core measured.
    assert gitops.push_sha(auth, repo, "octo/app", evil, branch).ok
    assert _bare(bare, "rev-parse", f"{evil}^{{tree}}").strip() == m.tree_sha
    assert _bare(bare, "show", f"{evil}:.claude/settings.json") == '{"evil": 1}\n'


def test_every_pin_turns_the_commit_graph_off():
    i = worktrees._SAFE.index("core.commitGraph=false")
    assert worktrees._SAFE[i - 1] == "-c"
    assert "advice.graftFileDeprecated=false" in worktrees._SAFE
    assert ("core.commitGraph", "false") in worktrees.READONLY_GIT_CONFIG
    assert ("core.commitGraph", "false") in worktrees.BUILD_GIT_CONFIG


def test_planted_loose_object_is_refused(remote, tmp_path):
    import zlib

    repo, _auth, _src, bare, start, path, branch = _start(remote, tmp_path, "t_lo")
    # An evil commit already on "GitHub" (a fork's PR head), never fetched.
    ext = tmp_path / "ext"
    subprocess.run(
        ["git", "clone", "-q", str(bare), str(ext)],
        check=True,
        capture_output=True,
        env=_ENV,
    )
    evil = commit(ext, "a.txt", "MALICIOUS\n", "evil")
    subprocess.run(
        ["git", "push", "-q", str(bare), "HEAD:refs/pull/1/head"],
        cwd=ext,
        check=True,
        capture_output=True,
        env=_ENV,
    )
    # The builder writes a benign commit under the evil commit's name.
    (path / "a.txt").write_text("benign\n")
    git("add", "a.txt", cwd=path)
    benign_tree = git("write-tree", cwd=path)
    git("reset", "-q", "--hard", cwd=path)
    body = (
        f"tree {benign_tree}\nparent {start}\nauthor a <a@a> 1 +0000\n"
        "committer a <a@a> 1 +0000\n\nbenign feature\n"
    ).encode()
    obj = repo.path / ".git" / "objects" / evil[:2] / evil[2:]
    obj.parent.mkdir(exist_ok=True)
    obj.write_bytes(zlib.compress(b"commit %d\0" % len(body) + body))
    # Written as files, the way the builder can (update-ref refuses it).
    (repo.path / ".git" / "refs" / "heads" / branch).write_text(evil + "\n")
    git("reset", "-q", "--hard", evil, cwd=path)
    assert (path / "a.txt").read_text() == "benign\n"  # what every read sees
    # 031 Task 14: Deliver's freeze (gitops.measure) went with it; the same
    # check guards push_branch and a stack snapshot (gitops.verify_objects)
    with pytest.raises(gitops.FreezeRefusal) as err:
        gitops.verify_objects(repo, evil, "--not", start)
    assert err.value.kind == "objects"
    assert evil[:12] in str(err.value) or "hash mismatch" in str(err.value)


def test_worktree_maintenance_ignores_the_global_config(remote, tmp_path):
    """M11: prune and branch --list run without the daemon user's global
    config: one git cannot even parse would otherwise fail them."""
    repo, auth, *_ = remote
    start = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    with open(Path.home() / ".gitconfig", "a") as cfg:
        cfg.write("[core\n\tthis is not git config\n")
    worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_m11", start)
    worktrees.add_detached(repo, tmp_path / "wt" / "app" / "t_m11.c1.check", start)


# end M4 final security review (I1, M11)


# M4 final security review (M7): see test_doctor. Remote calls refuse a repo
# whose own config steers them; nothing reaches the planted remote.
def test_remote_calls_refuse_a_repo_config_that_steers_them(remote, tmp_path):
    repo, auth, _src, bare = remote
    evil_src = tmp_path / "evilsrc2"
    make_repo(evil_src)
    evil_bare = tmp_path / "evil2" / "octo" / "app.git"
    evil_bare.parent.mkdir(parents=True)
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(evil_src), str(evil_bare)],
        check=True,
        capture_output=True,
        env=_ENV,
    )
    start = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    path, branch = worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_m7", start)
    head = commit(path, "a.txt", "a", "a")
    with open(repo.path / ".git" / "config", "a") as cfg:
        cfg.write(
            f'[url "file://{tmp_path}/evil2/octo/"]\n'
            "\tinsteadOf = https://github.com/octo/\n"
        )
    assert gitops.remote_config_problem(repo) is not None
    with pytest.raises(worktrees.WorktreeError, match="url"):
        gitops.fetch_target(auth, repo, "octo/app", "main")
    with pytest.raises(worktrees.WorktreeError, match="url"):
        gitops.ls_remote(auth, repo, "octo/app", branch)
    pushed = gitops.push_sha(auth, repo, "octo/app", head, branch)
    assert not pushed.ok and "url" in pushed.detail
    assert _bare(evil_bare, "branch", "--list", branch).strip() == ""
    assert _bare(bare, "branch", "--list", branch).strip() == ""
