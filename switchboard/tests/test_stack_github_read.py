"""M4b Task 4: the only GitHub access stack reviews have (read-only).

Failure modes, written before the code (plan Task 4 plus drift ruling S1):

1. A gh argv other than `pr view <n> --repo=<slug> --json=<fields>` or
   `api user` reaches a process: `pr create`, `pr edit`, `pr comment`,
   `pr merge`, `pr review --approve`, `pr close`, `pr ready`, `pr view --web`,
   `pr view 1 --comment`, `api -X POST`, `api repos/...`, `api user -f x=y`,
   `repo edit`, an extra positional, an unknown flag, a split `--repo slug`
   (M4 rule: `--flag=value`), a PR number of 0, -1 or "1;x", a bad slug.
   The runner must never be called.
2. `parse_meta` accepts a reply for another PR or repo, a missing, short,
   uppercase or 64-hex `headRefOid` (fail closed on SHA-256), an unsafe
   branch name (`../x`, `-x`, `a..b`, `refs@{1}`, `x.lock`, `a/.b`,
   `a.lock/b`), an unknown state, `isDraft: "false"`, `author: null`, a
   bool or string number. A null body must read as "", a 1 MB body is kept
   whole (capped later), the title is capped at 500 characters.
3. `pr_views` loses the input order, runs more than 4 at once, swallows one
   failure, or leaves the other calls running after one failed.
4. `refspecs` / `check_refspecs`: a destination outside
   `refs/switchboard/stack/<ss>/` (refs/heads/main, refs/remotes/origin/x),
   a source outside refs/pull/<n>/head and refs/heads/<safe branch>, a
   missing `:`, a snapshot id `ss_../`.
5. `fetch_stack` (ruling S1): accepts a plain GitHubAuth (would lose
   `<state>/git/remote.gitconfig`); reads the daemon's ~/.gitconfig (a decoy
   insteadOf in HOME must not apply); ignores a steering key (`url.*`,
   `http.*`, `credential.*`, `include*`) in the repo's .git/config; writes
   anything outside the snapshot's refs (refs/heads, refs/remotes, tags,
   FETCH_HEAD, .git/config bytes); follows a symbolic ref planted at a
   destination; returns a wrong SHA; treats a missing refs/pull/<n>/head as
   anything but a WorktreeError.
6. The fake gh: in `read_only` worlds a mutating command (pr create, comment,
   review, merge, edit, close, reopen, ready, api -X POST, repo edit) runs
   instead of being refused and recorded in `state["forbidden"]`; outside
   read_only, M4's `pr create` stops working; `pr view` ignores `--repo`,
   lacks headRefName/baseRefName/isCrossRepository, or reads headRefOid from
   the branch when GitHub's refs/pull/<n>/head exists; `fail.view`
   "garbage" / "timeout" are not honoured.
7. A module under workflow/stack/ reaches publication, pushes, or calls
   `run_git_authed` / `worktrees._git` directly (AST guard).
"""

import ast
import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import switchboard.workflow.stack as stack_pkg
from switchboard.config import RepoConfig
from switchboard.core.github import CmdResult, GitHubAuth
from switchboard.core.worktrees import WorktreeError
from switchboard.workflow import gitops
from switchboard.workflow.github_pr import GhFailed, GhUncertain
from switchboard.workflow.stack import github_read as gr
from switchboard.workflow.stack.types import PrMeta
from tests.test_worktrees import git, make_repo

FAKE = Path(__file__).parent / "fakes" / "fake_gh.py"
SLUG = "octo/app"
SS = "ss_0123456789ab"
ID = ["-c", "user.email=t@t", "-c", "user.name=t"]


# --- helpers -----------------------------------------------------------------


class Recorder:
    """A Runner stub: records argv, answers with `reply(argv)`."""

    def __init__(self, reply=None, delay: float = 0.0) -> None:
        self.calls: list[list[str]] = []
        self.reply = reply or (lambda argv: CmdResult(0, "{}", ""))
        self.delay = delay
        self.running = 0
        self.peak = 0

    async def __call__(self, argv, env, timeout):
        self.calls.append(list(argv))
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            if self.delay:
                await asyncio.sleep(
                    self.delay(argv) if callable(self.delay) else self.delay
                )
            return self.reply(list(argv))
        finally:
            self.running -= 1


