"""M3c Task 9: register a GitHub repo (clone, harden, append to repos.yaml).

Ways it can fail, written down before the code (plan Review Focus 5):

1. A hostile or mistyped slug or alias (`../x`, `a/b/c`, `a/b;rm -rf`, `-x/y`,
   `o/..`, an empty owner, an alias with `/`) reaches git or the filesystem.
   Expected: refused before any process starts and before anything is created.
2. The alias or path is already registered, or the target directory exists
   (a previous clone, an operator's checkout, a symlink). Expected: refused,
   nothing overwritten, nothing created.
3. The clone fails (missing repo, bad token), times out, or is interrupted
   (cancelled, daemon killed). Expected: repos.yaml byte-identical, the
   partial clone moved aside (`<alias>.failed-<stamp>`, never deleted), never
   left at `<repos_root>/<alias>`, a `repo.add_failed` event, no token or URL
   credential in the message or the event.
4. repos.yaml with comments, `repos: []`, `repos:` alone, an empty file, both
   indent styles, no trailing newline; another key after `repos:`, a flow
   list, or invalid YAML. Expected: comments and text kept, a backup kept;
   the unsafe shapes refused with a `fix:` and the file untouched. The
   result is validated by reloading before it replaces anything.
5. Two adds at once (same process, or another process holding the lock).
   Expected: exactly one registers; the other waits, then is refused.
6. A default branch that does not exist after cloning. Expected: refused,
   repos.yaml unchanged, clone kept aside. One that exists only as
   origin/<branch> gets a local branch (worktrees branch from refs/heads).
7. The daemon misses the new repo until a restart, or a half-written or
   invalid repos.yaml empties `config.repos`. Expected: the tick re-reads the
   file (`Config.reload_repos`), in place; garbage keeps the old list.
8. Server mode: a fresh clone that `switchboard doctor` (`repo permissions`)
   rejects, or one workers cannot read. Expected: the deploy step 6 modes and
   group (`worker_group`), core.sharedRepository=group, the two `chattr +i`
   lines returned for root; doctor passes once root ran them. Refused before
   cloning: no `worker_group`, a group the daemon is not in, a group- or
   world-writable repos_root, Codex accounts with repos_root outside
   /srv/switchboard/repos (codex-worker validates the git pin there), a
   config dir the daemon cannot write.
"""

import asyncio
import fcntl
import grp
import os
import stat
import subprocess
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from switchboard import app as app_module
from switchboard import doctor
from switchboard.config import RepoConfig, load_config
from switchboard.core import repo_registry
from switchboard.core.github import CmdResult, GitHubAuth
from switchboard.core.repo_registry import (
    RepoError,
    add_repo,
    append_repo_yaml,
    harden,
    parse_slug,
)
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo

MY_GROUP = grp.getgrgid(os.getgid()).gr_name


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def fake_gh(tmp_path: Path) -> Path:
    """gh at the external boundary: logs its argv, never answers a credential."""
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir(exist_ok=True)
    gh.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/gh.log\nexit 1\n')
    gh.chmod(0o755)
    return gh


def world(tmp_path, monkeypatch, repos_text="repos: []\n", **settings):
    """'GitHub' is a local bare repo behind git's insteadOf rewrite (no network)."""
    src = tmp_path / "src"
    make_repo(src)
    git("branch", "dev", cwd=src)
    git("branch", "only-remote", cwd=src)
    remotes = tmp_path / "remotes" / "octo"
    remotes.mkdir(parents=True)
    git("clone", "--bare", str(src), str(remotes / "app.git"), cwd=tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        f'[url "file://{tmp_path}/remotes/"]\n\tinsteadOf = https://github.com/\n'
    )
    monkeypatch.setenv("HOME", str(home))
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    base = {
        "db_path": str(tmp_path / "state" / "sb.db"),
        "worktree_root": str(tmp_path / "wt"),
        "tailscale_login": "me@example.com",
        "repos_root": str(tmp_path / "repos"),
        "gh_cli": str(fake_gh(tmp_path)),
        "gh_config_dir": str(tmp_path / "gh"),
        "dashboard_dir": str(tmp_path / "no-dashboard"),
    }
    accounts = settings.pop("_accounts", None) or {"accounts": []}
    (cfg / "switchboard.yaml").write_text(yaml.safe_dump(base | settings))
    (cfg / "accounts.yaml").write_text(yaml.safe_dump(accounts))
    (cfg / "repos.yaml").write_text(repos_text)
    (tmp_path / "repos").mkdir()
    (tmp_path / "repos").chmod(0o2750)
    (tmp_path / "state").mkdir()
    return load_config(cfg), cfg


