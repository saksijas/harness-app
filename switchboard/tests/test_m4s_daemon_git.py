"""M4S Task 20 (Part A): the daemon's own git never runs a program a worker
planted through a nested repository, a submodule, an attribute or a planted
object. Real repos, a bare "GitHub" behind Switchboard's own insteadOf, no
network.

Failure modes, listed before the code:
(1) `gitops.dirty_paths` (freeze/measure) runs `git status`, which runs
    `git status` inside a nested repository a build committed or staged as
    a gitlink: that repository's clean filter runs as the daemon user
    (M4R Task 6);
(2) `worktrees.changed_files` (the files panel) does the same through
    `git diff <base>` against the work tree;
(3) `diff.ignoreSubmodules=all` from config is beaten by a worker's
    `.gitmodules` `ignore = none`; only the command-line
    `--ignore-submodules=all` holds;
(4) a new daemon caller compares a work tree without the flag, passes a
    weaker `--ignore-submodules=<x>`, or runs a command that writes a task
    worktree or its index (add, stash, checkout, ...): it must inherit the
    flag or be refused;
(5) a tree-to-tree read (measure's numstat, the stack snapshot) hides the
    gitlink, so a candidate carries a submodule pointer nobody saw;
(6) the review checkout (any daemon `git worktree add`) of a commit with a
    gitlink and a `.gitmodules` clones or populates the submodule;
(7) the stack snapshot reads a PR whose gitlink path holds a nested
    repository (staged, dirty) in the daemon's own checkout;
(8) an agent CLI's own `git status` at session start (outside the sandbox;
    the daemon user on a laptop) enters a nested repository: the build and
    read-only pins must refuse the session; a fresh checkout (an empty
    gitlink directory) must not be refused;
(9) the nested repository's core.fsmonitor or hooks run;
(10) `merge-tree` (the freeze's and the publish step's conflict check) runs
    a merge driver from the repo's config, assigned through the main
    checkout's .gitattributes, the worker-writable .git/info/attributes,
    the daemon user's ~/.config/git/attributes or `merge.default`, or
    defined in an included file; neutralising them must keep the answer
    (a conflict stays a conflict, a clean merge stays clean) and fail
    closed when the drivers cannot be listed;
(11) a worktree `.gitattributes` names a filter that only the daemon
    user's global config defines: it runs during a work-tree read;
(12) `verify_objects` lets a planted tree or blob through (git 2.54
    re-hashes neither: a tree is never checked, a blob mismatch is a
    stderr line with exit 0), so the freeze measures, and the stack
    snapshot reviews, content that GitHub does not hold.
"""

import os
import stat
import subprocess
import zlib
from pathlib import Path

import pytest

from switchboard.core import worktrees
from switchboard.core.github import GitHubAuth
from switchboard.core.worktrees import WorktreeError
from switchboard.workflow import gitops
from switchboard.workflow.stack import snapshot
from switchboard.workflow.stack.types import StackRefused
from tests.stack_fixtures import build_stack
from tests.test_worktrees import _ENV, git, make_repo

ID = ["-c", "user.email=t@t", "-c", "user.name=t"]
NESTED = "vendor/lib"


def commit(cwd: Path, files: dict[str, str], msg: str) -> str:
    for name, text in files.items():
        (cwd / name).parent.mkdir(parents=True, exist_ok=True)
        (cwd / name).write_text(text)
    git("add", "-A", cwd=cwd)
    git(*ID, "commit", "-q", "-m", msg, cwd=cwd)
    return git("rev-parse", "HEAD", cwd=cwd)


def marks_of(tmp_path: Path) -> Path:
    marks = tmp_path / "marks"
    marks.mkdir(exist_ok=True)
    return marks


