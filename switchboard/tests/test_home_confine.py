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


# M3c security review (Tasks 8 and 11). Claude Code 2.1.287 emits the macOS
# read rules in this order: allow all, deny denyRead, allow allowRead, then
# re-deny every plain denyRead path inside or equal to an allowRead path. A
# deny inside an allow wins; an allow strictly inside a deny re-opens it.
# Failure modes pinned here:
# 8. A repo or worktree_root at ~/.config (or a dir holding ~/.ssh, or one
#    inside ~/.ssh) re-opens ~/.config/gh/hosts.yml: run paths are never
#    checked against credential locations, and credential locations are not
#    explicit denies (which would win inside any allow).
# 9. CREDENTIAL_PATHS misses ~/.claude, ~/.claude.json, ~/.codex,
#    ~/Library/Keychains, the git and uv credential stores, so
#    `home_read_allow: ["~/.claude"]` or a symlink to ~/.codex is honoured;
#    DEFAULT_ALLOW's .config/git and .local/share/uv expose the credential
#    files inside them.
# 10. An allow inside (or holding) a sandbox_deny_read() path (an account
#     dir's projects, the gh dir) re-opens it.
# 11. sandbox_deny_read() names /tmp/x but not /private/tmp/x.
# 12. Task 9 cannot vet a single new repo path before registering it.
from switchboard.runtimes.home_confine import (  # noqa: E402
    CREDENTIAL_PATHS,
    DENY_INSIDE_ALLOW,
    check_read_allow,
)


@pytest.mark.parametrize(
    "rel",
    [".claude", ".claude.json", ".codex", "Library/Keychains", ".git-credentials",
     ".config/git/credentials", ".config/gh", ".local/share/uv/credentials"],
)  # fmt: skip
def test_credential_locations_are_listed_and_always_denied(tmp_path, home, rel):
    assert rel in CREDENTIAL_PATHS
    c = home_confinement(laptop(tmp_path, home), home)
    assert home / rel in c.deny


@pytest.mark.parametrize(
    "rel", [".config/git/credentials", ".local/share/uv/credentials"]
)
def test_default_allows_keep_their_credential_files_denied(tmp_path, home, rel):
    assert rel in DENY_INSIDE_ALLOW
    parent = (home / rel).parent
    parent.mkdir(parents=True)
    c = home_confinement(laptop(tmp_path, home), home)
    assert parent in c.allow and home / rel in c.deny


@pytest.mark.parametrize("bad", ["claude", "codex-symlink", "keychains"])
def test_reviewer_probe_allow_entries_are_refused(tmp_path, home, bad):
    (home / ".codex").mkdir()
    (home / "lnk").symlink_to(home / ".codex", target_is_directory=True)
    path = {
        "claude": Path("~/.claude"),
        "codex-symlink": Path("~/lnk"),
        "keychains": Path("~/Library/Keychains/login.keychain-db"),
    }[bad]
    cfg = laptop(tmp_path, home, home_read_allow=[path])
    with pytest.raises(ValueError, match=r"home_read_allow.*credential"):
        home_confinement(cfg, home)


@pytest.mark.parametrize(
    ("where", "rel"),
    [("repo", ".config"), ("repo", ".config/gh"), ("repo", ".ssh/sub"),
     ("repo", "Library"), ("worktree_root", ".config"),
     ("worktree_root", ".codex/wt")],
)  # fmt: skip
def test_run_paths_overlapping_a_credential_location_refuse(tmp_path, home, where, rel):
    target = home / rel
    if where == "repo":
        cfg = laptop(tmp_path, home)
        cfg.repos.append(RepoConfig(alias="dot", path=target))
    else:
        cfg = laptop(tmp_path, home, worktree_root=target)
    with pytest.raises(ValueError, match=rf"{where}.*credential location"):
        home_confinement(cfg, home)


