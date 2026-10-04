"""Laptop-mode home read confinement (M3c Task 11).

Failure modes pinned here:
1. A sandboxed `cat ~/.ssh/id_ed25519` is readable because $HOME is not in
   denyRead, or an allow entry re-exposes a credential location.
2. `home_read_allow: ["~"]`, `["/Users"]`, `["~/.config"]`, a `..` path or a
   symlink into `~/.ssh` is silently honoured instead of refused at startup.
3. A repo added after the daemon started is unreadable to the next run (the
   policy is frozen at startup instead of evaluated per run).
4. Server mode, `sandbox.enabled: false` or `home_confinement: off` change
   the sandbox (the deployed setup must not move).
5. The toolchains a run needs (uv, cargo, git config) or the worktree and
   repo it works in are denied, so every build breaks.
6. A repo or worktree_root that IS $HOME (or above it) re-allows everything.
7. The state directory (database) becomes readable through an allow entry.
"""

from pathlib import Path

import pytest

from switchboard.app import build
from switchboard.config import (
    AccountConfig,
    Config,
    RepoConfig,
    SandboxConfig,
    Settings,
)
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.home_confine import home_confinement
from switchboard.runtimes.sandbox import sandbox_settings


def laptop(tmp_path, home, **kw):
    settings = dict(
        db_path=home / ".sb" / "sb.db",
        worktree_root=home / ".sb" / "wt",
        tailscale_login="m@e.c",
        dashboard_dir=tmp_path / "nd",
    )
    settings.update(kw)
    return Config(
        settings=Settings(**settings),
        accounts=[
            AccountConfig(
                alias="claude-a", provider="claude", config_dir=home / ".sb" / "ca"
            )
        ],
        repos=[RepoConfig(alias="app", path=home / "Repos" / "app")],
    )


def make_home(tmp_path):
    h = (tmp_path / "home").resolve()
    for d in (".cargo", ".local/bin", ".ssh", "Repos/app", ".sb/wt"):
        (h / d).mkdir(parents=True)
    (h / ".gitconfig").write_text("[user]\n\tname = t\n")
    return h


@pytest.fixture
def home(tmp_path):
    return make_home(tmp_path)


def test_laptop_denies_home_and_reallows_what_runs_need(tmp_path, home):
    c = home_confinement(laptop(tmp_path, home), home)
    assert home in c.deny
    assert home / ".cargo" / "credentials" in c.deny
    assert home / ".cargo" / "credentials.toml" in c.deny
    want = {home / ".sb" / "wt", home / "Repos" / "app", home / ".cargo"}
    assert want | {home / ".local" / "bin", home / ".gitconfig"} <= set(c.allow)
    assert home / ".rustup" not in c.allow  # defaults that do not exist are not listed
    assert not any(a == home or a in home.parents or a.name == ".ssh" for a in c.allow)


def test_the_state_dir_is_denied_even_inside_an_allowed_path(tmp_path, home):
    cfg = laptop(tmp_path, home, db_path=home / "Repos" / "app" / ".state" / "sb.db")
    c = home_confinement(cfg, home)
    assert home / "Repos" / "app" / ".state" in c.deny


def test_server_mode_sandbox_off_and_setting_off_confine_nothing(tmp_path, home):
    server = laptop(tmp_path, home, worker_user="sbworker", worker_cli=tmp_path / "w")
    assert home_confinement(server, home) is None
    cfg = laptop(tmp_path, home)
    cfg.settings.sandbox = SandboxConfig(enabled=False)
    assert home_confinement(cfg, home) is None
    assert (
        home_confinement(laptop(tmp_path, home, home_confinement="off"), home) is None
    )


@pytest.mark.parametrize(
    "bad", ["home", "tilde", "parent", "ssh", "ssh-key", "config", "gh", "dotdot",
            "symlink", "relative", "state"]
)  # fmt: skip
def test_dangerous_allow_entries_are_rejected(tmp_path, home, bad):
    (home / "link").symlink_to(home / ".ssh")
    path = {
        "home": home,
        "tilde": Path("~"),
        "parent": home.parent,
        "ssh": home / ".ssh",
        "ssh-key": Path("~/.ssh/id_ed25519"),
        "config": home / ".config",
        "gh": home / ".config" / "gh",
        "dotdot": home / "Repos" / ".." / ".ssh",
        "symlink": home / "link",
        "relative": Path("toolchain"),
        "state": home / ".sb",
    }[bad]
    cfg = laptop(tmp_path, home, home_read_allow=[path])
    with pytest.raises(ValueError, match="home_read_allow"):
        home_confinement(cfg, home)


