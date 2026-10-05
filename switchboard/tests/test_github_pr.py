"""gh PR wrappers against the fake gh executable (M4 Task 6).

Failure modes pinned here:
1. `gh pr create` that times out after creating is reported as anything but
   uncertain (the caller would re-create: a second PR);
2. `gh pr create` printing anything but this repo's PR URL is trusted;
3. `gh pr list` / `pr view` output missing `headRefOid` or `author.login`, or
   not JSON, is accepted with guessed values;
4. stderr (which may hold token fragments) reaches an exception message;
5. a `gh api user` login that is not a GitHub login shape is accepted;
6. the fake drifts from the state-file contract later tasks rely on (calls
   journal, open-PR refusal, head/base filtering, newest first).
"""

import json
import shutil
from pathlib import Path

import pytest

from switchboard.core.github import CmdResult, GitHubAuth
from switchboard.workflow import github_pr as g

FAKE = Path(__file__).parent / "fakes" / "fake_gh.py"


@pytest.fixture
def gh(tmp_path):
    gh_dir = tmp_path / "ghdir"
    gh_dir.mkdir()
    exe = tmp_path / "gh"
    shutil.copy(FAKE, exe)
    exe.chmod(0o755)
    state = {"login": "sb-bot", "prs": [], "next": 1, "fail": {}, "calls": []}
    (gh_dir / "fake_state.json").write_text(json.dumps(state))
    return GitHubAuth(str(exe), gh_dir), gh_dir


def state(gh_dir: Path) -> dict:
    return json.loads((gh_dir / "fake_state.json").read_text())


def set_state(gh_dir: Path, **over) -> None:
    s = state(gh_dir)
    s.update(over)
    (gh_dir / "fake_state.json").write_text(json.dumps(s))


def body_file(tmp_path: Path, text: str = "x") -> Path:
    p = tmp_path / "body.md"
    p.write_text(text)
    return p


async def test_create_list_view(gh, tmp_path):
    auth, gh_dir = gh
    url = await g.create_pr(
        auth,
        slug="octo/app",
        base="main",
        head="sb/t_1",
        title="T",
        body_file=body_file(tmp_path, "hello"),
        draft=False,
    )
    assert url == "https://github.com/octo/app/pull/1"
    [pr] = await g.list_prs(auth, slug="octo/app", head="sb/t_1", base="main")
    assert (pr.number, pr.author, pr.is_draft, pr.state) == (1, "sb-bot", False, "OPEN")
    assert pr.url == url
    assert (await g.view_pr(auth, url=url, slug="octo/app")).number == 1
    assert await g.gh_login(auth) == "sb-bot"
    s = state(gh_dir)
    assert s["prs"][0]["body"] == "hello" and s["prs"][0]["title"] == "T"
    assert s["calls"][0][:2] == ["pr", "create"]
    assert await g.list_prs(auth, slug="octo/app", head="sb/other", base="main") == []


async def test_draft_flag_and_newest_first(gh, tmp_path):
    auth, gh_dir = gh
    s = state(gh_dir)
    s["prs"].append(
        {
            "number": 7,
            "url": "https://github.com/octo/app/pull/7",
            "repo": "octo/app",
            "state": "CLOSED",
            "isDraft": False,
            "headRefOid": "c" * 40,
            "author": {"login": "someone"},
            "head": "sb/t_1",
            "base": "main",
            "title": "old",
            "body": "",
        }
    )
    s["next"] = 8
    (gh_dir / "fake_state.json").write_text(json.dumps(s))
    await g.create_pr(
        auth,
        slug="octo/app",
        base="main",
        head="sb/t_1",
        title="T",
        body_file=body_file(tmp_path),
        draft=True,
    )
    prs = await g.list_prs(auth, slug="octo/app", head="sb/t_1", base="main")
    assert [(p.number, p.is_draft, p.author) for p in prs] == [
        (8, True, "sb-bot"),
        (7, False, "someone"),
    ]


async def test_create_refused_while_an_open_pr_exists(gh, tmp_path):
    auth, _ = gh
    kw = dict(slug="octo/app", base="main", head="sb/t_1", title="T", draft=False)
    await g.create_pr(auth, body_file=body_file(tmp_path), **kw)
    with pytest.raises(g.GhFailed):
        await g.create_pr(auth, body_file=body_file(tmp_path), **kw)


async def test_timeout_after_create_is_uncertain(gh, tmp_path):
    auth, gh_dir = gh
    set_state(gh_dir, fail={"create": "timeout_after_create"})
    with pytest.raises(g.GhUncertain):
        await g.create_pr(
            auth,
            slug="octo/app",
            base="main",
            head="sb/t_1",
            title="T",
            body_file=body_file(tmp_path),
            draft=True,
            timeout=1.0,
        )
    assert len(state(gh_dir)["prs"]) == 1  # it was created: the caller must reconcile


async def test_timeout_before_create_is_uncertain_too(gh, tmp_path):
    auth, gh_dir = gh
    set_state(gh_dir, fail={"create": "timeout_before_create"})
    with pytest.raises(g.GhUncertain):
        await g.create_pr(
            auth,
            slug="octo/app",
            base="main",
            head="sb/t_1",
            title="T",
            body_file=body_file(tmp_path),
            draft=True,
            timeout=1.0,
        )
    assert state(gh_dir)["prs"] == []