def test_a_symlinked_repo_into_a_credential_location_refuses(tmp_path, home):
    (home / ".config" / "gh").mkdir(parents=True)
    link = home / "Repos" / "sneaky"
    link.symlink_to(home / ".config", target_is_directory=True)
    cfg = laptop(tmp_path, home)
    cfg.repos.append(RepoConfig(alias="sneaky", path=link))
    with pytest.raises(ValueError, match=r"repo sneaky.*credential location"):
        home_confinement(cfg, home)


@pytest.mark.parametrize("which", ["account", "account-projects", "gh", "gh-file"])
def test_allows_inside_a_sandbox_deny_read_path_refuse(tmp_path, home, which):
    gh = home / ".sb" / "gh"
    target = {
        "account": home / ".sb" / "ca",
        "account-projects": home / ".sb" / "ca" / "projects",
        "gh": gh,
        "gh-file": gh / "hosts.yml",
    }[which]
    # home_read_allow, a repo and worktree_root are all refused.
    cfg = laptop(tmp_path, home, gh_config_dir=gh, home_read_allow=[target])
    with pytest.raises(ValueError, match=r"home_read_allow.*never read"):
        home_confinement(cfg, home)
    cfg = laptop(tmp_path, home, gh_config_dir=gh)
    cfg.repos.append(RepoConfig(alias="x", path=target))
    with pytest.raises(ValueError, match=r"repo x.*never read"):
        home_confinement(cfg, home)
    cfg = laptop(tmp_path, home, gh_config_dir=gh, worktree_root=target)
    with pytest.raises(ValueError, match=r"worktree_root.*never read"):
        home_confinement(cfg, home)


@pytest.mark.parametrize("where", ["inside", "holding"])
def test_account_dirs_outside_home_are_checked_too(tmp_path, home, where):
    outside = tmp_path / "accounts" / "cb"
    cfg = laptop(tmp_path, home)
    cfg.accounts.append(AccountConfig(alias="b", provider="claude", config_dir=outside))
    path = outside / "projects" / "r" if where == "inside" else outside.parent
    cfg.repos.append(RepoConfig(alias="r", path=path))
    with pytest.raises(ValueError, match=r"repo r.*never read"):
        home_confinement(cfg, home)


def test_check_read_allow_vets_one_path(tmp_path, home):
    cfg = laptop(tmp_path, home, gh_config_dir=home / ".sb" / "gh")
    (home / "Repos" / "ok").mkdir()
    assert check_read_allow(cfg, home / "Repos" / "ok", home=home) is None
    assert "credential location" in check_read_allow(cfg, home / ".config", home=home)
    assert "$HOME" in check_read_allow(cfg, home, home=home)
    assert "$HOME" in check_read_allow(cfg, Path("/"), home=home)
    assert "never read" in check_read_allow(cfg, home / ".sb" / "gh" / "x", home=home)
    server = laptop(tmp_path, home, worker_user="sbworker", worker_cli=tmp_path / "w")
    assert check_read_allow(server, home / ".config", home=home) is None


def test_reviewer_probe2_policy(tmp_path, home):
    """c811_probe2: none of its allows survive; the clean parts still build,
    and no allowRead path lies inside a credential or account deny."""
    (home / ".config" / "gh").mkdir(parents=True)
    (home / ".config" / "git").mkdir(parents=True)
    (home / ".local" / "share" / "uv" / "credentials").mkdir(parents=True)
    (home / ".codex").mkdir()
    (home / "lnk").symlink_to(home / ".codex", target_is_directory=True)
    gh = home / ".sb" / "gh"
    for allow in (Path("~/lnk"), Path("~/.claude"), home / ".sb" / "ca" / "projects"):
        cfg = laptop(tmp_path, home, gh_config_dir=gh, home_read_allow=[allow])
        with pytest.raises(ValueError):
            home_confinement(cfg, home)
    cfg = laptop(tmp_path, home, gh_config_dir=gh)
    cfg.repos.append(RepoConfig(alias="dot", path=home / ".config"))
    with pytest.raises(ValueError, match="repo dot"):
        home_confinement(cfg, home)
    cfg.repos.pop()
    fs = ClaudeRuntime.for_config(cfg, home=home).isolation(
        cfg.accounts[0].config_dir, None
    )["sandbox"]["filesystem"]
    for rel in (".config/gh", ".config/git/credentials", ".codex", ".claude",
                ".local/share/uv/credentials"):  # fmt: skip
        assert str(home / rel) in fs["denyRead"]
    assert str(home / ".config" / "git") in fs["allowRead"]
    by_design = {str(home), str(cfg.settings.db_path.parent)}  # root, state dir
    for allowed in fs["allowRead"]:
        for denied in set(fs["denyRead"]) - by_design:
            assert not Path(allowed).is_relative_to(denied), (allowed, denied)