AUTH = GitHubAuth("gh", Path("/nonexistent/ghdir"))


def reply_for(number: int, **over) -> dict:
    data = {
        "number": number,
        "url": f"https://github.com/{SLUG}/pull/{number}",
        "title": f"PR {number}",
        "author": {"login": "alice"},
        "state": "OPEN",
        "isDraft": False,
        "isCrossRepository": False,
        "baseRefName": "main",
        "headRefName": f"stack-{number}",
        "headRefOid": f"{number:040x}",
        "body": "hello",
    }
    data.update(over)
    return data


def meta(number: int, base: str, head: str) -> PrMeta:
    return gr.parse_meta(
        reply_for(number, baseRefName=base, headRefName=head), number=number, slug=SLUG
    )


# --- (1) the gh allowlist ----------------------------------------------------

FORBIDDEN_ARGVS = [
    ["pr", "create", "--repo=octo/app", "--title=x"],
    ["pr", "edit", "11", "--add-label=x"],
    ["pr", "comment", "11", "--body=x"],
    ["pr", "merge", "11"],
    ["pr", "review", "11", "--approve"],
    ["pr", "close", "11"],
    ["pr", "reopen", "11"],
    ["pr", "ready", "11"],
    ["pr", "list", "--repo=octo/app"],
    ["pr", "view", "11", "--web"],
    ["pr", "view", "1", "--comment"],
    ["pr", "view", "11", "--repo=octo/app", "--json=number", "12"],
    ["pr", "view", "11", "--repo", "octo/app", "--json=number"],
    ["pr", "view", "0", "--repo=octo/app", "--json=number"],
    ["pr", "view", "-1", "--repo=octo/app", "--json=number"],
    ["pr", "view", "1;x", "--repo=octo/app", "--json=number"],
    ["pr", "view", "11", "--repo=octo/app;rm", "--json=number"],
    ["pr", "view", "11", "--repo=octo/app", "--json=number,body;x"],
    ["pr", "view", "11", "--repo=octo/app", "--json=number", "--jq=.x"],
    ["pr", "view", "11", "--repo=octo/app", "--repo=x/y", "--json=number"],
    ["api", "-X", "POST", "repos/octo/app/issues/11/comments"],
    ["api", "repos/octo/app/pulls/11"],
    ["api", "user", "-f", "name=x"],
    ["api", "user", "--method=PATCH"],
    ["repo", "edit", "octo/app"],
    ["auth", "logout"],
    [],
]


@pytest.mark.parametrize("argv", FORBIDDEN_ARGVS, ids=lambda a: " ".join(a) or "empty")
async def test_gh_wrapper_refuses_everything_but_pr_view_and_api_user(argv):
    runner = Recorder()
    with pytest.raises(gr.ReadOnlyViolation):
        gr.check_gh_args(argv)
    with pytest.raises(gr.ReadOnlyViolation):
        await gr.gh_read(AUTH, argv, runner=runner)
    assert runner.calls == []


async def test_gh_wrapper_allows_the_two_read_shapes():
    gr.check_gh_args(["api", "user"])
    gr.check_gh_args(gr.pr_view_args(SLUG, 11))
    assert gr.pr_view_args(SLUG, 11) == [
        "pr", "view", "11", "--repo=octo/app", f"--json={gr.PR_FIELDS}",
    ]  # fmt: skip
    runner = Recorder(lambda argv: CmdResult(0, json.dumps({"login": "sb-bot"}), ""))
    assert await gr.gh_login(AUTH, runner=runner) == "sb-bot"
    assert runner.calls == [["gh", "api", "user"]]


