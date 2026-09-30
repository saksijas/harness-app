"""INFRA-536: a deployed runtime's command that races a runtime activation
is carried across it by ``cli._reexec_before_activation_window``, which
runs first in ``main()``, before argparse, stdin or any other I/O.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator import cli

T0 = datetime(2026, 9, 24, 21, 45, 42, tzinfo=UTC)


class _Execed(Exception):
    """Raised by a fake ``os.execv``: a real exec never returns."""

    def __init__(self, path: str, argv: list[str]) -> None:
        super().__init__(path)
        self.path = path
        self.argv = argv


class _Clock:
    """An injected ``now``/``sleep`` pair: sleeping advances ``now``."""

    def __init__(self) -> None:
        self.at = T0
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self.at

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.at += timedelta(seconds=seconds)


def _runtime(root: Path, shipped: list[int]) -> Path:
    migrations = root / "src" / "hermes_orchestrator" / "migrations"
    migrations.mkdir(parents=True)
    for version in shipped:
        (migrations / f"{version:04d}_x.sql").write_text("BEGIN IMMEDIATE; COMMIT;")
    return root


def _make_state_dir(
    tmp_path: Path,
    *,
    active_shipped: list[int],
    applied: list[int],
    intended_at: datetime | None = None,
    install_launcher: bool = False,
) -> tuple[Path, Path]:
    """A deployed state dir: ``runtimes/ACTIVE`` naming a runtime shipping
    ``active_shipped``, and a ``state.db`` holding only the two tables the
    read-only probe reads. ``intended_at`` journals an applier row in
    ``intended`` (in progress) at that time.
    """

    state_dir = tmp_path / "deployed"
    state_dir.mkdir()
    with sqlite3.connect(state_dir / "state.db") as connection:
        connection.execute(
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, "
            "applied_at TEXT)"
        )
        connection.executemany(
            "INSERT INTO schema_migrations VALUES (?, 'x')",
            [(version,) for version in applied],
        )
        connection.execute(
            "CREATE TABLE activation_applies (apply_id TEXT PRIMARY KEY, "
            "state TEXT, updated_at TEXT)"
        )
        # A queued post-merge intent is never an applier in progress.
        connection.execute(
            "INSERT INTO activation_applies VALUES ('activate:abc', 'intended', ?)",
            (T0.isoformat(),),
        )
        if intended_at is not None:
            connection.execute(
                "INSERT INTO activation_applies VALUES ('apply-1', 'intended', ?)",
                (intended_at.isoformat(),),
            )
    active_runtime = _runtime(state_dir / "runtimes" / "active_runtime", active_shipped)
    (state_dir / "runtimes" / "ACTIVE").write_text(str(active_runtime))
    if install_launcher:
        launcher = state_dir / "bin" / "hermes-orchestrator"
        launcher.parent.mkdir()
        launcher.write_text("#!/bin/sh\nexit 0\n")
        launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    return state_dir, active_runtime


def _run_as(monkeypatch, runtime: Path) -> None:
    """Make ``cli`` believe its code (and own migrations) live in ``runtime``."""

    monkeypatch.setattr(
        cli, "__file__", str(runtime / "src" / "hermes_orchestrator" / "cli.py")
    )


def _old_runtime(monkeypatch, state_dir: Path, shipped: list[int]) -> Path:
    runtime = _runtime(state_dir / "runtimes" / "old_runtime", shipped)
    _run_as(monkeypatch, runtime)
    return runtime


def _argv(monkeypatch, state_dir: Path, *rest: str) -> None:
    monkeypatch.setattr(
        cli.sys, "argv", ["hermes-orchestrator", "--state-dir", str(state_dir), *rest]
    )


@pytest.fixture
def execs(monkeypatch):
    calls: list[tuple[str, list[str]]] = []

    def fake_execv(path: str, argv: list[str]) -> None:
        calls.append((path, argv))
        raise _Execed(path, argv)

    monkeypatch.setattr(cli.os, "execv", fake_execv)
    yield calls
    os.environ.pop(cli._ACTIVATION_REEXEC_GUARD_ENV, None)


def test_guard_env_var_is_popped_not_merely_read(monkeypatch, execs):
    monkeypatch.setenv(cli._ACTIVATION_REEXEC_GUARD_ENV, "1")
    monkeypatch.setattr(cli.sys, "argv", ["hermes-orchestrator", "queue-list"])

    cli._reexec_before_activation_window(None)

    assert execs == []
    assert cli._ACTIVATION_REEXEC_GUARD_ENV not in os.environ


def test_exempt_command_is_never_redirected(tmp_path, monkeypatch, execs):
    state_dir, _ = _make_state_dir(tmp_path, active_shipped=[1, 2], applied=[1, 2])
    _old_runtime(monkeypatch, state_dir, [1])
    _argv(monkeypatch, state_dir, "runtime-activate")

    cli._reexec_before_activation_window(None)

    assert execs == []


def test_no_live_state_dir_is_a_silent_no_op(tmp_path, monkeypatch, execs):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    _argv(monkeypatch, scratch, "queue-list")

    cli._reexec_before_activation_window(None)

    assert execs == []


def test_worktree_code_is_never_redirected(tmp_path, monkeypatch, execs):
    """Critique 5: code outside ``<state_dir>/runtimes/`` keeps the
    existing ``Candidate code cannot open deployed state`` refusal."""

    state_dir, _ = _make_state_dir(
        tmp_path, active_shipped=[1, 2], applied=[1, 2], install_launcher=True
    )
    _run_as(monkeypatch, _runtime(tmp_path / "worktree", [1]))
    _argv(monkeypatch, state_dir, "queue-list")
    clock = _Clock()

    cli._reexec_before_activation_window(None, sleep=clock.sleep, now=clock.now)

    assert execs == [] and clock.sleeps == []


@pytest.mark.parametrize("rest", [("--help",), ("-h",), ("queue-list",)])
def test_new_artifact_help_proof_is_never_redirected(
    tmp_path, monkeypatch, execs, rest
):
    """Critique 1: ``_warm_artifact`` runs ``--help`` from the new artifact
    before ACTIVE flips. Its own migrations cover the live schema (and a
    bare ``--help`` has no subcommand): neither wait nor exec."""

    state_dir, _ = _make_state_dir(
        tmp_path,
        active_shipped=[1, 2],
        applied=[1, 2, 3],
        intended_at=T0,
        install_launcher=True,
    )
    _run_as(monkeypatch, _runtime(state_dir / "runtimes" / "new_artifact", [1, 2, 3]))
    _argv(monkeypatch, state_dir, *rest)
    clock = _Clock()

    cli._reexec_before_activation_window(None, sleep=clock.sleep, now=clock.now)

    assert execs == [] and clock.sleeps == []


def test_already_running_the_settled_runtime_is_a_no_op(tmp_path, monkeypatch, execs):
    state_dir, active_runtime = _make_state_dir(
        tmp_path, active_shipped=[1, 2], applied=[1, 2]
    )
    _run_as(monkeypatch, active_runtime)
    _argv(monkeypatch, state_dir, "queue-list")

    cli._reexec_before_activation_window(None)

    assert execs == []


def test_settled_execs_through_the_installed_launcher(tmp_path, monkeypatch, execs):
    state_dir, _ = _make_state_dir(
        tmp_path, active_shipped=[1, 2], applied=[1, 2], install_launcher=True
    )
    _old_runtime(monkeypatch, state_dir, [1])
    _argv(monkeypatch, state_dir, "queue-list", "--json")

    with pytest.raises(_Execed):
        cli._reexec_before_activation_window(None)

    launcher = str(state_dir / "bin" / "hermes-orchestrator")
    assert execs == [
        (launcher, [launcher, "--state-dir", str(state_dir), "queue-list", "--json"])
    ]
    assert os.environ[cli._ACTIVATION_REEXEC_GUARD_ENV] == "1"


def test_settled_falls_back_to_uv_run_without_a_launcher(tmp_path, monkeypatch, execs):
    state_dir, active_runtime = _make_state_dir(
        tmp_path, active_shipped=[1, 2], applied=[1, 2]
    )
    (active_runtime / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    _old_runtime(monkeypatch, state_dir, [1])
    _argv(monkeypatch, state_dir, "queue-list")
    uv_binary = tmp_path / "uv"
    uv_binary.write_text("#!/bin/sh\n")
    monkeypatch.setattr(cli.shutil, "which", lambda _name: str(uv_binary))

    with pytest.raises(_Execed):
        cli._reexec_before_activation_window(None)

    assert execs == [
        (
            str(uv_binary),
            [
                str(uv_binary),
                "run",
                "--project",
                str(active_runtime),
                "hermes-orchestrator",
                "--state-dir",
                str(state_dir),
                "queue-list",
            ],
        )
    ]


def test_activation_window_then_flip_execs(tmp_path, monkeypatch, execs):
    """The issue's acceptance scenario: N+1 applied while ACTIVE still
    names N and an applier is in progress; ACTIVE then flips to a runtime
    covering N+1, and the command execs through it with no human action."""

    state_dir, _ = _make_state_dir(
        tmp_path,
        active_shipped=[1, 2],
        applied=[1, 2, 3],
        intended_at=T0,
        install_launcher=True,
    )
    _old_runtime(monkeypatch, state_dir, [1, 2])
    _argv(monkeypatch, state_dir, "packet-fetch")
    new_runtime = _runtime(state_dir / "runtimes" / "new_runtime", [1, 2, 3])
    clock = _Clock()

    def flip_on_first_sleep(seconds: float) -> None:
        if not clock.sleeps:
            (state_dir / "runtimes" / "ACTIVE").write_text(str(new_runtime))
        clock.sleep(seconds)

    with pytest.raises(_Execed):
        cli._reexec_before_activation_window(
            None, sleep=flip_on_first_sleep, now=clock.now
        )

    assert clock.sleeps == [cli._ACTIVATION_WAIT_POLL_SECONDS]
    launcher = str(state_dir / "bin" / "hermes-orchestrator")
    assert execs == [
        (launcher, [launcher, "--state-dir", str(state_dir), "packet-fetch"])
    ]


def test_retry_after_failed_attempt_waits_on_the_new_intent(
    tmp_path, monkeypatch, execs
):
    """Critique 2: an earlier failed attempt does not stop the wait while
    a new applier's ``intended`` row is fresh; the bound still holds."""

    state_dir, _ = _make_state_dir(
        tmp_path, active_shipped=[1, 2], applied=[1, 2, 3], intended_at=T0
    )
    with sqlite3.connect(state_dir / "state.db") as connection:
        connection.execute(
            "INSERT INTO activation_applies VALUES ('apply-0', 'refused', ?)",
            (T0.isoformat(),),
        )
    _old_runtime(monkeypatch, state_dir, [1, 2])
    _argv(monkeypatch, state_dir, "packet-fetch")
    clock = _Clock()

    cli._reexec_before_activation_window(
        None, wait_seconds=5, sleep=clock.sleep, now=clock.now
    )

    assert execs == []
    assert sum(clock.sleeps) == 5