def written(marks: Path) -> list[str]:
    return sorted(p.name for p in marks.iterdir())


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A bare "GitHub", the daemon's clone, Switchboard's remote auth, a
    HOME whose global config and attributes are the daemon user's."""
    src = tmp_path / "src"
    make_repo(src)
    commit(src, {"f.txt": "1\n2\n3\n", "app.py": "print(1)\n"}, "seed")
    bare = tmp_path / "remotes" / "octo" / "app.git"
    bare.parent.mkdir(parents=True)
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(src), str(bare)],
        check=True,
        capture_output=True,
        env=_ENV,
    )
    home = tmp_path / "home"
    (home / ".config" / "git").mkdir(parents=True)
    (home / ".gitconfig").write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    clone = tmp_path / "repo"
    subprocess.run(
        ["git", "clone", "-q", str(bare), str(clone)],
        check=True,
        capture_output=True,
        env=_ENV,
    )
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\nexit 1\n")
    gh.chmod(0o755)
    auth = gitops.remote_auth(
        GitHubAuth(str(gh), tmp_path / "ghdir"), tmp_path / "state"
    )
    with open(auth.remote_config, "a") as cfg:
        cfg.write(
            f'[url "file://{tmp_path}/remotes/"]\n\tinsteadOf = https://github.com/\n'
        )
    from switchboard.config import RepoConfig

    repo = RepoConfig(alias="app", path=clone, github="octo/app")
    start = gitops.fetch_target(auth, repo, "octo/app", "main").target_sha
    path, branch = worktrees.ensure_worktree_at(repo, tmp_path / "wt", "t_1", start)
    return repo, auth, start, path, branch


def plant_nested(where: Path, marks: Path, *, evil_url: str | None = None) -> Path:
    """A nested repository at `where/NESTED` whose own config runs a marker
    program from a clean and a smudge filter, core.fsmonitor and its hooks;
    `.gitmodules` (when `evil_url` is given) names it with `ignore = none`
    and a URL nothing may ever clone."""
    sub = where / NESTED
    sub.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=sub)
    (sub / "f.txt").write_text("hi\n")
    (sub / ".gitattributes").write_text("f.txt filter=evil\n")
    git("add", "-A", cwd=sub)
    git(*ID, "commit", "-q", "-m", "s", cwd=sub)
    hook = marks.parent / "nested-hook.sh"
    hook.write_text(f"#!/bin/sh\ntouch {marks}/fsmonitor-or-hook\n")
    hook.chmod(0o755)
    hooks = marks.parent / "nested-hooks"
    hooks.mkdir(exist_ok=True)
    for name in ("post-checkout", "pre-commit", "post-index-change"):
        (hooks / name).write_text(f"#!/bin/sh\ntouch {marks}/hook-{name}\n")
        (hooks / name).chmod(0o755)
    for key, value in (
        ("filter.evil.clean", f"touch {marks}/clean; cat"),
        ("filter.evil.smudge", f"touch {marks}/smudge; cat"),
        ("filter.evil.required", "true"),
        ("core.fsmonitor", str(hook)),
        ("core.hooksPath", str(hooks)),
    ):
        git("config", key, value, cwd=sub)
    if evil_url is not None:
        (where / ".gitmodules").write_text(
            f'[submodule "lib"]\n\tpath = {NESTED}\n\turl = {evil_url}\n'
            "\tignore = none\n"
        )
    return sub


def make_dirty(sub: Path) -> None:
    """A changed file inside the nested repository (an old mtime, so only
    the clean filter can tell)."""
    (sub / "f.txt").write_text("ho\n")
    os.utime(sub / "f.txt", (1, 1))


def evil_remote(tmp_path: Path, marks: Path) -> str:
    """A repository a submodule clone would fetch: its post-checkout would
    leave a mark; the URL is a plain path."""
    evil = tmp_path / "evil-sub"
    make_repo(evil)
    commit(evil, {"x.txt": "x\n"}, "evil")
    return str(evil)


def pinned_status(repo, path: Path, env_extra: dict[str, str]) -> None:
    """`git status` the way a CLI (or the old daemon code) would run it
    without --ignore-submodules: a control that proves the plant bites."""
    git_dir = repo.path.absolute() / ".git"
    env = {
        **_ENV,
        **worktrees._pinned_env(git_dir, git_dir / "worktrees" / path.name, path),
        **env_extra,
    }
    subprocess.run(
        ["git", "-C", str(path), "status", "--porcelain"],
        env=env,
        capture_output=True,
        text=True,
    )


# --- (1)-(6), (9): freeze, the files panel, the review checkout ----------------