def auth_for(tmp_path: Path) -> GitHubAuth:
    return GitHubAuth(str(tmp_path / "bin" / "gh"), tmp_path / "gh")


def server(tmp_path: Path) -> dict:
    return {
        "worker_user": "sbworker-test",
        "worker_cli": "/usr/bin/true",
        "worker_group": MY_GROUP,
    }


def no_process(*_a, **_k):
    raise AssertionError("a process was started")


def events(core: Core) -> list[tuple[str, str]]:
    return [
        (r["kind"], r["data_json"])
        for r in core.conn.execute(
            "SELECT kind, data_json FROM events WHERE subject_type = 'repo' ORDER BY id"
        )
    ]


# 1. hostile input ------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "../x",
        "a/b/c",
        "a/b;rm -rf",
        "-x/y",
        "o/..",
        "o/.",
        "/name",
        "owner/",
        "o/.hidden",
        "",
        "a b/c",
        "o/n\nx",
        "o/n\x00",
        "o/-n",
        "x" * 40 + "/n",
        "https://github.com/o/n",
        "o/" + "n" * 101,
    ],
)
def test_hostile_slugs(bad):
    with pytest.raises(RepoError):
        parse_slug(bad)


def test_slug_strips_dot_git_and_keeps_case():
    assert parse_slug("octo/app.git") == ("octo", "app")
    assert parse_slug(" Octo-1/My.App_x ") == ("Octo-1", "My.App_x")


@pytest.mark.parametrize(
    "slug,alias,branch",
    [
        ("../x", None, None),
        ("octo/app", "../evil", None),
        ("octo/app", "a/b", None),
        ("octo/app", "-rf", None),
        ("octo/app", ".git", None),
        ("octo/app", None, "-x"),
        ("octo/app", None, "a..b"),
        ("octo/app", None, "a b"),
    ],
)
async def test_hostile_input_starts_no_process_and_creates_nothing(
    tmp_path, monkeypatch, slug, alias, branch
):
    config, cfg = world(tmp_path, monkeypatch)
    before = (cfg / "repos.yaml").read_bytes()
    with pytest.raises(RepoError):
        await add_repo(
            config,
            auth_for(tmp_path),
            slug,
            alias=alias,
            default_branch=branch,
            runner=no_process,
        )
    assert list((tmp_path / "repos").iterdir()) == []
    assert (cfg / "repos.yaml").read_bytes() == before


# happy path and live reload ---------------------------------------------------


