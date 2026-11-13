from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.config import (
    DEFAULT_DASHBOARD_DIR,
    GOOGLE_CLIENT_SECRET_ENV,
    SECRET_ENVS,
    TELEGRAM_TOKEN_ENV,
    VAPID_PRIVATE_KEY_ENV,
    AccountConfig,
    AuthConfig,
    Config,
    PushConfig,
    Settings,
    load_config,
    pop_secret,
    pop_telegram_token,
)


def write(d: Path, name: str, text: str) -> None:
    (d / name).write_text(text)


def test_load_config(tmp_path: Path) -> None:
    write(tmp_path, "switchboard.yaml", """
db_path: /var/lib/sb/sb.db
worktree_root: /var/lib/sb/worktrees
tailscale_login: me@example.com
max_concurrent_runs: 3
""")
    write(tmp_path, "accounts.yaml", """
accounts:
  - {alias: claude-a, provider: claude, config_dir: /home/sb/.claude-a}
""")
    write(tmp_path, "repos.yaml", """
repos:
  - alias: app
    path: /srv/app
    auto_allow_commands: ["uv run pytest"]
""")
    cfg = load_config(tmp_path)
    assert cfg.settings.max_concurrent_runs == 3
    assert cfg.settings.stall_minutes == 20
    assert cfg.settings.claude_model == "claude-opus-5-5"
    assert cfg.accounts[0].max_runs == 1
    assert cfg.repo("app").default_branch == "main"
    assert cfg.repo("app").auto_allow_commands == ["uv run pytest"]
    with pytest.raises(KeyError):
        cfg.repo("missing")


# M2 failure modes pinned by the tests below:
# 1. worker_user set without worker_cli -> agents would silently run as the
#    daemon user: must be a validation error.
# 2. orchestrator_account naming a codex or unknown account -> the orchestrator
#    would start with a wrong CLAUDE_CONFIG_DIR: validation error.
# 3. Telegram configured but orchestrator setting omitted -> orchestrator
#    should be on; explicitly false -> off.
# 4. web_base_url with a trailing slash -> links like https://box//q/...
# 5. The bot token left in os.environ -> inherited by every agent subprocess.
# 6. The example config drifting from the settings model -> deploy copy fails
#    to load.


def settings(**kw) -> Settings:
    return Settings(
        db_path=Path("/s/sb.db"), worktree_root=Path("/w"), tailscale_login="me", **kw
    )


def test_m2_defaults() -> None:
    s = settings()
    assert s.telegram_chat_id is None and s.orchestrator_on is False
    assert s.bind_socket is None and s.worker_user is None and s.worker_cli is None
    assert s.sandbox.enabled is True
    # M4S Task 4 (deliberate): no default Bash egress (S2); package hosts
    # are per repo now (egress.hosts). Was: "pypi.org" in the list.
    assert s.sandbox.network_allowed_domains == []
    # end M4S Task 4
    assert s.sandbox.excluded_commands == []
    assert s.orchestrator_model == "claude-opus-5-5"
    assert s.orchestrator_dir == Path("/w/_orchestrator")


def test_orchestrator_follows_telegram_unless_set() -> None:
    assert settings(telegram_chat_id=42).orchestrator_on is True
    assert (
        settings(telegram_chat_id=42, orchestrator_enabled=False).orchestrator_on
        is False
    )
    assert settings(orchestrator_enabled=True).orchestrator_on is True


def test_worker_user_needs_worker_cli() -> None:
    with pytest.raises(ValidationError, match="worker_cli is required"):
        settings(worker_user="sbworker")
    cli = Path("/usr/local/libexec/switchboard/worker-cli")
    assert settings(worker_user="sbworker", worker_cli=cli).worker_cli == cli


def test_orchestrator_account_must_be_a_claude_account() -> None:
    accounts = [
        AccountConfig(alias="claude-a", provider="claude", config_dir=Path("/a")),
        AccountConfig(alias="codex-a", provider="codex", config_dir=Path("/c")),
    ]
    with pytest.raises(ValidationError, match="not a claude account"):
        Config(
            settings=settings(orchestrator_account="codex-a"),
            accounts=accounts,
            repos=[],
        )
    cfg = Config(settings=settings(), accounts=accounts, repos=[])
    assert cfg.orchestrator_account_config().alias == "claude-a"
    with pytest.raises(KeyError):
        Config(
            settings=settings(), accounts=accounts[1:], repos=[]
        ).orchestrator_account_config()