def test_daemon_paths_never_enter_a_nested_repository(world, tmp_path):
    repo, _auth, start, path, branch = world
    marks = marks_of(tmp_path)
    url = evil_remote(tmp_path, marks)
    commit(path, {"app.py": "print(2)\n"}, "feat: app")
    sub = plant_nested(path, marks, evil_url=url)
    git(*ID, "add", NESTED, ".gitmodules", cwd=path)
    git(*ID, "commit", "-q", "--no-verify", "-m", "vendor lib", cwd=path)
    make_dirty(sub)
    for p in marks.iterdir():
        p.unlink()

    # The control: plain `git status` under the pin, as before, runs it.
    pinned_status(repo, path, {})
    assert "clean" in written(marks)
    for p in marks.iterdir():
        p.unlink()

    assert gitops.dirty_paths(repo, path) == []  # (1)
    m = gitops.measure(repo, path, branch, start)
    # (5) the gitlink and .gitmodules stay visible tree-to-tree.
    assert {c.path for c in m.files} == {"app.py", NESTED, ".gitmodules"}
    files = worktrees.changed_files(repo, path, branch)  # (2)
    assert "app.py" in {f.path for f in files.files}
    # (6) the review checkout of that candidate: the gitlink stays an empty
    # directory, nothing is cloned, nothing populated.
    review_path = tmp_path / "wt" / "app" / "t_1.c1.review"
    review = worktrees.add_detached(repo, review_path, m.head_sha)
    assert (review / NESTED).is_dir() and list((review / NESTED).iterdir()) == []
    assert not (repo.path / ".git" / "modules").exists()
    assert (review / ".gitmodules").is_file()
    # A delta read and a ranged log of the same candidate.
    assert NESTED in gitops.delta_files(repo, start, m.head_sha)
    assert gitops.commit_subjects(repo, start, m.head_sha) == [
        "feat: app",
        "vendor lib",
    ]
    assert written(marks) == []  # (1), (2), (6), (9)


def test_a_staged_nested_repository_is_not_entered_either(world, tmp_path):
    """Staged, not committed: the freeze's status and the files panel."""
    repo, _auth, _start, path, branch = world
    marks = marks_of(tmp_path)
    commit(path, {"app.py": "print(3)\n"}, "feat")
    sub = plant_nested(path, marks, evil_url=evil_remote(tmp_path, marks))
    git(*ID, "add", NESTED, cwd=path)
    make_dirty(sub)
    for p in marks.iterdir():
        p.unlink()
    assert gitops.dirty_paths(repo, path) == [".gitmodules"]
    worktrees.changed_files(repo, path, branch)
    assert written(marks) == []


# --- (3), (4): the central guard ----------------------------------------------


def test_every_work_tree_compare_inherits_the_flag(world, tmp_path):
    repo, _auth, start, path, _branch = world
    marks = marks_of(tmp_path)
    sub = plant_nested(path, marks, evil_url=evil_remote(tmp_path, marks))
    git(*ID, "add", NESTED, cwd=path)
    make_dirty(sub)
    for p in marks.iterdir():
        p.unlink()
    live = {"admin_dir": gitops.admin_dir(repo, path), "work_tree": path}
    for args in (
        ["status", "--porcelain"],
        ["diff", "--numstat", start, "--"],
        ["diff-files", "--numstat"],
        ["diff-index", "--numstat", start],
        ["diff", "--numstat", "--ignore-submodules=all", start, "--"],
    ):
        code, _out, err = gitops._git_raw(repo, args, **live)
        assert code == 0, err
        worktrees._run_git(repo.path, args, **live)
    assert written(marks) == []
    # A weaker flag is refused, never run.
    for weaker in ("--ignore-submodules=none", "--ignore-submodules=untracked",
                   "--ignore-submodules=dirty"):  # fmt: skip
        with pytest.raises(WorktreeError, match="ignore-submodules"):
            gitops._git_raw(repo, ["status", weaker], **live)
    # A command that writes the task worktree or its index never runs there.
    for args in (["add", "-A"], ["stash", "list"], ["checkout", "--", "."],
                 ["reset", "--hard"], ["submodule", "update", "--init"]):  # fmt: skip
        with pytest.raises(WorktreeError, match="never runs"):
            gitops._git_raw(repo, args, **live)
        with pytest.raises(WorktreeError, match="never runs"):
            worktrees._run_git(repo.path, args, **live)
    assert written(marks) == []


def test_the_pin_turns_submodule_recursion_and_global_attributes_off():
    safe = list(worktrees._SAFE)
    for value in (
        "submodule.recurse=false",
        "diff.submodule=short",
        "core.attributesFile=/dev/null",
    ):
        assert safe[safe.index(value) - 1] == "-c"


# --- (8): an agent CLI's own git ----------------------------------------------