def test_sandbox_deny_read_adds_resolved_forms(tmp_path):
    real = tmp_path / "real"
    (real / "ca").mkdir(parents=True)
    (tmp_path / "link").symlink_to(real, target_is_directory=True)
    cfg = Config(
        settings=Settings(
            db_path=tmp_path / "d", worktree_root=tmp_path / "w",
            tailscale_login="m@e.c", gh_config_dir=tmp_path / "link" / "gh",
        ),
        accounts=[AccountConfig(alias="a", provider="claude",
                                config_dir=tmp_path / "link" / "ca")],
        repos=[],
    )  # fmt: skip
    assert cfg.sandbox_deny_read() == [
        tmp_path / "link" / "ca", real / "ca",
        tmp_path / "link" / "gh", real / "gh",
    ]  # fmt: skip


# M3c final fixes: macOS APFS (and so the sandbox) is case-insensitive, the
# checks were not. Failure modes (written before the code):
# 13. `home_read_allow: [~/.SSH]` is honoured: it names ~/.ssh on disk but
#     differs from ".ssh" as a string, so no credential check matches;
# 14. an upper-cased $HOME (allow, repo or worktree_root) re-allows all of it;
# 15. `~/.Cargo` re-opens ~/.cargo/credentials; `~/.SB` re-opens the state
#     directory or an account dir;
# 16. `check_read_allow` (repo registration) and a reload miss the same forms;
# 17. on a case-sensitive volume a differently-cased path is a different
#     directory and must stay allowed (no false refusal on Linux).
# The volume's case-sensitivity is monkeypatched, so these run on Linux too.
from switchboard.runtimes import home_confine  # noqa: E402


@pytest.fixture
def insensitive(monkeypatch):
    monkeypatch.setattr(home_confine, "case_insensitive", lambda path: True)


@pytest.fixture
def sensitive(monkeypatch):
    monkeypatch.setattr(home_confine, "case_insensitive", lambda path: False)


@pytest.mark.parametrize("bad", ["ssh", "home", "cargo", "claude", "state"])
def test_case_variants_of_closed_paths_are_refused(tmp_path, home, insensitive, bad):
    path = {
        "ssh": Path("~/.SSH"),
        "home": Path(str(home).upper()),
        "cargo": Path("~/.Cargo"),
        "claude": Path("~/.CLAUDE"),
        "state": home / ".SB",
    }[bad]
    cfg = laptop(tmp_path, home, home_read_allow=[path])
    with pytest.raises(ValueError, match="home_read_allow"):
        home_confinement(cfg, home)


@pytest.mark.parametrize("where", ["worktree_root", "repo"])
def test_case_variants_of_run_paths_are_refused(tmp_path, home, insensitive, where):
    if where == "worktree_root":
        cfg = laptop(tmp_path, home, worktree_root=home / ".SSH" / "wt")
    else:
        cfg = laptop(tmp_path, home)
        cfg.repos.append(RepoConfig(alias="all", path=Path(str(home).upper())))
    with pytest.raises(ValueError, match=where):
        home_confinement(cfg, home)


