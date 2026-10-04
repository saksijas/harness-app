"""GitHub auth for the daemon only (M3c Task 8), with a fake `gh` and real git.

Failure modes pinned here (written before the code):
1. GH_TOKEN, GITHUB_TOKEN, GH_CONFIG_DIR, GITHUB_ENTERPRISE_TOKEN or an
   unlisted GH_FOO / GITHUB_FOO in the daemon environment reaches a worker:
   it must be blanked for Claude (workers and the orchestrator brain) and
   absent for Codex (allowlist).
2. The credential helper hands the github.com token to another host (a remote
   or redirect to evil.example.com).
3. An inherited helper (daemon user's global config, a system config, the
   repo's .git/config, plain or URL-scoped `credential.https://github.com.helper`)
   still runs: it would see the token on `store` or answer `get` itself.
4. GH_TOKEN / GITHUB_TOKEN in the base env overrides the pinned config dir.
5. git or gh prompts on a terminal (hangs the daemon) instead of failing.
6. gh_config_dir unset silently defaults to ~/.config/gh; a relative one is
   accepted and resolves against the daemon's cwd.
7. gh hangs, exits non-zero or prints non-JSON: gh_json must raise a short
   GitHubError (never echoing stderr, which can carry token fragments).
8. A daemon git call that uses the helper drops the M3b pin (GIT_DIR,
   GIT_COMMON_DIR, GIT_CONFIG_NOSYSTEM, core.hooksPath=/dev/null) or the
   planted-commondir refusal.
9. The gh config dir is missing from the Claude sandbox denyRead for workers
   or for the orchestrator brain.
"""

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from switchboard.app import claude_brain_factory
from switchboard.config import AccountConfig, Config, Settings
from switchboard.core.github import (
    CmdResult,
    GitHubError,
    gh_json,
    github_auth,
    run_git_authed,
)
from switchboard.core.worktrees import WorktreeError
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.env import codex_env, scrubbed_overrides
from tests.test_worktrees import make_repo

GH_NAMES = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_CONFIG_DIR",
    "GITHUB_ENTERPRISE_TOKEN",
    "GH_FOO",
    "GITHUB_FOO",
)

FAKE_GH = """#!{py}
import json, os, sys, time
cfg = os.environ.get("GH_CONFIG_DIR", "")
with open(os.path.join(cfg, "calls.log"), "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["auth", "git-credential"]:
    sys.stdin.read()
    if sys.argv[3] == "get":
        print("username=x-access-token")
        print("password=" + open(os.path.join(cfg, "token")).read().strip())
elif sys.argv[1:3] == ["repo", "list"]:
    print('[{{"nameWithOwner":"o/r"}}]')
elif sys.argv[1:2] == ["garbage"]:
    print("not json")
elif sys.argv[1:2] == ["hang"]:
    time.sleep(30)
else:
    sys.stderr.write("secret-fragment tok-123\\n")
    sys.exit(2)
"""

# Logs whatever git hands it (a planted helper would get the token on `store`).
SPY_HELPER = """#!/bin/sh
cat >> {log}
echo "op=$1" >> {log}
"""


def make(tmp_path, **kw):
    gh = tmp_path / "gh"
    gh.write_text(FAKE_GH.format(py=sys.executable))
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
    cfg_dir = tmp_path / "ghcfg"
    cfg_dir.mkdir()
    (cfg_dir / "token").write_text("tok-123\n")
    config = Config(
        settings=Settings(
            db_path=tmp_path / "d",
            worktree_root=tmp_path / "w",
            tailscale_login="m@e.c",
            gh_cli=gh,
            gh_config_dir=cfg_dir,
            **kw,
        ),
        accounts=[
            AccountConfig(
                alias="claude-a", provider="claude", config_dir=tmp_path / "ca"
            ),
            AccountConfig(
                alias="claude-b", provider="claude", config_dir=tmp_path / "cb"
            ),
        ],
        repos=[],
    )
    return config, github_auth(config)


def spy(tmp_path: Path, name: str) -> tuple[Path, Path]:
    log = tmp_path / f"{name}.log"
    script = tmp_path / f"{name}.sh"
    script.write_text(SPY_HELPER.format(log=log))
    script.chmod(0o755)
    return script, log


def base_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {"PATH": os.environ["PATH"], "HOME": str(tmp_path), **extra}


def credential(auth, op, host, env, cwd=None):
    return subprocess.run(
        ["git", *auth.git_args(), "credential", op],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        input=f"protocol=https\nhost={host}\nusername=x-access-token\n"
        + ("password=tok-123\n" if op != "fill" else "")
        + "\n",
        timeout=20,
    )


def test_helper_gives_the_token_to_github_only(tmp_path):
    _, auth = make(tmp_path)
    ok = credential(auth, "fill", "github.com", auth.env(base_env(tmp_path)))
    assert ok.returncode == 0 and "password=tok-123" in ok.stdout
    other = credential(auth, "fill", "evil.example.com", auth.env(base_env(tmp_path)))
    assert other.returncode != 0
    assert "tok-123" not in other.stdout + other.stderr