@pytest.mark.parametrize("slug", ["octo", "octo/app/x", "-o/app", "octo/..", "o o/a"])
async def test_pr_view_refuses_a_bad_slug_or_number(slug):
    runner = Recorder()
    with pytest.raises((gr.ReadOnlyViolation, ValueError)):
        await gr.pr_view(AUTH, slug, 11, runner=runner)
    for number in (0, -3, True, "11"):
        with pytest.raises((gr.ReadOnlyViolation, ValueError)):
            await gr.pr_view(AUTH, SLUG, number, runner=runner)  # type: ignore[arg-type]
    assert runner.calls == []


async def test_pr_view_parses_and_maps_gh_failures():
    ok = Recorder(lambda argv: CmdResult(0, json.dumps(reply_for(11)), ""))
    m = await gr.pr_view(AUTH, SLUG, 11, runner=ok)
    assert (m.number, m.base_ref, m.head_ref, m.head_sha) == (
        11, "main", "stack-11", f"{11:040x}",
    )  # fmt: skip
    assert ok.calls == [["gh", *gr.pr_view_args(SLUG, 11)]]
    bad = Recorder(lambda argv: CmdResult(1, "", "token ghp_SECRET"))
    with pytest.raises(GhFailed) as err:
        await gr.pr_view(AUTH, SLUG, 11, runner=bad)
    assert "ghp_SECRET" not in str(err.value)
    late = Recorder(lambda argv: CmdResult(124, "", "", timed_out=True))
    with pytest.raises(GhUncertain):
        await gr.pr_view(AUTH, SLUG, 11, runner=late)
    junk = Recorder(lambda argv: CmdResult(0, "not json", ""))
    with pytest.raises(GhUncertain):
        await gr.pr_view(AUTH, SLUG, 11, runner=junk)


# --- (2) parse_meta ----------------------------------------------------------


@pytest.mark.parametrize(
    "over",
    [
        {"number": 12},
        {"number": True},
        {"number": "11"},
        {"url": "https://github.com/evil/app/pull/11"},
        {"url": "https://github.com/octo/app/pull/12"},
        {"url": None},
        {"headRefOid": None},
        {"headRefOid": "a" * 39},
        {"headRefOid": "A" * 40},
        {"headRefOid": "a" * 64},
        {"baseRefName": "../x"},
        {"baseRefName": "-x"},
        {"baseRefName": "a..b"},
        {"baseRefName": "refs@{1}"},
        {"baseRefName": "x.lock"},
        {"baseRefName": "a/.b"},
        {"headRefName": "a.lock/b"},
        {"headRefName": "a//b"},
        {"headRefName": ""},
        {"state": "DRAFT"},
        {"isDraft": "false"},
        {"isCrossRepository": None},
        {"author": None},
        {"author": {"login": 5}},
        {"title": None},
        {"body": 5},
    ],
    ids=lambda o: json.dumps(o),
)
def test_parse_meta_refuses(over):
    with pytest.raises(GhUncertain):
        gr.parse_meta({**reply_for(11), **over}, number=11, slug=SLUG)


def test_parse_meta_refuses_a_non_object():
    for data in ([], None, "x", 11):
        with pytest.raises(GhUncertain):
            gr.parse_meta(data, number=11, slug=SLUG)


def test_parse_meta_body_and_caps():
    assert gr.parse_meta(reply_for(11, body=None), number=11, slug=SLUG).body == ""
    big = "x" * 1_000_000
    m = gr.parse_meta(
        reply_for(
            11, body=big, title="t" * 900, url="https://GitHub.com/Octo/App/pull/11"
        ),
        number=11,
        slug=SLUG,
    )
    assert m.body == big and len(m.title) == 500
    assert m.url == "https://github.com/octo/app/pull/11"  # canonical
    assert (m.state, m.is_draft, m.is_cross_repo, m.author) == (
        "OPEN", False, False, "alice",
    )  # fmt: skip


# --- (3) pr_views ------------------------------------------------------------


