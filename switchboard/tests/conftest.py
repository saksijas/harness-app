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


# 077 F1: no test reaches the real gh, claude, codex or `security` (the
# Keychain). The pr_review seams (github.GH_RUNNER and make_runner, so
# configure_gh installs a failing runner; secrets._run; sessions._security)
# refuse everywhere. In the PR review tests (PROCESS_GUARDED) so does any
# process whose executable is one of those tools outside the test's temp dirs
# (a fake CLI under tmp_path still runs). A refusal raises RealToolCalled and
# fails the test at teardown even when the code under test swallowed it. Opt
# out with @pytest.mark.real_tools (or a `live` test).
GUARDED_TOOLS = frozenset({"gh", "claude", "codex", "security"})
SANDBOX_WRAPPERS = frozenset({"sandbox-exec", "bwrap"})
# Other suites predate the guard (tests/test_doctor.py runs the real
# `claude --version`); the process guard covers the PR reviewer's tests.
PROCESS_GUARDED = frozenset(
    {"test_account_cli.py", "test_cli.py", "test_slack_channel.py"}
)


def _process_guarded(path: Path) -> bool:
    return "pr_review" in str(path) or path.name in PROCESS_GUARDED


class RealToolCalled(RuntimeError):
    pass


class RealToolGuard:
    def __init__(self, allowed_roots: tuple[Path, ...]) -> None:
        self.allowed_roots = allowed_roots
        self.calls: list[str] = []

    def refuse(self, what: str) -> None:
        self.calls.append(what)
        raise RealToolCalled(
            f"a test reached the real {what}: replace the seam, or mark the "
            "test real_tools"
        )

    def _real(self, exe: str, env) -> str | None:
        import shutil

        name = Path(exe).name
        if name not in GUARDED_TOOLS:
            return None
        if "/" in exe:
            found = exe
        else:
            path = (env or {}).get("PATH") if env is not None else None
            found = shutil.which(exe, path=path or os.environ.get("PATH"))
            if found is None:
                return None  # nothing to run: it fails on its own
        real = Path(os.path.realpath(found))
        if any(real.is_relative_to(root) for root in self.allowed_roots):
            return None
        return name

    def check_argv(self, args, env) -> None:
        if isinstance(args, (str, bytes, os.PathLike)):
            argv = [os.fsdecode(args)]
        else:
            argv = [os.fsdecode(a) for a in args]
        if not argv:
            return
        candidates = [argv[0]]
        if Path(argv[0]).name in SANDBOX_WRAPPERS:
            candidates += argv[1:]
        for exe in candidates:
            name = self._real(exe, env)
            if name is not None:
                self.refuse(f"{name} ({exe})")

    def check(self) -> None:
        if self.calls:
            pytest.fail(
                "a test reached the real "
                + ", ".join(dict.fromkeys(self.calls))
                + " (077 F1 guard): replace the seam, or mark it real_tools",
                pytrace=False,
            )


@pytest.fixture(autouse=True)
def real_tool_guard(request: pytest.FixtureRequest, monkeypatch):
    import subprocess
    import tempfile

    if request.node.get_closest_marker("real_tools") or request.node.get_closest_marker(
        "live"
    ):
        yield None
        return
    from switchboard.pr_review import github, secrets, sessions

    roots = {Path(tempfile.gettempdir()), Path(__file__).resolve().parent}
    for env_name in (WORLD_ENV, "PYTEST_DEBUG_TEMPROOT"):
        if os.environ.get(env_name):
            roots.add(Path(os.environ[env_name]))
    roots |= {Path("/tmp"), Path("/private/tmp"), Path("/private/var/folders")}
    guard = RealToolGuard(tuple(Path(os.path.realpath(r)) for r in roots))

    def gh_runner(argv, stdin=None):
        guard.refuse("gh (pr_review.github.GH_RUNNER: " + " ".join(argv[:2]) + ")")

    monkeypatch.setattr(github, "GH_RUNNER", gh_runner)
    monkeypatch.setattr(github, "make_runner", lambda auth: gh_runner)
    monkeypatch.setattr(
        secrets, "_run", lambda argv: guard.refuse("security (secrets._run)")
    )
    monkeypatch.setattr(
        sessions,
        "_security",
        lambda argv, stdin=None: guard.refuse("security (sessions._security)"),
    )
    if _process_guarded(Path(str(request.node.path))):
        real_popen = subprocess.Popen

        class GuardedPopen(real_popen):  # type: ignore[misc, valid-type]
            def __init__(self, args, *a, **kw):
                guard.check_argv(args, kw.get("env"))
                super().__init__(args, *a, **kw)

        monkeypatch.setattr(subprocess, "Popen", GuardedPopen)
    yield guard
    guard.check()


# end 077 F1
