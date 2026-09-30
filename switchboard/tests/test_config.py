from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.config import (
    TELEGRAM_TOKEN_ENV,
    AccountConfig,
    Config,
    Settings,
    load_config,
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
    assert "pypi.org" in s.sandbox.network_allowed_domains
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