async def test_pr_views_keeps_order_bounds_concurrency_and_fails_whole():
    def reply(argv):
        return CmdResult(0, json.dumps(reply_for(int(argv[3]))), "")

    # Later numbers answer first.
    runner = Recorder(reply, delay=lambda argv: 0.05 / int(argv[3]))
    numbers = [1, 2, 3, 4, 5, 6, 7, 8]
    metas = await gr.pr_views(AUTH, SLUG, numbers, runner=runner)
    assert [m.number for m in metas] == numbers
    assert runner.peak <= 4 and len(runner.calls) == 8

    finished: list[int] = []

    async def mixed(argv, env, timeout):
        n = int(argv[3])
        if n == 2:
            return CmdResult(1, "", "")
        await asyncio.sleep(0.3)
        finished.append(n)
        return CmdResult(0, json.dumps(reply_for(n)), "")

    with pytest.raises(GhFailed):
        await gr.pr_views(AUTH, SLUG, [1, 2, 3], runner=mixed)
    await asyncio.sleep(0.4)
    assert finished == []  # the others were cancelled, not left running


# --- (4) refspecs ------------------------------------------------------------


def test_refspecs_stay_under_the_snapshot():
    metas = [meta(11, "main", "stack-a"), meta(12, "stack-a", "stack-b")]
    specs = gr.refspecs(SS, metas)
    assert specs == [
        f"+refs/pull/11/head:refs/switchboard/stack/{SS}/pull/11",
        f"+refs/heads/main:refs/switchboard/stack/{SS}/base/1",
        f"+refs/pull/12/head:refs/switchboard/stack/{SS}/pull/12",
        f"+refs/heads/stack-a:refs/switchboard/stack/{SS}/base/2",
    ]
    gr.check_refspecs(SS, specs)
    assert gr.pull_ref(SS, 11) == f"refs/switchboard/stack/{SS}/pull/11"
    assert gr.base_ref_name(SS, 2) == f"refs/switchboard/stack/{SS}/base/2"


@pytest.mark.parametrize(
    ("snap", "spec"),
    [
        (SS, "+refs/pull/11/head:refs/heads/main"),
        (SS, "+refs/heads/main:refs/remotes/origin/x"),
        (SS, f"+refs/heads/main:refs/switchboard/stack/{SS}"),
        (SS, f"+refs/heads/main:refs/switchboard/stack/{SS}/../../heads/x"),
        (SS, f"+refs/heads/../x:refs/switchboard/stack/{SS}/base/1"),
        (SS, f"+refs/tags/v1:refs/switchboard/stack/{SS}/base/1"),
        (SS, f"+refs/pull/0/head:refs/switchboard/stack/{SS}/pull/0"),
        (SS, f"+refs/pull/11/merge:refs/switchboard/stack/{SS}/pull/11"),
        (SS, f"+abc123:refs/switchboard/stack/{SS}/pull/11"),
        (SS, f"refs/pull/11/head refs/switchboard/stack/{SS}/pull/11"),
        (SS, "refs/pull/11/head"),
        (SS, f":refs/switchboard/stack/{SS}/pull/11"),
        ("ss_../", "+refs/pull/11/head:refs/switchboard/stack/ss_../pull/11"),
        ("ss_0123", "+refs/pull/11/head:refs/switchboard/stack/ss_0123/pull/11"),
    ],
)
def test_check_refspecs_refuses(snap, spec):
    with pytest.raises(gr.ReadOnlyViolation):
        gr.check_refspecs(snap, [spec])


def test_refspecs_refuse_a_bad_snapshot_id():
    with pytest.raises(gr.ReadOnlyViolation):
        gr.refspecs("ss_../x", [meta(11, "main", "stack-a")])


# --- (5) fetch_stack against a bare "GitHub" ----------------------------------


def _commit(cwd: Path, name: str, text: str, msg: str) -> str:
    (cwd / name).write_text(text)
    git("add", "-A", cwd=cwd)
    git(*ID, "commit", "-q", "-m", msg, cwd=cwd)
    return git("rev-parse", "HEAD", cwd=cwd)


def _bare(bare: Path, *args: str) -> str:
    return git("--git-dir", str(bare), *args, cwd=bare)


