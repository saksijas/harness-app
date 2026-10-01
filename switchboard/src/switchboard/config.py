from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field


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


class Settings(BaseModel):
    db_path: Path
    worktree_root: Path
    tailscale_login: str
    max_concurrent_runs: int = 2
    stall_minutes: int = 20
    claude_model: str = "claude-opus-5-5"
    bind_host: str = "127.0.0.1"
    bind_port: int = 8700


class Config(BaseModel):
    settings: Settings
    accounts: list[AccountConfig]
    repos: list[RepoConfig]

    def repo(self, alias: str) -> RepoConfig:
        for repo in self.repos:
            if repo.alias == alias:
                return repo
        raise KeyError(alias)


def _read(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text()) or {}


def load_config(config_dir: Path) -> Config:
    return Config(
        settings=Settings(**_read(config_dir / "switchboard.yaml")),
        accounts=_read(config_dir / "accounts.yaml").get("accounts", []),
        repos=_read(config_dir / "repos.yaml").get("repos", []),
    )