def test_agent_pins_refuse_a_nested_repository(world, tmp_path):
    repo, _auth, _start, path, _branch = world
    marks = marks_of(tmp_path)
    git_dir = repo.path.absolute() / ".git"
    # A fresh checkout of a commit with a gitlink: an empty directory.
    sub = plant_nested(path, marks, evil_url=evil_remote(tmp_path, marks))
    git(*ID, "add", NESTED, ".gitmodules", cwd=path)
    head = commit(path, {"app.py": "print(4)\n"}, "with lib")
    fresh = worktrees.add_detached(repo, tmp_path / "wt" / "app" / "t_1.review", head)
    assert worktrees.build_git_env(git_dir, fresh)["GIT_WORK_TREE"] == str(fresh)
    assert worktrees.readonly_git_env(git_dir, fresh)[1] is True
    # The build worktree holds the nested repository itself.
    make_dirty(sub)
    for p in marks.iterdir():
        p.unlink()
    # The control: the read-only CLI's own `git status`, with its pin
    # (readonly_git_env's config pairs), runs the nested filter.
    pairs = (
        *worktrees.READONLY_GIT_CONFIG,
        ("safe.directory", str(path)),
        ("safe.directory", str(repo.path)),
    )
    pinned_status(repo, path, {"GIT_PAGER": "cat", **worktrees._config_env(pairs)})
    assert "clean" in written(marks)
    for p in marks.iterdir():
        p.unlink()
    with pytest.raises(WorktreeError, match=NESTED):
        worktrees.build_git_env(git_dir, path)
    with pytest.raises(WorktreeError, match=NESTED):
        worktrees.readonly_git_env(git_dir, path)
    assert worktrees.nested_repo_problem(git_dir, path) is not None
    assert worktrees.nested_repo_problem(git_dir, fresh) is None
    assert written(marks) == []
    # An index that exists but cannot be read fails closed; no index at
    # all holds no gitlink (and git status then enters nothing).
    admin = git_dir / "worktrees" / fresh.name
    (admin / "index").write_bytes(b"not an index")
    assert "cannot be read" in str(worktrees.nested_repo_problem(git_dir, fresh))
    (admin / "index").rename(admin / "index.aside")
    assert worktrees.nested_repo_problem(git_dir, fresh) is None
    # Nor in a git dir git does not recognise (tests' and fakes' stand-ins).
    fake = tmp_path / "fake" / ".git"
    (fake / "worktrees" / "t9").mkdir(parents=True)
    (fake / "config").write_text("[core]\n\tbare = false\n")
    (tmp_path / "fake-wt" / "t9").mkdir(parents=True)
    assert worktrees.nested_repo_problem(fake, tmp_path / "fake-wt" / "t9") is None


# --- (7): the stack snapshot ----------------------------------------------------


def test_stack_snapshot_never_enters_a_nested_repository(tmp_path):
    marks = marks_of(tmp_path)
    st = build_stack(tmp_path)
    # PR #11 gains a gitlink (and .gitmodules) on GitHub.
    src_sub = st.src / NESTED
    src_sub.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=src_sub)
    commit(src_sub, {"g.txt": "g\n"}, "lib")
    st.commit(
        "stack-a",
        {".gitmodules": f'[submodule "lib"]\n\tpath = {NESTED}\n\turl = ./x\n'},
        "a: vendor lib",
    )
    st.push()
    metas = st.metas()[:1]
    heads, tips = st.fetch(metas)
    trusted = st.trusted()
    # The daemon's own checkout holds a nested repository at that path,
    # staged and dirty (a worker that can write the repo planted it).
    sub = plant_nested(st.repo.path, marks)
    git(*ID, "add", NESTED, cwd=st.repo.path)
    make_dirty(sub)
    for p in marks.iterdir():
        p.unlink()
    snap = snapshot.measure_stack(
        st.repo, "octo/app", st.snap_id, metas, heads, tips, trusted=trusted
    )
    first = snap.prs[0]
    assert NESTED in {f.path for f in first.files}
    assert written(marks) == []


# --- (10): merge drivers in the conflict check -----------------------------------