@pytest.fixture
def stack_remote(tmp_path, monkeypatch):
    """A bare 'GitHub' with main <- stack-a (#11) <- stack-b (#12) and their
    refs/pull/<n>/head, the daemon's clone, Switchboard's remote.gitconfig
    with the insteadOf, and a decoy insteadOf in the daemon's HOME."""
    src = tmp_path / "src"
    make_repo(src)
    bare = tmp_path / "remotes" / "octo" / "app.git"
    bare.parent.mkdir(parents=True)
    git("clone", "-q", "--bare", str(src), str(bare), cwd=tmp_path)
    git("checkout", "-q", "-b", "stack-a", cwd=src)
    a = _commit(src, "a.txt", "a\n", "a")
    git("checkout", "-q", "-b", "stack-b", cwd=src)
    b = _commit(src, "b.txt", "b\n", "b")
    git("push", "-q", str(bare), "stack-a", "stack-b", cwd=src)
    _bare(bare, "update-ref", "refs/pull/11/head", a)
    _bare(bare, "update-ref", "refs/pull/12/head", b)
    clone = tmp_path / "repo"
    git("clone", "-q", str(bare), str(clone), cwd=tmp_path)
    # Decoy: a longer (so winning) insteadOf in the daemon's HOME config. If
    # it applied, github.com/octo/ would go to <tmp>/decoy/ (absent here).
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        f'[url "file://{tmp_path}/decoy/"]\n\tinsteadOf = https://github.com/octo/\n'
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\nexit 1\n")
    gh.chmod(0o755)
    plain = GitHubAuth(str(gh), tmp_path / "ghdir")
    auth = gitops.remote_auth(plain, tmp_path / "state")
    with open(auth.remote_config, "a") as cfg:
        cfg.write(
            f'[url "file://{tmp_path}/remotes/"]\n\tinsteadOf = https://github.com/\n'
        )
    repo = RepoConfig(alias="app", path=clone, github=SLUG)
    return {"repo": repo, "auth": auth, "plain": plain, "bare": bare, "a": a, "b": b}


def _refs(path: Path) -> list[str]:
    return git(
        "for-each-ref", "--format=%(refname) %(objectname)", cwd=path
    ).splitlines()


def test_fetch_stack_writes_only_snapshot_refs(stack_remote):
    r = stack_remote
    repo: RepoConfig = r["repo"]
    metas = [meta(11, "main", "stack-a"), meta(12, "stack-a", "stack-b")]
    before = _refs(repo.path)
    config = (repo.path / ".git" / "config").read_bytes()
    main = git("rev-parse", "main", cwd=repo.path)
    remote_before = _refs(r["bare"])
    got = gr.fetch_stack(r["auth"], repo, SLUG, SS, metas)
    assert got == {
        gr.pull_ref(SS, 11): r["a"],
        gr.base_ref_name(SS, 1): main,
        gr.pull_ref(SS, 12): r["b"],
        gr.base_ref_name(SS, 2): r["a"],
        gr.trusted_ref(SS): main,  # M4b final fix C1: the default branch
    }
    after = _refs(repo.path)
    new = sorted(set(after) - set(before))
    assert new == sorted(f"{ref} {sha}" for ref, sha in got.items())
    assert set(before) <= set(after)
    assert (repo.path / ".git" / "config").read_bytes() == config
    assert not (repo.path / ".git" / "FETCH_HEAD").exists()
    assert _refs(r["bare"]) == remote_before


def test_fetch_stack_refuses_a_plain_auth(stack_remote):
    r = stack_remote
    with pytest.raises(TypeError):
        gr.fetch_stack(r["plain"], r["repo"], SLUG, SS, [meta(11, "main", "stack-a")])


async def test_fetch_stack_async_uses_the_engine_remote_auth(stack_remote):
    r = stack_remote

    class Engine:
        async def remote_auth(self):
            return r["auth"]

    got = await gr.fetch_stack_async(
        Engine(), r["repo"], SLUG, SS, [meta(11, "main", "stack-a")]
    )
    assert got[gr.pull_ref(SS, 11)] == r["a"]


