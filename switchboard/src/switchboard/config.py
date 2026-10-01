from collections.abc import MutableMapping
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from pydantic import BaseModel, Field, model_validator

TELEGRAM_TOKEN_ENV = "SWITCHBOARD_TELEGRAM_TOKEN"

DEFAULT_SANDBOX_DOMAINS = (
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    "github.com",
)


class AccountConfig(BaseModel):
    alias: str
    provider: Literal["claude", "codex"]
    config_dir: Path
    max_runs: int = 1


class RepoConfig(BaseModel):
    alias: str
    path: Path
    default_branch: str = "main"
    linear_team: str | None = None
    auto_allow_commands: list[str] = Field(default_factory=list)


class SandboxConfig(BaseModel):
    """Claude Code bash sandbox for agent sessions (workers and orchestrator)."""

    enabled: bool = True
    network_allowed_domains: list[str] = Field(
        default_factory=lambda: list(DEFAULT_SANDBOX_DOMAINS)
    )
    # Commands that run outside the sandbox (still behind can_use_tool).
    excluded_commands: list[str] = Field(default_factory=list)


class Settings(BaseModel):
    db_path: Path
    worktree_root: Path
    tailscale_login: str
    max_concurrent_runs: int = 2
    stall_minutes: int = 20
    claude_model: str = "claude-opus-5-5"
    bind_host: str = "127.0.0.1"
    bind_port: int = 8700
    # When set, the app serves only on this owner-only Unix socket and
    # bind_host/bind_port are ignored.
    bind_socket: Path | None = None
    web_base_url: str = "http://localhost:8700"
    telegram_chat_id: int | None = None
    orchestrator_enabled: bool | None = None
    orchestrator_model: str = "claude-opus-5-5"
    orchestrator_account: str | None = None
    worker_user: str | None = None
    worker_cli: Path | None = None
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)

    @model_validator(mode="after")
    def _worker_cli_with_worker_user(self) -> Self:
        if self.worker_user and self.worker_cli is None:
            raise ValueError("worker_cli is required when worker_user is set")
        return self

    @property
    def orchestrator_on(self) -> bool:
        """An explicit setting wins; by default the orchestrator runs with Telegram."""
        if self.orchestrator_enabled is None:
            return self.telegram_chat_id is not None
        return self.orchestrator_enabled

    @property
    def orchestrator_dir(self) -> Path:
        """The orchestrator session's cwd: empty, and reachable by worker_user."""
        return self.worktree_root / "_orchestrator"

    @property
    def base_url(self) -> str:
        return self.web_base_url.rstrip("/")


class Config(BaseModel):
    settings: Settings
    accounts: list[AccountConfig]
    repos: list[RepoConfig]

    @model_validator(mode="after")
    def _orchestrator_account_is_claude(self) -> Self:
        alias = self.settings.orchestrator_account
        if alias is not None and not any(
            a.alias == alias and a.provider == "claude" for a in self.accounts
        ):
            raise ValueError(f"orchestrator_account {alias!r} is not a claude account")
        return self

    def repo(self, alias: str) -> RepoConfig:
        for repo in self.repos:
            if repo.alias == alias:
                return repo
        raise KeyError(alias)

    def orchestrator_account_config(self) -> AccountConfig:
        """The configured orchestrator account, else the first claude account."""
        alias = self.settings.orchestrator_account
        for account in self.accounts:
            if account.provider == "claude" and alias in (None, account.alias):
                return account
        raise KeyError("no claude account configured for the orchestrator")


def pop_telegram_token(environ: MutableMapping[str, str]) -> str | None:
    """Take the bot token out of the environment so no child process inherits it."""
    return environ.pop(TELEGRAM_TOKEN_ENV, None) or None


def _read(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text()) or {}


def load_config(config_dir: Path) -> Config:
    return Config(
        settings=Settings(**_read(config_dir / "switchboard.yaml")),
        accounts=_read(config_dir / "accounts.yaml").get("accounts", []),
        repos=_read(config_dir / "repos.yaml").get("repos", []),
    )