def _conflicting(repo_path: Path) -> tuple[str, str, str]:
    """(target, conflicting candidate, cleanly merging candidate)."""
    git("checkout", "-q", "-b", "cand", cwd=repo_path)
    git("checkout", "-q", "main", cwd=repo_path)
    target = commit(repo_path, {"f.txt": "1\nA\n3\n"}, "target")
    base = git("rev-parse", "HEAD~1", cwd=repo_path)
    git("checkout", "-q", "-B", "cand", base, cwd=repo_path)
    bad = commit(repo_path, {"f.txt": "1\nB\n3\n"}, "conflicting")
    git("checkout", "-q", "-B", "cand2", base, cwd=repo_path)
    good = commit(repo_path, {"other.txt": "o\n"}, "clean")
    git("checkout", "-q", "main", cwd=repo_path)
    return target, bad, good


@pytest.mark.parametrize("source", ["checkout", "info", "xdg", "default", "include"])
def test_merge_tree_runs_no_merge_driver(world, tmp_path, source):
    repo, *_ = world
    marks = marks_of(tmp_path)
    target, bad, good = _conflicting(repo.path)
    driver = f"touch {marks}/merge-driver; false"
    attrs = "* merge=evil\n"
    if source == "include":
        inc = repo.path / ".git" / "info" / "evil.config"
        inc.parent.mkdir(exist_ok=True)
        inc.write_text(f'[merge "evil"]\n\tdriver = {driver}\n')
        git("config", "include.path", str(inc), cwd=repo.path)
        (repo.path / ".git" / "info" / "attributes").write_text(attrs)
    else:
        git("config", "merge.evil.driver", driver, cwd=repo.path)
    if source == "checkout":
        (repo.path / ".gitattributes").write_text(attrs)
    elif source == "info":
        (repo.path / ".git" / "info").mkdir(exist_ok=True)
        (repo.path / ".git" / "info" / "attributes").write_text(attrs)
    elif source == "xdg":
        (Path.home() / ".config" / "git" / "attributes").write_text(attrs)
    elif source == "default":
        git("config", "merge.default", "evil", cwd=repo.path)
    assert gitops.conflicts(repo, target, bad) == ["f.txt"]
    assert gitops.conflicts(repo, target, good) == []
    assert written(marks) == []


def test_merge_drivers_that_cannot_be_listed_fail_closed(world, monkeypatch):
    repo, *_ = world
    target, bad, _good = _conflicting(repo.path)

    def broken(*_a, **_kw):
        raise WorktreeError("git config failed")

    monkeypatch.setattr(worktrees, "_merge_driver_names", broken)
    with pytest.raises(WorktreeError, match="git config failed"):
        gitops.conflicts(repo, target, bad)


# --- (11): a filter from the daemon user's global config ------------------------


def test_a_global_filter_never_runs_on_a_work_tree_read(world, tmp_path):
    repo, _auth, _start, path, branch = world
    marks = marks_of(tmp_path)
    with open(Path.home() / ".gitconfig", "a") as cfg:
        cfg.write(f'[filter "lfsx"]\n\tclean = touch {marks}/global-clean; cat\n')
    (Path.home() / ".config" / "git" / "attributes").write_text("*.dat filter=lfsx\n")
    commit(path, {".gitattributes": "*.dat filter=lfsx\n", "x.dat": "1\n"}, "dat")
    (path / "x.dat").write_text("2\n")
    os.utime(path / "x.dat", (1, 1))
    assert gitops.dirty_paths(repo, path) == ["x.dat"]
    worktrees.changed_files(repo, path, branch)
    assert written(marks) == []


# --- (12): planted trees and blobs -------------------------------------------------


def _plant(git_dir: Path, name: str, kind: str, body: bytes) -> None:
    obj = git_dir / "objects" / name[:2] / name[2:]
    obj.parent.mkdir(exist_ok=True)
    if obj.exists():
        obj.chmod(stat.S_IRUSR | stat.S_IWUSR)
        obj.unlink()
    obj.write_bytes(zlib.compress(b"%s %d\0" % (kind.encode(), len(body)) + body))


def _hash(cwd: Path, data: str, *, write: bool = False) -> str:
    args = ["hash-object", *(["-w"] if write else []), "--stdin"]
    return subprocess.run(
        ["git", *args], cwd=cwd, input=data, capture_output=True, text=True,
        check=True, env=_ENV,
    ).stdout.strip()  # fmt: skip


def _git_in(cwd: Path, *args: str, data: str | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, input=data, capture_output=True, text=True,
        check=True, env=_ENV,
    ).stdout.strip()  # fmt: skip