def test_check_read_allow_folds_case(tmp_path, home, insensitive):
    cfg = laptop(tmp_path, home, gh_config_dir=home / ".sb" / "gh")
    assert "credential" in check_read_allow(cfg, home / ".SSH" / "x", home=home)
    assert "credential" in check_read_allow(cfg, home / ".CLAUDE", home=home)
    assert "$HOME" in check_read_allow(cfg, Path(str(home).upper()), home=home)
    assert "never read" in check_read_allow(cfg, home / ".SB" / "GH", home=home)
    assert check_read_allow(cfg, home / "Repos" / "OK", home=home) is None


def test_case_sensitive_volume_keeps_case_distinct_paths(tmp_path, home, sensitive):
    # A different directory on such a volume (not created: this host's own
    # volume may be case-insensitive).
    cfg = laptop(tmp_path, home, home_read_allow=[home / ".SSH"])
    assert home / ".SSH" in home_confinement(cfg, home).allow


def test_case_insensitivity_detection(monkeypatch, tmp_path):
    names = dict(getattr(home_confine.os, "pathconf_names", {}))
    names.pop("PC_CASE_SENSITIVE", None)
    monkeypatch.setattr(home_confine.os, "pathconf_names", names, raising=False)
    monkeypatch.setattr(home_confine.sys, "platform", "darwin")
    assert home_confine.case_insensitive(tmp_path) is True
    monkeypatch.setattr(home_confine.sys, "platform", "linux")
    assert home_confine.case_insensitive(tmp_path) is False
    names["PC_CASE_SENSITIVE"] = 999
    monkeypatch.setattr(home_confine.os, "pathconf", lambda p, n: 0)
    assert home_confine.case_insensitive(tmp_path / "missing" / "x") is True
    monkeypatch.setattr(home_confine.os, "pathconf", lambda p, n: 1)
    monkeypatch.setattr(home_confine.sys, "platform", "darwin")
    assert home_confine.case_insensitive(tmp_path) is False


# M3c final fixes: credential files inside default toolchain allows.
# Failure modes (written before the code):
# 18. a Node installed by nvm (mise, asdf) has a global npmrc at
#     <prefix>/etc/npmrc that may hold a registry token; the default `.nvm`
#     (`.local/share/mise`, `.asdf`) allow makes it readable;
# 19. the deny is a glob (one per Node version), and the allow checks compare
#     literal paths, so a repo or allow at <prefix>/etc slips through.
NPMRC = [
    ".nvm/versions/node/*/etc/npmrc",
    ".local/share/mise/installs/node/*/etc/npmrc",
    ".asdf/installs/nodejs/*/etc/npmrc",
]


@pytest.mark.parametrize("rel", NPMRC)
def test_node_global_npmrc_is_denied_inside_the_default_allow(tmp_path, home, rel):
    top = rel.split("/installs")[0].split("/versions")[0]
    (home / top).mkdir(parents=True)
    assert rel in DENY_INSIDE_ALLOW
    c = home_confinement(laptop(tmp_path, home), home)
    assert home / top in c.allow and home / rel in c.deny
    fs = sandbox_settings(SandboxConfig(), deny_read=c.deny, allow_read=c.allow)[
        "filesystem"
    ]
    assert str(home / rel) in fs["denyRead"]


@pytest.mark.parametrize("rel", NPMRC)
def test_an_allow_at_a_node_prefix_etc_is_refused(tmp_path, home, rel):
    etc = home / rel.replace("*", "v20.1.0").removesuffix("/npmrc")
    cfg = laptop(tmp_path, home, home_read_allow=[etc])
    with pytest.raises(ValueError, match="credential location"):
        home_confinement(cfg, home)
    bin_dir = etc.parent / "bin"
    ok = laptop(tmp_path, home, home_read_allow=[bin_dir])
    assert bin_dir in home_confinement(ok, home).allow
    assert "credential" in check_read_allow(cfg, etc / "npmrc", home=home)