def test_base_url_strips_trailing_slash() -> None:
    assert settings(web_base_url="https://box.ts.net/").base_url == "https://box.ts.net"


def test_pop_telegram_token_removes_it() -> None:
    env = {TELEGRAM_TOKEN_ENV: "123:abc", "HOME": "/h"}
    assert pop_telegram_token(env) == "123:abc"
    assert env == {"HOME": "/h"}
    assert pop_telegram_token({TELEGRAM_TOKEN_ENV: ""}) is None
    assert pop_telegram_token({}) is None


def test_example_config_loads() -> None:
    cfg = load_config(Path(__file__).parent.parent / "config.example")
    assert cfg.settings.worktree_root == Path("/srv/switchboard/worktrees")
    assert cfg.settings.bind_socket == Path("/run/switchboard/switchboard.sock")
    assert cfg.settings.worker_user == "sbworker"
    assert cfg.orchestrator_account_config().alias == "claude-a"
    # Access is Tailscale-only (user decision): the auth and push blocks are
    # kept in the example, commented out, and nothing requires them.
    assert cfg.settings.auth is None and cfg.settings.push is None


def test_example_auth_block_still_loads_when_uncommented(tmp_path: Path) -> None:
    # The unused auth model stays valid: a config that still has an auth block
    # (an older deploy, or the example's block uncommented) must keep loading.
    example = Path(__file__).parent.parent / "config.example"
    text = (example / "switchboard.yaml").read_text()
    lines = text.splitlines()
    start = lines.index("# auth:")
    block = ["auth:"]
    for line in lines[start + 1 :]:
        if not line.startswith("#   "):
            break
        block.append(line.removeprefix("#"))
    assert len(block) > 1, "the example keeps a commented auth block"
    for name in ("accounts.yaml", "repos.yaml"):
        write(tmp_path, name, (example / name).read_text())
    write(tmp_path, "switchboard.yaml", text + "\n".join(block) + "\n")
    auth = load_config(tmp_path).settings.auth
    assert auth is not None and auth.allowed_emails == ["you@example.com"]


# M2b failure modes pinned below:
# 1. An allowlist entry with different case or stray spaces ("Me@Example.com ")
#    never matches the email Google returns -> the operator is locked out.
# 2. An empty allowlist (or more than three entries) silently admits nobody
#    (or more people than the design allows).
# 3. A VAPID public key that is not a P-256 point is only noticed when every
#    push fails; a subject that is not mailto:/https: is rejected by push
#    services.
# 4. A new secret env var is not in SECRET_ENVS, so it is neither popped nor
#    blanked for agents.
# 5. The dashboard path depends on the cwd instead of the checkout.

VAPID_PUBLIC = (
    "BEd8CdNDfNIft_lI4BtUxS6JB96XQBkKIO4be4KVkyBqLwSrSx0MctXP93DVYbdNdVpan9SXE3N"
    "d_YupO_4tmdQ"
)


def test_auth_config_normalizes_and_bounds_the_allowlist() -> None:
    auth = AuthConfig(
        google_client_id="id.apps.googleusercontent.com",
        allowed_emails=[" Me@Example.com", "other@example.org"],
    )
    assert auth.allowed_emails == ["me@example.com", "other@example.org"]
    assert auth.allows("ME@example.COM") and not auth.allows("x@example.com")
    assert auth.session_days == 30
    for bad in ([], ["a@x.io", "b@x.io", "c@x.io", "d@x.io"], ["nope"],
                ["a@x.io", "A@x.io"], ["@x.io"], ["a@localhost"]):  # fmt: skip
        with pytest.raises(ValidationError):
            AuthConfig(google_client_id="id", allowed_emails=bad)
    with pytest.raises(ValidationError):
        AuthConfig(google_client_id="", allowed_emails=["a@x.io"])
    with pytest.raises(ValidationError):
        AuthConfig(google_client_id="id", allowed_emails=["a@x.io"], session_days=0)


def test_push_config_checks_key_and_subject() -> None:
    push = PushConfig(vapid_public_key=VAPID_PUBLIC, subject="mailto:me@example.com")
    assert push.vapid_public_key == VAPID_PUBLIC
    with pytest.raises(ValidationError, match="P-256"):
        PushConfig(vapid_public_key="AAAA", subject="mailto:me@example.com")
    with pytest.raises(ValidationError, match="base64url"):
        PushConfig(vapid_public_key="***", subject="mailto:me@example.com")
    with pytest.raises(ValidationError, match="mailto"):
        PushConfig(vapid_public_key=VAPID_PUBLIC, subject="me@example.com")