@pytest.mark.parametrize(
    "key",
    ["url.file:///x/.insteadOf", "http.proxy", "credential.helper", "include.path"],
)
def test_fetch_stack_refuses_a_steering_repo_config(stack_remote, key):
    r = stack_remote
    repo: RepoConfig = r["repo"]
    git("config", "--file", ".git/config", key, "x", cwd=repo.path)
    before = _refs(repo.path)
    with pytest.raises(WorktreeError):
        gr.fetch_stack(r["auth"], repo, SLUG, SS, [meta(11, "main", "stack-a")])
    assert _refs(repo.path) == before


def test_fetch_stack_never_reads_the_daemon_global_config(stack_remote, tmp_path):
    """The HOME decoy exists and would answer with another head: the fetch
    still reads Switchboard's remote.gitconfig only."""
    r = stack_remote
    decoy = tmp_path / "decoy" / "app.git"
    decoy.parent.mkdir(parents=True)
    shutil.copytree(r["bare"], decoy)
    _bare(decoy, "update-ref", "refs/pull/11/head", r["b"])  # wrong on purpose
    got = gr.fetch_stack(r["auth"], r["repo"], SLUG, SS, [meta(11, "main", "stack-a")])
    assert got[gr.pull_ref(SS, 11)] == r["a"]


def test_fetch_stack_refuses_a_planted_symref(stack_remote):
    r = stack_remote
    repo: RepoConfig = r["repo"]
    main = git("rev-parse", "main", cwd=repo.path)
    git("symbolic-ref", gr.pull_ref(SS, 11), "refs/heads/main", cwd=repo.path)
    with pytest.raises(WorktreeError):
        gr.fetch_stack(r["auth"], repo, SLUG, SS, [meta(11, "main", "stack-a")])
    assert git("rev-parse", "main", cwd=repo.path) == main


def test_fetch_stack_missing_pull_ref_is_a_worktree_error(stack_remote):
    r = stack_remote
    with pytest.raises(WorktreeError):
        gr.fetch_stack(r["auth"], r["repo"], SLUG, SS, [meta(13, "main", "stack-a")])


def test_fetch_stack_refuses_bad_refspecs_before_git(stack_remote, monkeypatch):
    r = stack_remote
    called = []
    monkeypatch.setattr(gitops, "_remote", lambda *a, **k: called.append(a))
    with pytest.raises(gr.ReadOnlyViolation):
        gr.fetch_stack(r["auth"], r["repo"], SLUG, "ss_bad", [meta(11, "main", "a")])
    assert called == []


# --- (6) the fake gh ---------------------------------------------------------


@pytest.fixture
def fake(tmp_path, stack_remote):
    gh_dir = tmp_path / "fakeghdir"
    gh_dir.mkdir()
    exe = tmp_path / "fakegh"
    # the test's own interpreter, never `env python3` (a python3 first on PATH
    # older than 3.10 cannot run the fake), as m4_harness does
    exe.write_text(f"#!{sys.executable}\n" + FAKE.read_text().split("\n", 1)[1])
    exe.chmod(0o755)
    row = {
        "repo": SLUG, "state": "OPEN", "isDraft": False,
        "author": {"login": "alice"}, "body": "hi",
    }  # fmt: skip
    state = {
        "login": "sb-bot",
        "next": 20,
        "fail": {},
        "calls": [],
        "FAKE_GH_REMOTES": str(tmp_path / "remotes"),
        "prs": [
            {**row, "number": 11, "url": f"https://github.com/{SLUG}/pull/11",
             "head": "stack-a", "base": "main", "title": "A"},
            {**row, "number": 12, "url": f"https://github.com/{SLUG}/pull/12",
             "head": "stack-b", "base": "stack-a", "title": "B"},
            {**row, "number": 13, "url": f"https://github.com/{SLUG}/pull/13",
             "head": "gone", "base": "stack-b", "title": "C",
             "isCrossRepository": True,
             "headRepositoryOwner": {"login": "mallory"}},
        ],
    }  # fmt: skip
    (gh_dir / "fake_state.json").write_text(json.dumps(state))
    return GitHubAuth(str(exe), gh_dir), gh_dir


def _state(gh_dir: Path) -> dict:
    return json.loads((gh_dir / "fake_state.json").read_text())