async def test_add_clones_registers_and_the_daemon_config_sees_it(
    tmp_path, monkeypatch
):
    config, cfg = world(tmp_path, monkeypatch)
    held = config.repos
    core = Core(connect(tmp_path / "state" / "sb.db"))
    result = await add_repo(config, auth_for(tmp_path), "octo/app", core=core)
    assert result.repo.alias == "app" and result.repo.default_branch == "main"
    assert result.repo.path == tmp_path / "repos" / "app"
    assert (tmp_path / "repos" / "app" / ".git").is_dir()
    assert [r.alias for r in config.repos] == ["app"] and config.repos is held
    on_disk = yaml.safe_load((cfg / "repos.yaml").read_text())["repos"]
    assert on_disk == [
        {
            "alias": "app",
            "path": str(tmp_path / "repos" / "app"),
            "default_branch": "main",
            "github": "octo/app",  # M4 Task 12: the slug that was cloned
            "code_graph": True,  # 042 Task 1: graph mode, set by Core
        }
    ]
    exclude = (tmp_path / "repos" / "app" / ".git" / "info" / "exclude").read_text()
    assert "graphify-out/" in exclude.splitlines()  # 042 Task 1
    assert config.repo("app").github == "octo/app"  # M4 Task 12
    assert [k for k, _ in events(core)] == ["repo.clone_started", "repo.added"]
    # Nothing but the clone in repos_root: no staging dir left behind.
    assert sorted(p.name for p in (tmp_path / "repos").iterdir()) == ["app"]
    # Laptop mode: no hardening (same OS user), no shared-repository setting.
    shared = subprocess.run(
        ["git", "config", "core.sharedRepository"],
        cwd=result.repo.path,
        capture_output=True,
    )
    assert shared.returncode == 1
    assert not (tmp_path / "gh.log").exists()  # file:// never asks gh


async def test_explicit_branch_that_exists_only_on_origin_gets_a_local_branch(
    tmp_path, monkeypatch
):
    config, _ = world(tmp_path, monkeypatch)
    result = await add_repo(
        config,
        auth_for(tmp_path),
        "octo/app",
        alias="app2",
        default_branch="only-remote",
    )
    assert result.repo.default_branch == "only-remote"
    assert git("rev-parse", "--verify", "refs/heads/only-remote", cwd=result.repo.path)
    # --no-track: no upstream entry written into .git/config (immutable on the host).
    cfg_text = (result.repo.path / ".git" / "config").read_text()
    assert '[branch "only-remote"]' not in cfg_text


def test_the_running_daemon_sees_a_new_repo_without_a_restart(tmp_path, monkeypatch):
    config, cfg = world(
        tmp_path,
        monkeypatch,
        _accounts={
            "accounts": [
                {
                    "alias": "claude-a",
                    "provider": "claude",
                    "config_dir": str(tmp_path / "ca"),
                }
            ]
        },
    )
    monkeypatch.setattr(app_module, "TICK_SECONDS", 0.05)
    fake = FakeRuntime()
    app, manager = app_module.build(config, runtimes={"claude": fake})
    fake.callbacks = manager
    with TestClient(app, headers={"Tailscale-User-Login": "me@example.com"}) as client:
        assert client.get("/api/repos").json() == []
        # Another process (the CLI) adds the repo with its own Config.
        other = load_config(cfg)
        asyncio.run(add_repo(other, auth_for(tmp_path), "octo/app"))
        for _ in range(100):
            if client.get("/api/repos").json():
                break
            time.sleep(0.05)
        assert [r["alias"] for r in client.get("/api/repos").json()] == ["app"]
        # A half-written file never empties the daemon's list.
        (cfg / "repos.yaml").write_text("repos:\n  - alias: [unclosed\n")
        time.sleep(0.3)
        assert [r["alias"] for r in client.get("/api/repos").json()] == ["app"]


# 2. conflicts ------------------------------------------------------------------


async def test_alias_conflict_and_existing_path_create_nothing(tmp_path, monkeypatch):
    config, cfg = world(tmp_path, monkeypatch)
    auth = auth_for(tmp_path)
    await add_repo(config, auth, "octo/app")
    before = (cfg / "repos.yaml").read_bytes()
    with pytest.raises(RepoError, match="already registered"):
        await add_repo(config, auth, "octo/app", runner=no_process)
    (tmp_path / "repos" / "other").mkdir()
    with pytest.raises(RepoError, match="already exists"):
        await add_repo(config, auth, "octo/app", alias="other", runner=no_process)
    (tmp_path / "repos" / "link").symlink_to(tmp_path / "nowhere")
    with pytest.raises(RepoError, match="already exists"):
        await add_repo(config, auth, "octo/app", alias="link", runner=no_process)
    assert (cfg / "repos.yaml").read_bytes() == before
    assert sorted(p.name for p in (tmp_path / "repos").iterdir()) == [
        "app",
        "link",
        "other",
    ]