def test_m2b_settings_defaults() -> None:
    s = settings(web_base_url="https://box.ts.net/")
    assert s.auth is None and s.push is None
    assert s.redirect_uri == "https://box.ts.net/auth/callback"
    assert s.dashboard_path == DEFAULT_DASHBOARD_DIR
    assert Path(__file__).parent.parent / "web-ui" / "dist" == DEFAULT_DASHBOARD_DIR
    assert settings(dashboard_dir=Path("/d")).dashboard_path == Path("/d")


def test_every_secret_is_listed_and_popped() -> None:
    assert set(SECRET_ENVS) == {
        TELEGRAM_TOKEN_ENV, GOOGLE_CLIENT_SECRET_ENV, VAPID_PRIVATE_KEY_ENV
    }  # fmt: skip
    env = {GOOGLE_CLIENT_SECRET_ENV: "s3cret", "HOME": "/h"}
    assert pop_secret(env, GOOGLE_CLIENT_SECRET_ENV) == "s3cret"
    assert env == {"HOME": "/h"}
    assert pop_secret({VAPID_PRIVATE_KEY_ENV: ""}, VAPID_PRIVATE_KEY_ENV) is None


def test_server_mode_with_a_codex_account_needs_the_codex_wrapper(tmp_path) -> None:
    base = dict(
        db_path=tmp_path / "d",
        worktree_root=tmp_path / "w",
        tailscale_login="me@example.com",
        worker_user="sbworker",
        worker_cli=Path("/x/worker-cli"),
    )
    codex = AccountConfig(alias="cx", provider="codex", config_dir=tmp_path / "cx")
    with pytest.raises(ValidationError, match="codex_worker_cli"):
        Config(settings=Settings(**base), accounts=[codex], repos=[])
    with pytest.raises(ValidationError, match="codex_worker_user"):
        Config(
            settings=Settings(**base, codex_worker_cli=Path("/x/codex-worker-cli")),
            accounts=[codex],
            repos=[],
        )
    with pytest.raises(ValidationError, match="must differ"):
        Config(
            settings=Settings(
                **base, codex_worker_cli=Path("/x/c"), codex_worker_user="sbworker"
            ),
            accounts=[codex],
            repos=[],
        )
    ok = Config(
        settings=Settings(
            **base,
            codex_worker_cli=Path("/x/codex-worker-cli"),
            codex_worker_user="sbcodex",
        ),
        accounts=[codex],
        repos=[],
    )
    assert ok.codex_cli_prefix() == ["/x/codex-worker-cli"]
    claude_only = AccountConfig(alias="c", provider="claude", config_dir=tmp_path / "c")
    Config(settings=Settings(**base), accounts=[claude_only], repos=[])  # no error


def test_laptop_mode_codex_prefix(tmp_path) -> None:
    s = Settings(
        db_path=tmp_path / "d",
        worktree_root=tmp_path / "w",
        tailscale_login="me@example.com",
    )
    assert Config(settings=s, accounts=[], repos=[]).codex_cli_prefix() == ["codex"]
    s2 = s.model_copy(update={"codex_cli": Path("/opt/codex")})
    assert Config(settings=s2, accounts=[], repos=[]).codex_cli_prefix() == [
        "/opt/codex"
    ]


def test_plugin_dir_is_optional_and_must_be_absolute() -> None:
    assert settings().plugin_dir is None
    assert settings(plugin_dir="/srv/plugins").plugin_dir == Path("/srv/plugins")
    with pytest.raises(ValidationError, match="absolute"):
        settings(plugin_dir="relative/x")


# M3c Task 9
def test_repos_root_must_be_absolute_and_worker_group_is_optional() -> None:
    base = {"db_path": "/x/sb.db", "worktree_root": "/x/wt", "tailscale_login": "me@x"}
    s = Settings(**base)
    assert s.repos_root is None and s.worker_group is None
    assert Settings(**base, repos_root="/srv/switchboard/repos").repos_root == Path(
        "/srv/switchboard/repos"
    )
    with pytest.raises(ValidationError, match="repos_root"):
        Settings(**base, repos_root="repos")