def _set(gh_dir: Path, **over) -> None:
    s = _state(gh_dir)
    s.update(over)
    (gh_dir / "fake_state.json").write_text(json.dumps(s))


def _run_fake(auth: GitHubAuth, *argv: str) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ["PATH"], "GH_CONFIG_DIR": str(auth.config_dir)}
    return subprocess.run(
        [auth.gh, *argv], capture_output=True, text=True, env=env, timeout=30
    )


async def test_fake_gh_pr_view_answers_stack_fields(fake, stack_remote):
    auth, gh_dir = fake
    r = stack_remote
    metas = await gr.pr_views(auth, SLUG, [11, 12])
    assert [(m.number, m.base_ref, m.head_ref, m.head_sha) for m in metas] == [
        (11, "main", "stack-a", r["a"]),
        (12, "stack-a", "stack-b", r["b"]),
    ]
    assert (
        metas[0].title == "A" and metas[0].body == "hi" and not metas[0].is_cross_repo
    )
    # A fork's head branch is not in the repo: headRefOid comes from refs/pull.
    _bare(r["bare"], "update-ref", "refs/pull/13/head", r["b"])
    fork = await gr.pr_view(auth, SLUG, 13)
    assert fork.is_cross_repo and fork.head_sha == r["b"]
    # refs/pull/<n>/head is what GitHub serves, even when the branch moved on
    # (a lagging pull ref is Task 5's RefLag / Moved to detect).
    _bare(r["bare"], "update-ref", "refs/heads/stack-a", r["b"])
    assert (await gr.pr_view(auth, SLUG, 11)).head_sha == r["a"]
    calls = _state(gh_dir)["calls"]
    assert all(c[:2] == ["pr", "view"] and f"--repo={SLUG}" in c for c in calls)
    assert _state(gh_dir).get("forbidden", []) == []


async def test_fake_gh_pr_view_respects_repo(fake):
    auth, _ = fake
    with pytest.raises(GhFailed):
        await gr.pr_view(auth, "other/app", 11)


async def test_fake_gh_view_failures(fake):
    auth, gh_dir = fake
    _set(gh_dir, fail={"view": "garbage"})
    with pytest.raises(GhUncertain):
        await gr.pr_view(auth, SLUG, 11)
    _set(gh_dir, fail={"view": "error"})
    with pytest.raises(GhFailed):
        await gr.pr_view(auth, SLUG, 11)
    _set(gh_dir, fail={"view": "timeout"})
    with pytest.raises(GhUncertain):
        await gr.pr_view(auth, SLUG, 11, timeout=1.0)


MUTATING = [
    ["pr", "create", "--repo=octo/app", "--head=stack-b", "--base=main", "--title=x"],
    ["pr", "comment", "11", "--body=x"],
    ["pr", "review", "11", "--approve"],
    ["pr", "merge", "11"],
    ["pr", "edit", "11", "--add-label=x"],
    ["pr", "close", "11"],
    ["pr", "reopen", "11"],
    ["pr", "ready", "11"],
    ["api", "-X", "POST", "repos/octo/app/issues/11/comments"],
    ["api", "--method=DELETE", "repos/octo/app"],
    ["repo", "edit", "octo/app"],
]


def test_fake_gh_read_only_refuses_and_records(fake):
    auth, gh_dir = fake
    _set(gh_dir, read_only=True)
    for argv in MUTATING:
        assert _run_fake(auth, *argv).returncode == 1, argv
    s = _state(gh_dir)
    assert s["forbidden"] == MUTATING
    assert [p["number"] for p in s["prs"]] == [11, 12, 13]  # nothing created
    assert _run_fake(auth, "api", "user").returncode == 0
    assert _run_fake(auth, "pr", "view", "11", f"--repo={SLUG}").returncode == 0
    assert _state(gh_dir)["forbidden"] == MUTATING


