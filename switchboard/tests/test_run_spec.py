from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.config import AccountConfig, Config, Settings
from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo


def test_run_spec_positional_compat_and_new_defaults() -> None:
    spec = RunSpec("r1", Path("/w"), Path("/c"), "m", None, ())
    assert spec.runtime == "claude" and spec.effort is None
    assert spec.instructions == "" and spec.skills == () and spec.plugins == ()
    assert spec.capability == "build"


def test_default_model_is_per_runtime(config: Config) -> None:
    s = config.settings.model_copy(
        update={"claude_model": "claude-x", "codex_model": "gpt-codex-y"}
    )
    assert s.default_model("claude") == "claude-x"
    assert s.default_model("codex") == "gpt-codex-y"
    assert s.default_model("other") is None
    assert config.settings.default_model("codex") is None  # unset: runtime default


def test_blank_codex_model_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        Settings(
            db_path=tmp_path / "d",
            worktree_root=tmp_path / "w",
            tailscale_login="me@example.com",
            codex_model="",
        )


async def test_spec_model_follows_the_runs_runtime(
    tmp_path: Path, config: Config
) -> None:
    make_repo(config.repos[0].path)
    config.settings.claude_model = "claude-x"
    config.settings.codex_model = "gpt-codex-y"
    config.accounts.append(
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "x")
    )
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    manager = RunManager(
        core, config, {"claude": FakeRuntime(), "codex": FakeRuntime()}
    )
    task = core.create_task("t", "app", runtime="codex")
    codex_run = core.create_run(task.id, "codex", "build", "codex-a", "/w", "b")
    claude_run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    spec = manager._spec(codex_run)
    assert (spec.runtime, spec.model, spec.config_dir) == (
        "codex",
        "gpt-codex-y",
        tmp_path / "x",
    )
    assert manager._spec(claude_run).model == "claude-x"
    assert manager._spec(claude_run).runtime == "claude"