def test_load_config_remembers_its_dir(tmp_path: Path) -> None:
    write(tmp_path, "switchboard.yaml", "db_path: /x/sb.db\nworktree_root: /x/wt\n"
          "tailscale_login: me@x\n")  # fmt: skip
    write(tmp_path, "accounts.yaml", "accounts: []\n")
    write(tmp_path, "repos.yaml", "repos: []\n")
    config = load_config(tmp_path)
    assert config.config_dir == tmp_path
    assert config.reload_repos() is False
    built = Config(settings=config.settings, accounts=[], repos=[])
    assert built.config_dir is None and built.reload_repos() is False


# M3c final fixes: a repo path must be absolute. Failure modes: a relative
# `path: repos/app` is resolved against whatever cwd the daemon (or a CLI)
# has, so worktrees, the confinement allow list and the repo guard name
# different directories; a `..` spelling slips past the path checks; the
# reload (`reload_repos`) takes what startup would refuse.
def test_repo_path_must_be_absolute_and_is_normalised() -> None:
    from switchboard.config import RepoConfig

    for bad in ("repos/app", "./app", "~/Repos/app", ""):
        with pytest.raises(ValidationError, match="absolute"):
            RepoConfig(alias="app", path=bad)
    repo = RepoConfig(alias="app", path="/srv/repos/x/../app/")
    assert repo.path == Path("/srv/repos/app")


def test_relative_repo_path_is_refused_at_startup_and_on_reload(
    tmp_path: Path,
) -> None:
    write(tmp_path, "switchboard.yaml", "db_path: /x/sb.db\nworktree_root: /x/wt\n"
          "tailscale_login: me@x\n")  # fmt: skip
    write(tmp_path, "accounts.yaml", "accounts: []\n")
    write(tmp_path, "repos.yaml", "repos:\n  - {alias: app, path: repos/app}\n")
    with pytest.raises(ValidationError, match="absolute"):
        load_config(tmp_path)
    write(tmp_path, "repos.yaml", "repos:\n  - {alias: app, path: /srv/app}\n")
    config = load_config(tmp_path)
    write(tmp_path, "repos.yaml", "repos:\n  - {alias: app, path: srv/app2}\n")
    assert config.reload_repos(force=True) is False
    assert [r.path for r in config.repos] == [Path("/srv/app")]


# M4S Task 3: github.com out of the default Bash egress (audit 1c/5b).
# Failure modes: (1) the SandboxConfig default still allows github.com, an
# upload-capable host any auto-allowed command can push or exfiltrate to;
# (2) an operator's explicit `network_allowed_domains: [github.com]` is
# dropped or refused (it is their choice, doctor WARNs in T14); (3) the
# runtime's sandbox settings still emit github.com; (4) the package-index
# hosts go too before T4's per-repo hosts exist; (5) the example config
# still lists github.com, so a deploy that copies it brings it back.
def test_m4s_default_sandbox_domains_exclude_github(tmp_path: Path) -> None:
    from switchboard.config import DEFAULT_SANDBOX_DOMAINS, SandboxConfig
    from switchboard.runtimes.sandbox import sandbox_settings

    assert "github.com" not in DEFAULT_SANDBOX_DOMAINS
    assert "github.com" not in SandboxConfig().network_allowed_domains
    assert "github.com" not in settings().sandbox.network_allowed_domains
    rendered = sandbox_settings(SandboxConfig())
    assert rendered is not None
    assert "github.com" not in rendered["network"]["allowedDomains"]
    # M4S Task 4 (deliberate): Task 4 empties the default (S2), as failure
    # mode (4) anticipated; the package hosts moved to per-repo egress.hosts.
    assert rendered["network"]["allowedDomains"] == []
    # end M4S Task 4
    example = load_config(Path(__file__).parent.parent / "config.example")
    assert "github.com" not in example.settings.sandbox.network_allowed_domains

    write(tmp_path, "switchboard.yaml", "db_path: /x/sb.db\nworktree_root: /x/wt\n"
          "tailscale_login: me@x\n"
          "sandbox:\n  network_allowed_domains: [github.com]\n")  # fmt: skip
    write(tmp_path, "accounts.yaml", "accounts: []\n")
    write(tmp_path, "repos.yaml", "repos: []\n")
    explicit = load_config(tmp_path).settings.sandbox
    assert explicit.network_allowed_domains == ["github.com"]
    assert sandbox_settings(explicit)["network"]["allowedDomains"] == ["github.com"]


# end M4S Task 3