@pytest.mark.parametrize(
    "intended_at",
    [None, T0 - timedelta(seconds=cli._ACTIVATION_INTENT_FRESH_SECONDS + 1)],
    ids=["no-applier", "killed-applier"],
)
def test_no_fresh_applier_refuses_without_waiting(
    tmp_path, monkeypatch, execs, intended_at
):
    """Critique 2/3: with no applier in progress (none journaled, or a
    killed one's stale ``intended`` row), fall through at once."""

    state_dir, _ = _make_state_dir(
        tmp_path, active_shipped=[1, 2], applied=[1, 2, 3], intended_at=intended_at
    )
    _old_runtime(monkeypatch, state_dir, [1, 2])
    _argv(monkeypatch, state_dir, "packet-fetch")
    clock = _Clock()

    cli._reexec_before_activation_window(None, sleep=clock.sleep, now=clock.now)

    assert execs == [] and clock.sleeps == []


@pytest.mark.parametrize("active", ["dangling", "no-migrations"])
def test_unresolvable_active_does_not_wait(tmp_path, monkeypatch, execs, active):
    """Critique 3: an ACTIVE that names nothing, or a runtime with no
    migrations dir, is not an activation in progress."""

    state_dir, _ = _make_state_dir(
        tmp_path, active_shipped=[1, 2], applied=[1, 2, 3], intended_at=T0
    )
    target = tmp_path / "gone"
    if active == "no-migrations":
        target.mkdir()
    (state_dir / "runtimes" / "ACTIVE").write_text(str(target))
    _old_runtime(monkeypatch, state_dir, [1, 2])
    _argv(monkeypatch, state_dir, "host-pressure")
    clock = _Clock()

    cli._reexec_before_activation_window(
        None, wait_seconds=5, sleep=clock.sleep, now=clock.now
    )

    assert execs == [] and clock.sleeps == []