@pytest.mark.parametrize("where", ["worktree_root", "repo"])
def test_a_run_path_that_is_home_itself_is_rejected(tmp_path, home, where):
    if where == "worktree_root":
        cfg = laptop(tmp_path, home, worktree_root=home)
    else:
        cfg = laptop(tmp_path, home)
        cfg.repos.append(RepoConfig(alias="all", path=home))
    with pytest.raises(ValueError, match=where):
        home_confinement(cfg, home)


def test_extra_allow_paths_are_honoured_and_tilde_is_home(tmp_path, home):
    (home / "toolchain").mkdir()
    cfg = laptop(tmp_path, home, home_read_allow=[home / "toolchain", Path("~/.bun")])
    c = home_confinement(cfg, home)
    assert home / "toolchain" in c.allow and home / ".bun" in c.allow


def test_sandbox_settings_carry_deny_and_allow(tmp_path, home):
    cfg = laptop(tmp_path, home)
    c = home_confinement(cfg, home)
    deny = [a.config_dir for a in cfg.accounts]
    s = sandbox_settings(
        cfg.settings.sandbox, deny_read=[*deny, *c.deny], allow_read=c.allow
    )
    fs = s["filesystem"]
    assert str(home) in fs["denyRead"] and str(home / ".sb" / "ca") in fs["denyRead"]
    assert str(home / "Repos" / "app") in fs["allowRead"]


def test_runtime_policy_is_evaluated_per_run(tmp_path, home):
    cfg = laptop(tmp_path, home)
    (home / "Repos" / "new").mkdir()
    rt = ClaudeRuntime.for_config(cfg, home=home)
    fs = rt.isolation(cfg.accounts[0].config_dir, None)["sandbox"]["filesystem"]
    before = fs["allowRead"]
    assert fs["denyRead"][0] == str(cfg.accounts[0].config_dir)  # own account first
    cfg.repos.append(RepoConfig(alias="new", path=home / "Repos" / "new"))
    fs = rt.isolation(cfg.accounts[0].config_dir, None)["sandbox"]["filesystem"]
    new = str(home / "Repos" / "new")
    assert new not in before and new in fs["allowRead"]


def test_build_runs_keep_their_git_write_rules(tmp_path, home):
    cfg = laptop(tmp_path, home)
    git_dir = home / "Repos" / "app" / ".git"
    fs = ClaudeRuntime.for_config(cfg, home=home).isolation(
        cfg.accounts[0].config_dir, git_dir
    )["sandbox"]["filesystem"]
    assert fs["allowWrite"] == [str(git_dir)]
    assert fs["denyWrite"] == [str(git_dir / "hooks"), str(git_dir / "config")]


def test_server_mode_runtime_has_no_allow_read(tmp_path, home):
    cfg = laptop(tmp_path, home, worker_user="sbworker", worker_cli=tmp_path / "w")
    rt = ClaudeRuntime.for_config(cfg, home=home)
    fs = rt.isolation(cfg.accounts[0].config_dir, None)["sandbox"]["filesystem"]
    assert "allowRead" not in fs and str(home) not in fs["denyRead"]


def test_the_orchestrator_session_is_confined_too(tmp_path, home):
    from switchboard.app import claude_brain_factory
    from switchboard.orchestrator.claude_brain import ClaudeBrain
    from switchboard.orchestrator.tools import OrchestratorTools
    from switchboard.runtimes.fake import FakeRuntime

    cfg = laptop(tmp_path, home)
    _, manager = build(cfg, runtimes={"claude": FakeRuntime()}, environ={})

    async def send(text: str) -> None:
        pass

    brain = claude_brain_factory(cfg)(OrchestratorTools(manager, send))
    manager.core.conn.close()
    assert isinstance(brain, ClaudeBrain)
    fs = brain.options(None).sandbox["filesystem"]
    # The real $HOME (the factory does not take a test home): denied, with
    # the orchestrator's cwd (under worktree_root) re-allowed.
    assert str(Path.home().absolute()) in fs["denyRead"]
    assert str(cfg.settings.worktree_root) in fs["allowRead"]


def test_a_bad_allow_entry_refuses_startup(tmp_path, home):
    cfg = laptop(
        tmp_path, home, home_read_allow=[Path("~")], orchestrator_enabled=False
    )
    with pytest.raises(ValueError, match="home_read_allow"):
        build(cfg, {}, environ={})