# P3 Task 1 fix round 2
def test_eval_dir_must_be_absolute(tmp_path):
    from switchboard.config import Settings

    base = {
        "db_path": str(tmp_path / "sb.db"),
        "worktree_root": str(tmp_path / "wt"),
        "tailscale_login": "me@example.com",
    }
    assert Settings(**base).eval_dir is None
    assert Settings(**base, eval_dir=tmp_path / "e").eval_dir == tmp_path / "e"
    with pytest.raises(ValidationError, match="eval_dir must be an absolute path"):
        Settings(**base, eval_dir="relative/evals")


# end P3 Task 1 fix round 2


# P3 Task 3 fix round 1
def test_eval_port_range_never_overlaps_port_range(tmp_path):
    from switchboard.config import Settings

    base = {
        "db_path": str(tmp_path / "sb.db"),
        "worktree_root": str(tmp_path / "wt"),
        "tailscale_login": "me@example.com",
    }
    s = Settings(**base)
    (lo, hi), (elo, ehi) = s.port_range, s.eval_port_range
    assert hi < elo or ehi < lo
    with pytest.raises(ValidationError, match="overlaps port_range"):
        Settings(**base, port_range=(20000, 30500))
    with pytest.raises(ValidationError, match="overlaps port_range"):
        Settings(**base, eval_port_range=(29990, 30100))
    with pytest.raises(ValidationError, match="eval_port_range must lie within"):
        Settings(**base, eval_port_range=(40000, 40003))  # under one port_block
    assert Settings(**base, eval_port_range=(40000, 40009)).eval_port_range == (
        40000,
        40009,
    )


# end P3 Task 3 fix round 1


# P5a final
def test_improve_defaults_follow_2e_and_cap_scout() -> None:
    import pydantic
    import pytest as _pytest

    from switchboard.config import ImproveSettings

    s = ImproveSettings()
    assert s.ux_routes == [
        "/", "/tasks", "/chat", "/tasks/{task}", "/settings", "/settings/improve",
    ]  # fmt: skip
    assert s.repo is None  # the first configured repo, as the bucket list
    assert (s.scout_model, s.scout_effort) == ("claude-sonnet-5-5", "medium")
    with _pytest.raises(pydantic.ValidationError):
        ImproveSettings(scout_effort="max")


# end P5a final


# sandbox.allow_local_binding. Failure modes: (1) default off still emits
# the key, or emits it true; (2) on, the run's sandbox lacks
# network.allowLocalBinding; (3) on, it changes anything else (allowed
# domains, proxy port, fail-closed); (4) a non-bool slips through.
def test_sandbox_allow_local_binding(tmp_path: Path) -> None:
    from switchboard.config import SandboxConfig
    from switchboard.runtimes.sandbox import sandbox_settings

    off = sandbox_settings(SandboxConfig())
    assert off is not None and "allowLocalBinding" not in off["network"]
    on = sandbox_settings(
        SandboxConfig(allow_local_binding=True),
        allowed_domains=["pypi.org"],
        http_proxy_port=3128,
    )
    assert on is not None
    assert on["network"] == {
        "allowedDomains": ["pypi.org"],
        "httpProxyPort": 3128,
        "allowLocalBinding": True,
    }
    assert on["failIfUnavailable"] is True
    assert on["allowUnsandboxedCommands"] is False
    write(tmp_path, "switchboard.yaml", "db_path: /x/sb.db\nworktree_root: /x/wt\n"
          "tailscale_login: me@x\n"
          "sandbox:\n  allow_local_binding: maybe\n")  # fmt: skip
    write(tmp_path, "accounts.yaml", "accounts: []\n")
    write(tmp_path, "repos.yaml", "repos: []\n")
    with pytest.raises(ValidationError, match="allow_local_binding"):
        load_config(tmp_path)
        load_config(tmp_path)


# 030
def test_compose_context_handoff_percent() -> None:
    from switchboard.config import ComposeSettings

    assert ComposeSettings().context_handoff_percent == 60
    assert ComposeSettings(context_handoff_percent=0).context_handoff_percent == 0
    assert ComposeSettings(context_handoff_percent=95).context_handoff_percent == 95
    for bad in (96, -1):
        with pytest.raises(ValidationError):
            ComposeSettings(context_handoff_percent=bad)


# end 030


# usage-limit recovery Task 3
def test_compose_max_revives() -> None:
    from switchboard.config import ComposeSettings

    assert ComposeSettings().max_revives == 3
    assert ComposeSettings(max_revives=0).max_revives == 0
    assert ComposeSettings(max_revives=10).max_revives == 10
    for bad in (11, -1):
        with pytest.raises(ValidationError):
            ComposeSettings(max_revives=bad)


# end usage-limit recovery Task 3