async def test_errors_never_echo_stderr(gh, tmp_path):
    auth, gh_dir = gh
    # the fake prints a token-looking line on stderr for every "error"
    set_state(
        gh_dir,
        fail={"list": "error", "create": "error", "view": "error", "user": "error"},
    )
    with pytest.raises(g.GhFailed) as err:
        await g.list_prs(auth, slug="octo/app", head="sb/t_1", base="main")
    assert "ghp_" not in str(err.value)
    with pytest.raises(g.GhFailed) as err:
        await g.create_pr(
            auth,
            slug="octo/app",
            base="main",
            head="sb/t_1",
            title="T",
            body_file=body_file(tmp_path),
            draft=False,
        )
    assert "ghp_" not in str(err.value)
    with pytest.raises(g.GhFailed) as err:
        await g.view_pr(auth, url="https://github.com/octo/app/pull/1", slug="octo/app")
    assert "ghp_" not in str(err.value)
    with pytest.raises(g.GhFailed) as err:
        await g.gh_login(auth)
    assert "ghp_" not in str(err.value)
    assert state(gh_dir)["prs"] == []


async def test_foreign_url_from_create_is_uncertain(gh, tmp_path):
    auth, gh_dir = gh
    set_state(gh_dir, fail={"create": "foreign_url"})
    with pytest.raises(g.GhUncertain):
        await g.create_pr(
            auth,
            slug="octo/app",
            base="main",
            head="sb/t_1",
            title="T",
            body_file=body_file(tmp_path),
            draft=False,
        )


async def test_create_url_slug_is_case_insensitive(gh, tmp_path):
    auth, _ = gh
    url = await g.create_pr(
        auth,
        slug="Octo/App",
        base="main",
        head="sb/t_1",
        title="T",
        body_file=body_file(tmp_path),
        draft=False,
    )
    assert url.endswith("/pull/1")


def _canned(out: str, code: int = 0):
    async def runner(argv, env, timeout):
        return CmdResult(code, out, "ghp_secret_in_stderr")

    return runner


async def test_strict_parsing_of_pr_lists(tmp_path):
    auth = GitHubAuth("gh", tmp_path)
    good = {
        "number": 1,
        "url": "https://github.com/o/r/pull/1",
        "state": "OPEN",
        "isDraft": False,
        "headRefOid": "a" * 40,
        "author": {"login": "sb-bot"},
    }
    for bad in (
        {k: v for k, v in good.items() if k != "headRefOid"},
        {**good, "author": {}},
        {**good, "author": None},
        {**good, "number": "1"},
        {**good, "isDraft": "false"},
        {**good, "headRefOid": None},
    ):
        with pytest.raises(g.GhUncertain):
            await g.list_prs(
                auth,
                slug="o/r",
                head="h",
                base="main",
                runner=_canned(json.dumps([bad])),
            )
    for out in ("not json", json.dumps({"a": 1})):
        with pytest.raises(g.GhUncertain):
            await g.list_prs(
                auth, slug="o/r", head="h", base="main", runner=_canned(out)
            )
    [pr] = await g.list_prs(
        auth, slug="o/r", head="h", base="main", runner=_canned(json.dumps([good]))
    )
    assert pr.head_sha == "a" * 40
    with pytest.raises(g.GhUncertain):
        await g.view_pr(auth, url=good["url"], slug="o/r", runner=_canned("[]"))


async def test_login_shape_is_checked(tmp_path):
    auth = GitHubAuth("gh", tmp_path)
    assert await g.gh_login(auth, runner=_canned('{"login": "app[bot]"}')) == "app[bot]"
    for out in (
        '{"login": "a b"}',
        '{"login": ""}',
        "{}",
        "x",
        json.dumps({"login": "x" * 40}),
    ):
        with pytest.raises(g.GhUncertain):
            await g.gh_login(auth, runner=_canned(out))


async def test_gh_text_and_json_strict(tmp_path):
    auth = GitHubAuth("gh", tmp_path)
    assert await g.gh_text(auth, ["api", "x"], runner=_canned("hi\n")) == "hi\n"
    assert await g.gh_json_strict(auth, ["api", "x"], runner=_canned("[1]")) == [1]
    with pytest.raises(g.GhFailed) as err:
        await g.gh_text(auth, ["api", "x"], runner=_canned("", code=1))
    assert "ghp_" not in str(err.value)

    async def timed_out(argv, env, timeout):
        return CmdResult(124, "", "ghp_x", timed_out=True)

    with pytest.raises(g.GhUncertain):
        await g.gh_json_strict(auth, ["api", "x"], runner=timed_out)
    assert issubclass(g.GhUncertain, g.GitHubError)
    assert issubclass(g.GhFailed, g.GitHubError)


async def test_head_sha_from_bare_remote(gh, tmp_path):
    import subprocess

    auth, gh_dir = gh
    remotes = tmp_path / "remotes"
    bare = remotes / "octo" / "app.git"
    bare.parent.mkdir(parents=True)
    src = tmp_path / "src"
    env = {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, env=env)
    subprocess.run(["git", "init", "-q", str(src)], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(src), "commit", "-q", "--allow-empty", "-m", "x"],
        check=True,
        env=env,
    )
    subprocess.run(
        ["git", "-C", str(src), "push", "-q", str(bare), "HEAD:refs/heads/sb/t_1"],
        check=True,
        env=env,
    )
    sha = subprocess.run(
        ["git", "-C", str(src), "rev-parse", "HEAD"],
        check=True,
        env=env,
        capture_output=True,
        text=True,
    ).stdout.strip()
    set_state(gh_dir, FAKE_GH_REMOTES=str(remotes))
    await g.create_pr(
        auth,
        slug="octo/app",
        base="main",
        head="sb/t_1",
        title="T",
        body_file=body_file(tmp_path),
        draft=False,
    )
    [pr] = await g.list_prs(auth, slug="octo/app", head="sb/t_1", base="main")
    assert pr.head_sha == sha