async def test_a_path_registered_under_another_alias_is_refused(tmp_path, monkeypatch):
    target = tmp_path / "repos" / "app"
    config, _ = world(
        tmp_path, monkeypatch, f"repos:\n  - alias: mine\n    path: {target}\n"
    )
    with pytest.raises(RepoError, match="already registered"):
        await add_repo(config, auth_for(tmp_path), "octo/app", runner=no_process)


async def test_an_alias_added_by_hand_since_startup_is_seen(tmp_path, monkeypatch):
    config, cfg = world(tmp_path, monkeypatch)
    (cfg / "repos.yaml").write_text("repos:\n  - alias: app\n    path: /elsewhere\n")
    with pytest.raises(RepoError, match="already registered"):
        await add_repo(config, auth_for(tmp_path), "octo/app", runner=no_process)


# 3. clone failures ---------------------------------------------------------------


async def test_clone_failure_leaves_yaml_alone(tmp_path, monkeypatch):
    config, cfg = world(tmp_path, monkeypatch)
    before = (cfg / "repos.yaml").read_bytes()
    core = Core(connect(tmp_path / "state" / "sb.db"))
    with pytest.raises(RepoError, match="clone failed"):
        await add_repo(config, auth_for(tmp_path), "octo/missing", core=core)
    assert (cfg / "repos.yaml").read_bytes() == before
    assert not (tmp_path / "repos" / "missing").exists()
    assert [k for k, _ in events(core)] == ["repo.clone_started", "repo.add_failed"]
    assert config.repos == []


async def test_clone_error_text_never_carries_a_token(tmp_path, monkeypatch):
    config, _ = world(tmp_path, monkeypatch)
    core = Core(connect(tmp_path / "state" / "sb.db"))
    secret = "ghp_" + "A" * 36

    async def runner(argv, env, timeout):
        Path(argv[-1]).mkdir()
        return CmdResult(
            128,
            "",
            f"fatal: auth failed for 'https://x-access-token:{secret}@github.com/o/n'\n"
            f"remote: token {secret} revoked",
        )

    with pytest.raises(RepoError) as info:
        await add_repo(config, auth_for(tmp_path), "octo/app", core=core, runner=runner)
    assert secret not in str(info.value) and "x-access-token" not in str(info.value)
    assert all(
        secret not in data and "x-access-token" not in data for _, data in events(core)
    )
    assert [p.name.split(".failed-")[0] for p in (tmp_path / "repos").iterdir()] == [
        "app"
    ]


async def test_clone_timeout_moves_the_partial_clone_aside(tmp_path, monkeypatch):
    config, cfg = world(tmp_path, monkeypatch)
    before = (cfg / "repos.yaml").read_bytes()
    seen = {}

    async def runner(argv, env, timeout):
        seen.update(argv=list(argv), env=dict(env), timeout=timeout)
        Path(argv[-1]).mkdir()
        (Path(argv[-1]) / "partial").write_text("x")
        return CmdResult(124, "", "", timed_out=True)

    with pytest.raises(RepoError, match="timed out"):
        await add_repo(config, auth_for(tmp_path), "octo/app", runner=runner)
    assert (cfg / "repos.yaml").read_bytes() == before
    names = [p.name for p in (tmp_path / "repos").iterdir()]
    assert len(names) == 1 and names[0].startswith("app.failed-")  # kept, never deleted
    assert (tmp_path / "repos" / names[0] / "partial").exists()
    # The M3b-safe argv: credential helper cleared then scoped, hooks and
    # fsmonitor off, `--` before the URL; a timeout; GH_CONFIG_DIR per command.
    argv = seen["argv"]
    assert argv[:5] == [
        "git",
        "-c",
        "credential.helper=",
        "-c",
        f"credential.https://github.com.helper=!{tmp_path}/bin/gh auth git-credential",
    ]
    assert "core.hooksPath=/dev/null" in argv and "core.fsmonitor=false" in argv
    assert (
        argv[-4:-2] == ["clone", "--"] and argv[-2] == "https://github.com/octo/app.git"
    )
    assert seen["timeout"] == repo_registry.CLONE_TIMEOUT
    assert seen["env"]["GH_CONFIG_DIR"] == str(tmp_path / "gh")
    assert seen["env"]["GIT_TERMINAL_PROMPT"] == "0"