@pytest.mark.parametrize(
    "section",
    [
        '[credential]\n\thelper = "{h}"\n',
        '[credential "https://github.com"]\n\thelper = "{h}"\n',
    ],
)
def test_an_inherited_helper_never_runs(tmp_path, section):
    """Global (and URL-scoped) helpers: never asked, never told the token."""
    _, auth = make(tmp_path)
    helper, log = spy(tmp_path, "planted")
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(section.format(h=helper))
    env = auth.env(base_env(tmp_path, GIT_CONFIG_GLOBAL=str(gitconfig)))
    ops = [
        ("fill", "github.com"),
        ("approve", "github.com"),
        ("fill", "evil.example.com"),
        ("reject", "github.com"),
    ]
    for op, host in ops:
        credential(auth, op, host, env)
    assert not log.exists(), log.read_text()


def test_a_helper_in_the_repo_config_never_runs(tmp_path):
    _, auth = make(tmp_path)
    repo = tmp_path / "repo"
    make_repo(repo)
    helper, log = spy(tmp_path, "repo-helper")
    with (repo / ".git" / "config").open("a") as f:
        f.write(f'[credential]\n\thelper = "{helper}"\n')
    env = auth.env(base_env(tmp_path))
    credential(auth, "approve", "github.com", env, cwd=repo)
    filled = credential(auth, "fill", "github.com", env, cwd=repo)
    assert "password=tok-123" in filled.stdout
    assert not log.exists(), log.read_text()


def test_env_pins_config_disables_prompts_and_drops_tokens(tmp_path):
    config, auth = make(tmp_path)
    tokens = (
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
    )
    env = auth.env({"PATH": "/bin", **dict.fromkeys(tokens, "t")})
    assert env["GH_CONFIG_DIR"] == str(config.settings.gh_config_dir)
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GH_PROMPT_DISABLED"] == "1"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert not set(tokens) & set(env)
    assert env["PATH"] == "/bin"


def test_a_token_in_the_environment_does_not_beat_the_config_dir(tmp_path):
    _, auth = make(tmp_path)
    env = auth.env(base_env(tmp_path, GH_TOKEN="env-token"))
    out = credential(auth, "fill", "github.com", env)
    assert "password=tok-123" in out.stdout and "env-token" not in out.stdout


def test_git_args_clear_helpers_first_and_scope_to_github(tmp_path):
    _, auth = make(tmp_path)
    args = auth.git_args()
    assert args[:2] == ["-c", "credential.helper="]
    assert args[2] == "-c"
    assert args[3].startswith("credential.https://github.com.helper=!")
    assert args[3].endswith(" auth git-credential")


def test_unset_gh_config_dir_means_github_is_off(tmp_path):
    config, _ = make(tmp_path)
    config.settings.gh_config_dir = None
    assert github_auth(config) is None


def test_relative_gh_config_dir_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="absolute"):
        Settings(
            db_path=tmp_path / "d",
            worktree_root=tmp_path / "w",
            tailscale_login="m@e.c",
            gh_config_dir="relative/gh",
        )


async def test_gh_json_parses_and_raises_readably(tmp_path):
    _, auth = make(tmp_path)
    assert await gh_json(auth, ["repo", "list"]) == [{"nameWithOwner": "o/r"}]
    with pytest.raises(GitHubError, match="exit 2") as failed:
        await gh_json(auth, ["nope"])
    assert "tok-123" not in str(failed.value)
    with pytest.raises(GitHubError, match="not JSON"):
        await gh_json(auth, ["garbage"])
    with pytest.raises(GitHubError, match="timed out"):
        await gh_json(auth, ["hang"], timeout=0.5)


async def test_gh_json_runs_with_the_pinned_env_only(tmp_path, monkeypatch):
    _, auth = make(tmp_path)
    monkeypatch.setenv("GH_TOKEN", "leak")
    monkeypatch.setenv("SWITCHBOARD_TELEGRAM_TOKEN", "leak")
    seen = {}

    async def runner(argv, env, timeout):
        seen.update(argv=list(argv), env=dict(env), timeout=timeout)
        return CmdResult(0, "[]", "")

    assert await gh_json(auth, ["repo", "list"], runner=runner) == []
    assert seen["argv"] == [auth.gh, "repo", "list"]
    assert seen["env"]["GH_CONFIG_DIR"] == str(auth.config_dir)
    assert "leak" not in seen["env"].values()


def test_workers_never_get_github_names(tmp_path, monkeypatch):
    for name in GH_NAMES:
        monkeypatch.setenv(name, "x")
    out = scrubbed_overrides()
    assert all(out[n] == "" for n in GH_NAMES)
    assert not any(k.startswith(("GH_", "GITHUB_")) for k in codex_env(tmp_path))


def test_claude_workers_deny_read_the_gh_dir_and_blank_its_env(tmp_path, monkeypatch):
    config, _ = make(tmp_path)
    monkeypatch.setenv("GH_TOKEN", "x")
    opts = ClaudeRuntime.for_config(config).isolation(tmp_path / "ca", None)
    denied = opts["sandbox"]["filesystem"]["denyRead"]
    assert str(config.settings.gh_config_dir) in denied
    assert str(tmp_path / "cb") in denied  # every account dir is still denied
    assert opts["env"]["GH_TOKEN"] == ""


