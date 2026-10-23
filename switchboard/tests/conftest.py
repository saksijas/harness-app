# ruff: noqa: E402 (the git env guard runs before the imports)
# git env guard (t_20436f1534d6): a runner's git pin (a build run's GIT_DIR,
# GIT_COMMON_DIR, GIT_WORK_TREE, injected GIT_CONFIG_* pairs) would send
# every test's `git init`/`config`/`commit` in its tmp_path into the
# runner's repository. CI never sets them; drop them before any test module
# is imported or any fixture runs git. Once, here: a test's own
# monkeypatch.setenv("GIT_DIR", ...) still works.
import os

from switchboard.devtools.testsel import scrub_git_env

SCRUBBED_AT_START = tuple(sorted(set(os.environ) - set(scrub_git_env(os.environ))))
for _name in SCRUBBED_AT_START:
    del os.environ[_name]
# end git env guard (t_20436f1534d6)

from pathlib import Path
from types import SimpleNamespace

import pytest

from switchboard.config import AccountConfig, Config, RepoConfig, Settings
from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(
        settings=Settings(
            db_path=tmp_path / "sb.db",
            worktree_root=tmp_path / "worktrees",
            tailscale_login="me@example.com",
            max_concurrent_runs=2,
            # Never the checkout's web-ui/dist: a local dashboard build must
            # not change what `/` serves in tests.
            dashboard_dir=tmp_path / "no-dashboard",
            # Pair Task 14: these unit tests drive `failed(..., "crash")` to
            # reach the failure question; the automatic retry has its own
            # tests (test_recovery, e2e/test_deliver_noise).
            auto_retry_crash=False,
            yolo=False,  # Pair Task 20: these tests pin the asks
            full_access=False,  # fullaccess: these tests pin the floor
            skip_permissions=False,  # skip permissions: and the guarded path
            account_fallback=False,  # fullaccess accounts: the strict waits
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


@pytest.fixture
def harness(tmp_path: Path, config: Config) -> SimpleNamespace:
    """A real Core + RunManager over a git repo, with FakeRuntime as the worker."""
    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    return SimpleNamespace(core=core, manager=manager, fake=fake)


# M4b controller fix: `workflow.intake.SOURCES` is process-global and app
# `build()` registers sources (Linear, stack review) that only the lifespan
# shutdown removes. A test that builds the app without shutting it down
# leaked a source into later tests (order-dependent failures in
# test_intake). Restore the registry after every test.
@pytest.fixture(autouse=True)
def _restore_intake_sources():
    from switchboard.workflow import intake

    saved = dict(intake.SOURCES)
    yield
    intake.SOURCES.clear()
    intake.SOURCES.update(saved)


# end M4b controller fix