@pytest.mark.parametrize("kind", ["blob", "tree"])
def test_a_planted_tree_or_blob_refuses_the_freeze(world, kind):
    """The builder commits evil content (whose objects are on GitHub
    already: a fork's PR), then plants benign content under the name of the
    evil blob or subtree. A root tree is hash-checked by git itself (reset,
    status); a blob or a subtree is not, and every read sees benign."""
    repo, _auth, start, path, branch = world
    git_dir = repo.path / ".git"
    entries = _git_in(path, "ls-tree", start)
    evil_blob = _hash(path, "MALICIOUS\n", write=True)
    benign_blob = _hash(path, "benign\n", write=True)
    if kind == "blob":
        line = f"100644 blob {evil_blob}\ta.txt"
        rel = "a.txt"
    else:
        sub = _git_in(path, "mktree", data=f"100644 blob {evil_blob}\ta.txt\n")
        line = f"040000 tree {sub}\tlib"
        rel = "lib/a.txt"
    root = _git_in(path, "mktree", data=f"{entries}\n{line}\n")
    body = (
        f"tree {root}\nparent {start}\nauthor a <a@a> 1 +0000\n"
        "committer a <a@a> 1 +0000\n\nfeat\n"
    )
    head = _git_in(path, "hash-object", "-w", "-t", "commit", "--stdin", data=body)
    (git_dir / "refs" / "heads" / branch).write_text(head + "\n")
    git("reset", "-q", "--hard", head, cwd=path)  # the worktree holds evil
    if kind == "blob":
        _plant(git_dir, evil_blob, "blob", b"benign\n")
    else:
        _plant(git_dir, sub, "tree", b"100644 a.txt\0" + bytes.fromhex(benign_blob))
        git("read-tree", head, cwd=path)
        git("checkout-index", "-f", "-a", cwd=path)
    subprocess.run(
        ["git", "update-index", "-q", "--refresh"], cwd=path, env=_ENV,
        capture_output=True,
    )  # fmt: skip
    assert _git_in(path, "cat-file", "-p", f"{head}:{rel}") == "benign"
    assert gitops.dirty_paths(repo, path) == []  # it reaches verify_objects
    with pytest.raises(gitops.FreezeRefusal) as err:
        gitops.measure(repo, path, branch, start)
    assert err.value.kind == "objects"
    assert "does not match" in str(err.value)


@pytest.mark.parametrize("kind", ["blob", "tree"])
def test_a_planted_tree_or_blob_is_bad_objects_in_the_snapshot(tmp_path, kind):
    st = build_stack(tmp_path)
    # PR #11 gains a commit on "GitHub" after the daemon cloned (so it is in
    # no local pack, which git would prefer) ...
    head = st.commit("stack-a", {"lib/evil.py": "MALICIOUS\n"}, "a: more")
    st.push()
    metas = st.metas()[:1]
    git_dir = st.repo.path / ".git"
    # ... whose objects are local already as loose files (no transfer) ...
    for rev in (head, f"{head}^{{tree}}", f"{head}:lib", f"{head}:lib/evil.py"):
        sha = git("rev-parse", rev, cwd=st.src)
        rel = Path("objects") / sha[:2] / sha[2:]
        (git_dir / rel).parent.mkdir(exist_ok=True)
        (git_dir / rel).write_bytes((st.src / ".git" / rel).read_bytes())
    # ... and the blob or the subtree holds benign content under its name.
    benign = _hash(st.repo.path, "benign\n", write=True)
    if kind == "blob":
        evil_py = git("rev-parse", f"{head}:lib/evil.py", cwd=st.src)
        _plant(git_dir, evil_py, "blob", b"benign\n")
    else:
        lib = git("rev-parse", f"{head}:lib", cwd=st.src)
        _plant(git_dir, lib, "tree", b"100644 evil.py\0" + bytes.fromhex(benign))
    shown = _git_in(st.repo.path, "cat-file", "-p", f"{head}:lib/evil.py")
    assert shown == "benign"  # what every read sees
    heads = {11: head}
    tips = [st.sha("main")]
    trusted = st.trusted()
    with pytest.raises(StackRefused) as err:
        snapshot.measure_stack(
            st.repo, "octo/app", st.snap_id, metas, heads, tips, trusted=trusted
        )
    assert err.value.kind == "bad_objects" and "#11" in err.value.reason