def test_wait_bounds_by_command_kind(tmp_path, monkeypatch, execs):
    """Critique 4/7: hooks wait 20s (inside the 30s hook budget), other
    commands 60s, measured on an injected clock."""

    state_dir, _ = _make_state_dir(
        tmp_path, active_shipped=[1, 2], applied=[1, 2, 3], intended_at=T0
    )
    _old_runtime(monkeypatch, state_dir, [1, 2])

    def waited(command: str) -> float:
        _argv(monkeypatch, state_dir, command)
        clock = _Clock()
        cli._reexec_before_activation_window(None, sleep=clock.sleep, now=clock.now)
        return sum(clock.sleeps)

    assert waited("stop-callback") == cli._ACTIVATION_WAIT_HOOK_SECONDS == 20.0
    assert waited("queue-list") == cli._ACTIVATION_WAIT_DEFAULT_SECONDS == 60.0
    assert execs == []


def test_main_execs_before_any_stdin_read_or_durable_write(
    tmp_path, monkeypatch, execs
):
    """A real ``cli.main(None)`` for a hook subcommand execs before its
    stdin payload is read and before any write to ``state.db``."""

    state_dir, _ = _make_state_dir(
        tmp_path, active_shipped=[1, 2], applied=[1, 2], install_launcher=True
    )
    _old_runtime(monkeypatch, state_dir, [1])
    _argv(monkeypatch, state_dir, "stop-callback")

    class _GuardedStdin:
        was_read = False

        def read(self) -> str:
            self.was_read = True
            return '{"probe": "payload"}'

        def isatty(self) -> bool:
            return False

    fake_stdin = _GuardedStdin()
    monkeypatch.setattr(cli.sys, "stdin", fake_stdin)

    def snapshot() -> list[str]:
        with sqlite3.connect(state_dir / "state.db") as connection:
            return list(connection.iterdump())

    before = snapshot()
    with pytest.raises(_Execed):
        cli.main(None)

    assert execs and fake_stdin.was_read is False
    assert snapshot() == before
