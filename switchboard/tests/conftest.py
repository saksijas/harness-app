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


# 035: one world per worker. Under pytest-xdist (`uv run sb-test full`) every
# worker is its own process, but they share the operator's HOME (~/.switchboard,
# ~/.crew, ~/.codex, git's global config, caches) and one TMPDIR. Each worker
# (and a serial run, `master`) gets HOME, TMPDIR and the XDG dirs under its own
# fresh dir, removed at the end. The dir sits under /tmp, not the macOS
# per-user TMPDIR, so AF_UNIX socket paths made under it stay short. Git gets
# the global config CI writes (ci.yml), and nothing else from the operator's;
# uv keeps the real cache, so a test that spawns `uv` does not download again.
# pytest's own basetemp stays where it was (PYTEST_DEBUG_TEMPROOT).
WORLD_ENV = "SWITCHBOARD_TEST_WORLD"
WORKER_ENV = "SWITCHBOARD_TEST_WORKER"
_GITCONFIG = """[user]
\tname = ci
\temail = ci@example.invalid
[init]
\tdefaultBranch = main
"""
_saved_world: dict[str, str | None] = {}


def _worker_id(config: pytest.Config) -> str:
    return getattr(config, "workerinput", {}).get("workerid", "master")


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    import shutil
    import tempfile

    worker = _worker_id(config)
    root = "/tmp" if Path("/tmp").is_dir() else None
    try:
        world = Path(tempfile.mkdtemp(prefix=f"sbt-{worker}-", dir=root))
    except PermissionError:  # an agent sandbox that only allows its own TMPDIR
        # (an xdist worker's TMPDIR is its master's world: the master's own one)
        root = os.environ.get("PYTEST_DEBUG_TEMPROOT")
        world = Path(tempfile.mkdtemp(prefix=f"sbt-{worker}-", dir=root))
    home, tmp = world / "home", world / "tmp"
    tmp.mkdir()
    home.mkdir()
    (home / ".gitconfig").write_text(_GITCONFIG)
    real_home = os.environ.get("HOME") or str(Path.home())
    env = {
        "PYTEST_DEBUG_TEMPROOT": os.environ.get("PYTEST_DEBUG_TEMPROOT")
        or tempfile.gettempdir(),
        "UV_CACHE_DIR": os.environ.get("UV_CACHE_DIR")
        or str(Path(real_home) / ".cache" / "uv"),
        "HOME": str(home),
        "TMPDIR": str(tmp),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        WORLD_ENV: str(world),
        WORKER_ENV: worker,
    }
    for name, value in env.items():
        _saved_world.setdefault(name, os.environ.get(name))
        os.environ[name] = value
    tempfile.tempdir = None  # gettempdir() reads TMPDIR again
    config.add_cleanup(lambda: shutil.rmtree(world, ignore_errors=True))
    config.add_cleanup(_restore_world)


def _restore_world() -> None:
    import tempfile

    for name, value in _saved_world.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    _saved_world.clear()
    tempfile.tempdir = None


# end 035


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