def test_the_orchestrator_brain_denies_the_gh_dir(tmp_path, monkeypatch):
    config, _ = make(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setattr("switchboard.app.build_server", lambda tools: {})
    tools = type("T", (), {"record_tool": staticmethod(lambda *a: None)})()
    brain = claude_brain_factory(config)(tools)
    options = brain.options(None)
    denied = options.sandbox["filesystem"]["denyRead"]
    assert denied[0] == str(tmp_path / "ca")  # its own config dir first
    assert str(config.settings.gh_config_dir) in denied
    assert str(tmp_path / "cb") in denied
    assert options.env["GITHUB_TOKEN"] == ""


def test_config_sandbox_deny_read_lists_accounts_then_gh(tmp_path):
    config, _ = make(tmp_path)
    assert config.sandbox_deny_read() == [
        tmp_path / "ca",
        tmp_path / "cb",
        config.settings.gh_config_dir,
    ]
    config.settings.gh_config_dir = None
    assert config.sandbox_deny_read() == [tmp_path / "ca", tmp_path / "cb"]


def test_authed_git_in_a_repo_keeps_the_m3b_pin(tmp_path, monkeypatch):
    """Daemon git calls with the helper still go through _run_git's pin."""
    _, auth = make(tmp_path)
    repo = tmp_path / "repo"
    make_repo(repo)
    helper, _log = spy(tmp_path, "planted")
    with (repo / ".git" / "config").open("a") as f:
        f.write(f'[credential]\n\thelper = "{helper}"\n[core]\n\thooksPath = /evil\n')
    monkeypatch.setenv("HOME", str(tmp_path))

    def git(*args):
        return run_git_authed(auth, repo, list(args))

    helpers = git("config", "-z", "--get-all", "credential.helper").split("\0")
    assert helpers == [str(helper), "", ""]  # the empty command-line value is last
    scoped = git("config", "--get", "credential.https://github.com.helper")
    assert scoped.endswith(" auth git-credential")
    assert git("config", "--get", "core.hooksPath") == "/dev/null"
    assert Path(git("rev-parse", "--git-dir")) == (repo / ".git").absolute()
    (repo / ".git" / "commondir").write_text("/elsewhere\n")
    with pytest.raises(WorktreeError, match="commondir"):
        git("status")


def test_git_argv_for_a_repo_less_command_is_hardened(tmp_path):
    _, auth = make(tmp_path)
    argv = auth.git_argv(["clone", "https://github.com/o/r", "dest"])
    assert argv[0] == "git"
    # M3c security review: git_args grew `-c core.askPass=`, so the slice
    # follows its length (was argv[1:5] / argv[5:9]).
    n = 1 + len(auth.git_args())
    assert argv[1:n] == auth.git_args()  # same order as _run_git: _SAFE last
    safe = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    assert argv[n : n + 4] == safe
    assert argv[-3:] == ["clone", "https://github.com/o/r", "dest"]


# M3c security review. Failure modes: (a) the daemon's own GH_TOKEN /
# GITHUB_TOKEN reaches `gh auth git-credential` through run_git_authed's env
# ({**os.environ, **auth.env()}) and overrides the pinned config dir; (b) an
# inherited GIT_ASKPASS / SSH_ASKPASS or a planted core.askPass runs a program
# (or prompts) when the helper has no answer.
ENV_ALIAS = "[alias]\n\tenvdump = !env\n"


def test_authed_git_drops_the_daemons_token_names(tmp_path, monkeypatch):
    _, auth = make(tmp_path)
    repo = tmp_path / "repo"
    make_repo(repo)
    with (repo / ".git" / "config").open("a") as f:
        f.write(ENV_ALIAS)
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GH_HOST"):
        monkeypatch.setenv(name, "daemon-secret")
    monkeypatch.setenv("GIT_ASKPASS", "/usr/bin/evil-askpass")
    monkeypatch.setenv("SSH_ASKPASS", "/usr/bin/evil-askpass")
    out = run_git_authed(auth, repo, ["envdump"])
    env = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    assert "daemon-secret" not in out
    assert env["GH_CONFIG_DIR"] == str(auth.config_dir)
    assert env["GIT_ASKPASS"] == "" and env["SSH_ASKPASS"] == ""
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_askpass_is_blanked_in_env_and_config(tmp_path):
    _, auth = make(tmp_path)
    env = auth.env({"GIT_ASKPASS": "/x", "SSH_ASKPASS": "/y"})
    assert env["GIT_ASKPASS"] == "" and env["SSH_ASKPASS"] == ""
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    args = auth.git_args()
    assert args[args.index("core.askPass=") - 1] == "-c"
    repo = tmp_path / "repo"
    make_repo(repo)
    with (repo / ".git" / "config").open("a") as f:
        f.write("[core]\n\taskPass = /planted\n")
    assert run_git_authed(auth, repo, ["config", "--get", "core.askPass"]) == ""