async def test_an_interrupted_clone_is_moved_aside(tmp_path, monkeypatch):
    config, cfg = world(tmp_path, monkeypatch)
    before = (cfg / "repos.yaml").read_bytes()

    async def runner(argv, env, timeout):
        Path(argv[-1]).mkdir()
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await add_repo(config, auth_for(tmp_path), "octo/app", runner=runner)
    assert (cfg / "repos.yaml").read_bytes() == before
    names = [p.name for p in (tmp_path / "repos").iterdir()]
    assert len(names) == 1 and names[0].startswith("app.failed-")
    # The alias is free again: a retry works.
    await add_repo(config, auth_for(tmp_path), "octo/app")
    assert [r.alias for r in config.repos] == ["app"]


async def test_a_clone_killed_with_the_daemon_never_occupies_the_alias(
    tmp_path, monkeypatch
):
    """SIGKILL runs no cleanup: the clone goes to a staging name first."""
    config, _ = world(tmp_path, monkeypatch)
    seen = {}

    async def runner(argv, env, timeout):
        seen["target"] = Path(argv[-1])
        return CmdResult(1, "", "boom")

    with pytest.raises(RepoError):
        await add_repo(config, auth_for(tmp_path), "octo/app", runner=runner)
    assert seen["target"].parent == tmp_path / "repos"
    assert seen["target"].name != "app"


# 6. default branch -------------------------------------------------------------


async def test_missing_default_branch_is_refused_and_kept_aside(tmp_path, monkeypatch):
    config, cfg = world(tmp_path, monkeypatch)
    with pytest.raises(RepoError, match="default branch"):
        await add_repo(config, auth_for(tmp_path), "octo/app", default_branch="nope")
    assert yaml.safe_load((cfg / "repos.yaml").read_text())["repos"] == []
    names = [p.name for p in (tmp_path / "repos").iterdir()]
    assert len(names) == 1 and names[0].startswith("app.failed-")


# 5. concurrency -------------------------------------------------------------------


async def test_two_simultaneous_adds_register_once(tmp_path, monkeypatch):
    config, cfg = world(tmp_path, monkeypatch)
    auth = auth_for(tmp_path)
    results = await asyncio.gather(
        add_repo(config, auth, "octo/app"),
        add_repo(config, auth, "octo/app"),
        return_exceptions=True,
    )
    assert sum(isinstance(r, RepoError) for r in results) == 1
    assert [r.alias for r in config.repos] == ["app"]
    assert [
        r["alias"] for r in yaml.safe_load((cfg / "repos.yaml").read_text())["repos"]
    ] == ["app"]


