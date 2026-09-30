from pathlib import Path

import pytest

from switchboard.config import AccountConfig, Config, RepoConfig, Settings
from switchboard.core.service import Core
from switchboard.core.store import connect


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(
        settings=Settings(
            db_path=tmp_path / "sb.db",
            worktree_root=tmp_path / "worktrees",
            tailscale_login="me@example.com",
            max_concurrent_runs=2,
        ),
        accounts=[
            AccountConfig(
                alias="claude-a", provider="claude", config_dir=tmp_path / "ca"
            ),
            AccountConfig(
                alias="claude-b", provider="claude", config_dir=tmp_path / "cb"
            ),
        ],
        repos=[
            RepoConfig(
                alias="app",
                path=tmp_path / "repo",
                auto_allow_commands=["uv run pytest", "git status"],
            )
        ],
    )


@pytest.fixture
def core(tmp_path: Path) -> Core:
    return Core(connect(tmp_path / "db.sqlite"))