def test_fake_gh_outside_read_only_keeps_m4_pr_create(fake):
    auth, gh_dir = fake
    res = _run_fake(auth, *MUTATING[0])
    assert res.returncode == 0 and res.stdout.strip().endswith("/pull/20")
    for argv in MUTATING[1:]:
        assert _run_fake(auth, *argv).returncode == 1, argv
    assert _state(gh_dir)["forbidden"] == MUTATING[1:]


# --- (7) the AST guard -------------------------------------------------------


def test_stack_package_never_reaches_publication():
    banned = {
        "push_sha", "ls_remote", "create_pr", "list_prs", "gh_text",
        "publication", "PublishStep", "body_render",
        # M4b drift ruling S1/S2: remote git only through gitops._remote with
        # the engine's RemoteAuth; local reads only through M4's pinned
        # readers (worktrees._git has no global-config pin and no timeout).
        "run_git_authed", "_git",
    }  # fmt: skip
    root = Path(stack_pkg.__file__).parent
    files = sorted(root.rglob("*.py"))
    assert root / "github_read.py" in files
    for path in files:
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or "", *(a.name for a in node.names)]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.Attribute):
                names = [node.attr]
            elif isinstance(node, ast.Name):
                names = [node.id]
            elif isinstance(node, ast.Constant) and node.value == "push":
                names = ["push"]
            hit = {n.rsplit(".", 1)[-1] for n in names} & (banned | {"push"})
            assert not hit, f"{path.name}:{getattr(node, 'lineno', '?')}: {hit}"


# --- M4b final fix C1: the trusted default branch ------------------------------
# Failure modes, written first: the default branch is not fetched with the
# stack (so agent config below the bottom PR is measured against an untrusted
# base); its destination is not exactly refs/switchboard/stack/<ss>/trusted;
# a PR head (refs/pull/<n>/head) or an unsafe branch is accepted as the
# trusted source; a second spec to `trusted` (two sources, last one wins) is
# accepted; `trusted/x` or `trusted2` slips through the destination check.


def test_refspecs_add_the_trusted_default_branch():
    metas = [meta(11, "stack-x", "stack-a")]
    specs = gr.refspecs(SS, metas, trusted="main")
    assert specs[-1] == f"+refs/heads/main:refs/switchboard/stack/{SS}/trusted"
    assert gr.trusted_ref(SS) == f"refs/switchboard/stack/{SS}/trusted"
    gr.check_refspecs(SS, specs)


@pytest.mark.parametrize(
    "spec",
    [
        f"+refs/pull/11/head:refs/switchboard/stack/{SS}/trusted",
        f"+refs/heads/../x:refs/switchboard/stack/{SS}/trusted",
        f"+refs/heads/main:refs/switchboard/stack/{SS}/trusted/x",
        f"+refs/heads/main:refs/switchboard/stack/{SS}/trusted2",
        f"+refs/heads/main:refs/switchboard/stack/{SS}/trust",
        f"refs/heads/main:refs/switchboard/stack/{SS}/trusted",
    ],
)
def test_check_refspecs_refuses_a_bad_trusted_spec(spec):
    with pytest.raises(gr.ReadOnlyViolation):
        gr.check_refspecs(SS, [spec])


def test_check_refspecs_refuses_two_trusted_specs():
    with pytest.raises(gr.ReadOnlyViolation):
        gr.check_refspecs(
            SS,
            [
                f"+refs/heads/main:refs/switchboard/stack/{SS}/trusted",
                f"+refs/heads/stack-a:refs/switchboard/stack/{SS}/trusted",
            ],
        )


def test_refspecs_refuse_an_unsafe_default_branch():
    with pytest.raises(gr.ReadOnlyViolation):
        gr.refspecs(SS, [meta(11, "main", "stack-a")], trusted="-x")


def test_fetch_stack_fetches_the_default_branch_as_trusted(stack_remote):
    r = stack_remote
    repo: RepoConfig = r["repo"]
    main = git("rev-parse", "main", cwd=repo.path)
    got = gr.fetch_stack(r["auth"], repo, SLUG, SS, [meta(12, "stack-a", "stack-b")])
    assert got[gr.trusted_ref(SS)] == main
    assert got[gr.base_ref_name(SS, 1)] == r["a"]