async def test_an_add_in_another_process_holds_the_lock(tmp_path, monkeypatch):
    config, cfg = world(tmp_path, monkeypatch)
    lock_path = repo_registry.lock_path(config)
    with open(lock_path, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        task = asyncio.create_task(add_repo(config, auth_for(tmp_path), "octo/app"))
        await asyncio.sleep(0.5)
        assert not task.done() and list((tmp_path / "repos").iterdir()) == []
        # Meanwhile the "other process" registered the same alias.
        (cfg / "repos.yaml").write_text("repos:\n  - alias: app\n    path: /x\n")
        fcntl.flock(held, fcntl.LOCK_UN)
    with pytest.raises(RepoError, match="already registered"):
        await task
    assert list((tmp_path / "repos").iterdir()) == []


# 4. repos.yaml append ----------------------------------------------------------

NEW = RepoConfig(alias="b", path=Path("/srv/b"), default_branch="main")


def test_append_preserves_comments_and_both_indent_styles(tmp_path):
    f = tmp_path / "repos.yaml"
    for head in (
        "# my repos\nrepos:\n- alias: a  # first\n  path: /srv/a\n",
        "# my repos\nrepos:  # list\n  # a comment line\n"
        "  - alias: a\n    path: /srv/a\n"
        "    auto_allow_commands:\n      - uv run pytest\n# trailing comment\n",
    ):
        f.write_text(head)
        append_repo_yaml(f, NEW)
        text = f.read_text()
        assert text.startswith(head)
        data = yaml.safe_load(text)["repos"]
        assert [r["alias"] for r in data] == ["a", "b"]
        assert data[1] == {"alias": "b", "path": "/srv/b", "default_branch": "main"}
    assert list(tmp_path.glob("repos.yaml.bak-*"))  # a backup, never deleted


@pytest.mark.parametrize(
    "initial",
    [
        "",
        "\n",
        "# only a comment\n",
        "repos: []\n",
        "repos: [] # none yet\n",
        "repos:\n",
        "repos:",
        "# head\nrepos: []",
        "settings_note: 1\nrepos: []\n",
    ],
)
def test_append_to_empty_forms(tmp_path, initial):
    f = tmp_path / "repos.yaml"
    f.write_text(initial)
    append_repo_yaml(f, NEW)
    text = f.read_text()
    loaded = yaml.safe_load(text)
    assert loaded["repos"] == [
        {"alias": "b", "path": "/srv/b", "default_branch": "main"}
    ]
    for line in initial.splitlines():
        if line.startswith("#"):
            assert line in text
    if "none yet" in initial:
        assert "# none yet" in text


@pytest.mark.parametrize(
    "initial",
    [
        "repos:\n  - alias: a\n    path: /a\nextra: 1\n",
        "repos: [{alias: a, path: /a}]\n",
        "repos: [unclosed\n",
        "- just a list\n",
        "repos: 3\n",
        "repos:\n  - alias: b\n    path: /b\n",  # alias taken
        "repos:\n  - alias: a\n    path: /a\n...\n",
        "repos:\n\t- alias: a\n",
    ],
)
def test_append_refuses_unsafe_shapes_and_leaves_the_file(tmp_path, initial):
    f = tmp_path / "repos.yaml"
    f.write_text(initial)
    with pytest.raises(RepoError):
        append_repo_yaml(f, NEW)
    assert f.read_text() == initial
    assert [p.name for p in tmp_path.iterdir() if p.name != "repos.yaml.lock"] == [
        "repos.yaml"
    ]


def test_append_refusal_for_a_key_after_repos_says_how_to_fix(tmp_path):
    f = tmp_path / "repos.yaml"
    f.write_text("repos:\n  - alias: a\n    path: /a\nextra: 1\n")
    with pytest.raises(RepoError, match="fix:"):
        append_repo_yaml(f, NEW)


def test_append_quotes_values_yaml_would_misread(tmp_path):
    f = tmp_path / "repos.yaml"
    f.write_text("repos: []\n")
    odd = RepoConfig(alias="yes", path=Path("/srv/x: #y"), default_branch="1.0")
    append_repo_yaml(f, odd)
    assert yaml.safe_load(f.read_text())["repos"] == [
        {"alias": "yes", "path": "/srv/x: #y", "default_branch": "1.0"}
    ]


# 7. reload --------------------------------------------------------------------------


def test_reload_repos_follows_the_file_and_survives_garbage(tmp_path, monkeypatch):
    config, cfg = world(tmp_path, monkeypatch)
    assert config.config_dir == cfg
    same_list = config.repos
    assert config.reload_repos() is False  # unchanged since load
    (cfg / "repos.yaml").write_text("repos:\n  - alias: x\n    path: /x\n")
    assert config.reload_repos() is True and config.repos is same_list
    assert same_list[0].alias == "x"
    assert config.reload_repos() is False
    for garbage in (
        "repos: [unclosed",
        "repos:\n  - alias: y\n",
        "- 1\n",
        "repos: 3\n",
    ):
        (cfg / "repos.yaml").write_text(garbage)
        assert config.reload_repos() is False and [r.alias for r in config.repos] == [
            "x"
        ]
    (cfg / "repos.yaml").rename(cfg / "moved.yaml")
    assert config.reload_repos() is False and [r.alias for r in config.repos] == ["x"]


# 8. server mode: hardening and doctor ------------------------------------------------


def mode(p: Path) -> int:
    return stat.S_IMODE(p.lstat().st_mode)


async def test_server_mode_add_hardens_and_doctor_passes(tmp_path, monkeypatch):
    config, _ = world(tmp_path, monkeypatch, **server(tmp_path))
    result = await add_repo(config, auth_for(tmp_path), "octo/app")
    repo = result.repo.path
    gid = os.getgid()
    assert mode(repo) == 0o2750 and repo.stat().st_gid == gid
    assert mode(repo / ".git") == 0o2770
    assert not mode(repo / ".git" / "config") & 0o027
    assert not mode(repo / ".git" / "hooks") & 0o027
    for p in (repo / ".git" / "hooks").iterdir():
        assert not mode(p) & 0o027
    assert mode(repo / ".git" / "objects") & 0o2070 == 0o2070
    for base, dirs, files in os.walk(repo):
        for name in dirs + files:
            p = Path(base) / name
            assert p.lstat().st_gid == gid and not mode(p) & 0o007, p
            if ".git" not in p.relative_to(repo).parts:
                assert not mode(p) & 0o020, p
    assert git("config", "core.sharedRepository", cwd=repo) == "group"
    assert result.root_steps == (
        f"chattr +i {repo}/.git/config",
        f"chattr +i {repo}/.git/hooks",
    )

    immutable = {s.removeprefix("chattr +i ") for s in result.root_steps}

    def lsattr(argv):  # root ran the printed steps
        flags = (
            "----i---------e----" if argv[-1] in immutable else "--------------e----"
        )
        return doctor.CommandResult(0, f"{flags} {argv[-1]}\n", "")

    for platform in ("linux", "darwin"):
        check = doctor._repo_permissions(
            config, lsattr, platform, worker_uid=os.getuid() + 1
        )
        assert check.ok, check.detail
    # Before root runs the steps, doctor on Linux still says what is missing.
    check = doctor._repo_permissions(
        config,
        lambda argv: doctor.CommandResult(0, f"------ {argv[-1]}\n", ""),
        "linux",
        worker_uid=os.getuid() + 1,
    )
    assert not check.ok and "chattr +i" in check.detail


def test_harden_on_its_own(tmp_path):
    repo = tmp_path / "clone"
    make_repo(repo)
    (repo / "run.sh").write_text("#!/bin/sh\n")
    (repo / "run.sh").chmod(0o777)
    (repo / "link").symlink_to("/etc/hosts")
    steps = harden(repo, MY_GROUP)
    assert mode(repo) == 0o2750
    assert mode(repo / "run.sh") == 0o750
    assert mode(repo / ".git" / "config") & 0o070 == 0o040
    assert any(s.endswith(".git/config") for s in steps)
    assert Path("/etc/hosts").exists() and (repo / "link").is_symlink()


@pytest.mark.parametrize(
    "extra,match",
    [
        ({"worker_group": None}, "worker_group"),
        ({"worker_group": "no-such-group-sb"}, "no-such-group-sb"),
    ],
)
async def test_server_mode_refusals_before_any_process(
    tmp_path, monkeypatch, extra, match
):
    config, _ = world(tmp_path, monkeypatch, **(server(tmp_path) | extra))
    with pytest.raises(RepoError, match=match):
        await add_repo(config, auth_for(tmp_path), "octo/app", runner=no_process)
    assert list((tmp_path / "repos").iterdir()) == []


async def test_server_mode_refuses_a_group_the_daemon_is_not_in(tmp_path, monkeypatch):
    mine = set(os.getgroups()) | {os.getgid()}
    other = next((g for g in grp.getgrall() if g.gr_gid not in mine), None)
    if other is None:
        pytest.skip("this host has no group the test user is not in")
    config, _ = world(
        tmp_path, monkeypatch, **(server(tmp_path) | {"worker_group": other.gr_name})
    )
    with pytest.raises(RepoError, match="fix:"):
        await add_repo(config, auth_for(tmp_path), "octo/app", runner=no_process)


async def test_server_mode_refuses_a_writable_repos_root(tmp_path, monkeypatch):
    config, _ = world(tmp_path, monkeypatch, **server(tmp_path))
    (tmp_path / "repos").chmod(0o2770)
    with pytest.raises(RepoError, match="2750"):
        await add_repo(config, auth_for(tmp_path), "octo/app", runner=no_process)


async def test_codex_repos_must_live_under_the_codex_worker_root(tmp_path, monkeypatch):
    codex = {
        "accounts": [
            {
                "alias": "cx",
                "provider": "codex",
                "config_dir": "/srv/switchboard/accounts/codex-cx",
            }
        ]
    }
    config, _ = world(
        tmp_path,
        monkeypatch,
        _accounts=codex,
        **(
            server(tmp_path)
            | {"codex_worker_cli": "/usr/bin/true", "codex_worker_user": "sbcodex-t"}
        ),
    )
    with pytest.raises(RepoError, match="/srv/switchboard/repos"):
        await add_repo(config, auth_for(tmp_path), "octo/app", runner=no_process)


async def test_no_repos_root_or_unwritable_config_is_refused_first(
    tmp_path, monkeypatch
):
    config, cfg = world(tmp_path, monkeypatch)
    config.settings.repos_root = None
    with pytest.raises(RepoError, match="repos_root"):
        await add_repo(config, auth_for(tmp_path), "octo/app", runner=no_process)
    config, cfg = load_config(cfg), cfg
    (tmp_path / "repos").rmdir()
    with pytest.raises(RepoError, match="fix:"):
        await add_repo(config, auth_for(tmp_path), "octo/app", runner=no_process)
    (tmp_path / "repos").mkdir()
    cfg.chmod(0o555)
    try:
        with pytest.raises(RepoError, match="cannot write"):
            await add_repo(config, auth_for(tmp_path), "octo/app", runner=no_process)
    finally:
        cfg.chmod(0o755)
    assert list((tmp_path / "repos").iterdir()) == []


async def test_laptop_repo_that_would_undo_home_confinement_is_refused(
    tmp_path, monkeypatch
):
    config, _ = world(tmp_path, monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path / "repos" / "app"))
    with pytest.raises(RepoError, match=r"\$HOME"):
        await add_repo(config, auth_for(tmp_path), "octo/app", runner=no_process)
    assert list((tmp_path / "repos").iterdir()) == []


async def test_cancelling_the_runner_kills_the_process_group(tmp_path):
    """The default runner: an interrupted add leaves no git running."""
    from switchboard.core.github import run_cmd

    pidfile = tmp_path / "pid"
    script = f"sleep 30 & echo $! > {pidfile}; wait"
    task = asyncio.create_task(
        run_cmd(["/bin/sh", "-c", script], {"PATH": "/usr/bin:/bin"}, 60)
    )
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            break
        await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    pid = int(pidfile.read_text())
    # 091 gate fix: "no git running" is the grandchild dead, not reaped. The
    # killed grandchild's parent (the shell) dies with it, so its zombie is
    # launchd's to reap, on launchd's time; `kill(pid, 0)` succeeds on a
    # zombie, which made this fail under the full suite's load. A zombie, or
    # the pid gone, is the condition.
    for _ in range(100):
        if _not_running(pid):
            break
        await asyncio.sleep(0.02)
    else:
        pytest.fail("the grandchild survived the cancellation")


def _not_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    got = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return got == "" or got.startswith("Z")


# end 091 gate fix
