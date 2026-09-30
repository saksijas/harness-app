"""INFRA-613: the apply health probe follows measured startup time.

Every test drives the real ``ActivationApplier.apply`` against a tmp
state database. The restarted daemon is a fake: the kickstart and the
injected ``sleep`` stand in for launchd and wall time, so a 120 s
startup takes no real time and nothing calls ``launchctl``.
"""

from __future__ import annotations

import fcntl
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_orchestrator import activation as activation_module
from hermes_orchestrator import cli
from hermes_orchestrator.activation import (
    APPLY_VERIFY_CAP_SECONDS,
    APPLY_VERIFY_FLOOR_SECONDS,
    APPLY_VERIFY_MARGIN_SECONDS,
    ActivationApplier,
    RuntimeActivator,
    daemon_lock_held,
    launchd_exit_probe,
    startup_p95,
    verify_timeout_for,
)
from hermes_orchestrator.config import PolicyConfig, load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.runtime import DaemonAlreadyRunning, _DaemonLock
from tests.test_config import _write_minimal_config

OLD_PID = 111
NEW_PID = 4242


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def activator(database: Database) -> RuntimeActivator:
    return RuntimeActivator(database, events=EventStore(database))


def _git(checkout: Path, *args: str) -> None:
    subprocess.run(
        ("git", "-C", str(checkout), *args),
        check=True,
        capture_output=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
            "HOME": str(checkout),
        },
    )


def _checkout(database: Database, tmp_path: Path, name: str) -> Path:
    checkout = tmp_path / name
    migrations = checkout / "src" / "hermes_orchestrator" / "migrations"
    migrations.mkdir(parents=True)
    for version in (1, database.schema_version()):
        (migrations / f"{version:04d}_x.sql").write_text("-- x\n")
    (checkout / "pyproject.toml").write_text(f"[project]\nname='{name}'\n")
    _git(checkout, "init", "-q")
    _git(checkout, "add", "-A")
    _git(checkout, "commit", "-qm", "init")
    return checkout


def _seed_startups(database: Database, seconds: list[float]) -> None:
    """History: one ``reconciliation.started`` -> ``daemon.started`` per value."""

    events = EventStore(database)
    stamp = datetime.now(UTC) - timedelta(days=2)
    with database.transaction() as connection:
        for value in seconds:
            for event_type, at in (
                ("reconciliation.started", stamp),
                ("daemon.started", stamp + timedelta(seconds=value)),
            ):
                events.append(
                    connection,
                    EventInput(
                        event_type=event_type,
                        aggregate_type="seed",
                        aggregate_id="seed",
                        payload={"pid": 1, "activation_generation": -1},
                        occurred_at=at.isoformat(),
                    ),
                )
            stamp += timedelta(hours=1)


class FakeClock:
    """Simulated wall time the applier's poll loop sleeps on."""

    def __init__(self) -> None:
        self.elapsed = 0.0
        self.hooks: list[Callable[[float], None]] = []

    def sleep(self, seconds: float) -> None:
        self.elapsed += seconds
        for hook in self.hooks:
            hook(self.elapsed)


@dataclass
class Launchd:
    """A fake ``launchctl print`` view of the daemon job."""

    running: bool = True
    last_exit_code: int | None = None
    runs: int | None = 1


class DaemonLock:
    """A real ``daemon.lock`` flock, held the way a daemon process holds it.

    flock is per open file description, so a holder opened here conflicts
    with the probe's own attempt in this same process.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        path.touch()
        self._handle: object | None = None

    def hold(self) -> None:
        handle = self.path.open("rb")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self._handle = handle

    def release(self) -> None:
        handle = self._handle
        if handle is not None:
            handle.close()  # type: ignore[attr-defined]
            self._handle = None

    def held(self) -> bool:
        return daemon_lock_held(self.path)


def _prior(
    activator: RuntimeActivator, database: Database, tmp_path: Path
) -> Path:
    """An active prior generation whose daemon (OLD_PID) proved itself."""

    checkout = _checkout(database, tmp_path, "co-prior")
    activator.activate(checkout_root=checkout, binary_path=Path("/bin/prior"))
    activator.confirm_startup(
        checkout_root=checkout,
        binary_path=Path("/bin/prior"),
        pid=OLD_PID,
        bootstrap=False,
    )
    return checkout


# -- the timeout arithmetic --------------------------------------------------


def test_p95_is_nearest_rank_over_the_samples() -> None:
    assert startup_p95([]) is None
    assert startup_p95([42.0]) == 42.0
    # 20 samples: rank ceil(0.95 * 20) = 19 -> the 19th smallest.
    assert startup_p95([float(n) for n in range(1, 21)]) == 19.0
    # 10 samples: rank ceil(9.5) = 10 -> the maximum.
    assert startup_p95([float(n) for n in range(10, 0, -1)]) == 10.0


def test_no_history_waits_exactly_the_floor() -> None:
    timeout = verify_timeout_for([])
    assert timeout.seconds == APPLY_VERIFY_FLOOR_SECONDS == 300.0
    assert "no measured startups" in timeout.basis


def test_fast_history_never_goes_below_the_floor() -> None:
    timeout = verify_timeout_for([30.0, 45.0, 60.0], floor_seconds=300.0)
    assert timeout.seconds == 300.0
    assert timeout.basis.startswith("floor 300s")


def test_slow_history_is_p95_plus_margin() -> None:
    timeout = verify_timeout_for([100.0] * 18 + [400.0, 900.0])
    assert timeout.seconds == 400.0 + APPLY_VERIFY_MARGIN_SECONDS
    assert "startup p95 400s over 20 starts" in timeout.basis
    assert "cap 3600s" in timeout.basis


def test_the_derived_timeout_is_capped_and_says_so() -> None:
    timeout = verify_timeout_for([5000.0] * 20)
    assert timeout.seconds == APPLY_VERIFY_CAP_SECONDS == 3600.0
    assert timeout.basis.startswith("cap 3600s (startup p95 5000s")


def test_a_stale_kickstart_days_before_its_start_never_stretches_the_timeout(
    database: Database, activator: RuntimeActivator
) -> None:
    """A kickstart that failed (or a laptop asleep) pairs with a start
    days later; that is no startup, so it is dropped, never the p95."""

    _seed_startups(database, [40.0] * 18)
    events = EventStore(database)
    base = datetime.now(UTC) - timedelta(days=1)
    with database.transaction() as connection:
        for index in range(2):
            kicked = base + timedelta(hours=index)
            for event_type, at in (
                ("activation.kickstarted", kicked),
                ("daemon.started", kicked + timedelta(days=3)),
            ):
                events.append(
                    connection,
                    EventInput(
                        event_type=event_type,
                        aggregate_type="seed",
                        aggregate_id="seed",
                        payload={},
                        occurred_at=at.isoformat(),
                    ),
                )
    assert activator.startup_durations() == (40.0,) * 18
    applier = ActivationApplier(activator, database, kickstart=lambda: None)
    timeout = applier.verify_timeout()
    assert timeout.seconds <= APPLY_VERIFY_CAP_SECONDS
    assert timeout.seconds == 300.0


def test_measured_startups_pair_each_start_with_its_reconciliation(
    database: Database, activator: RuntimeActivator
) -> None:
    assert activator.startup_durations() == ()
    _seed_startups(database, [29.0, 108.0, 64.5])
    # An orphan reconciliation (a pass killed before daemon.started) is
    # replaced by the next one, never paired twice.
    events = EventStore(database)
    base = datetime.now(UTC) - timedelta(hours=5)
    with database.transaction() as connection:
        for event_type, offset in (
            ("reconciliation.started", 0),
            ("reconciliation.started", 100),
            ("daemon.started", 190),
            ("daemon.started", 200),  # a start with no reconciliation
        ):
            events.append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type="seed",
                    aggregate_id="seed",
                    payload={},
                    occurred_at=(base + timedelta(seconds=offset)).isoformat(),
                ),
            )
    assert activator.startup_durations() == (29.0, 108.0, 64.5, 90.0)
    assert activator.startup_durations(samples=2) == (64.5, 90.0)


def test_a_kickstarted_start_is_measured_from_the_kickstart(
    database: Database, activator: RuntimeActivator
) -> None:
    """INFRA-613 F3: the crash-loop / lock wait before reconciliation is
    inside the sample when an applier journaled the kickstart; a start no
    activation kickstarted falls back to ``reconciliation.started``."""

    events = EventStore(database)
    base = datetime.now(UTC) - timedelta(hours=5)
    with database.transaction() as connection:
        for event_type, offset in (
            # A launchd crash restart: no kickstart, measured 30s.
            ("reconciliation.started", 0),
            ("daemon.started", 30),
            # An activation: 90s of lock wait and DaemonAlreadyRunning
            # relaunches, then a 60s reconciliation -> 150s, not 60s.
            ("activation.kickstarted", 1000),
            ("reconciliation.started", 1040),  # a relaunch that died
            ("reconciliation.started", 1090),
            ("daemon.started", 1150),
            # A kickstart whose target never started, then the rollback
            # kickstart: measured from the rollback's own kickstart.
            ("activation.kickstarted", 2000),
            ("reconciliation.started", 2010),
            ("activation.kickstarted", 2300),
            ("reconciliation.started", 2320),
            ("daemon.started", 2345),
        ):
            events.append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type="seed",
                    aggregate_id="seed",
                    payload={},
                    occurred_at=(base + timedelta(seconds=offset)).isoformat(),
                ),
            )
    assert activator.startup_durations() == (30.0, 150.0, 45.0)


def test_the_floor_is_a_policy_default_not_a_required_key() -> None:
    policy = PolicyConfig()
    assert policy.activation_verify_floor_seconds == 300.0
    assert PolicyConfig(
        activation_verify_floor_seconds=600
    ).activation_verify_floor_seconds == 600.0
    with pytest.raises(ValueError):
        PolicyConfig(activation_verify_floor_seconds=30)
    assert PolicyConfig(
        activation_verify_floor_seconds=300
    ).activation_verify_floor_seconds == 300.0


@pytest.mark.parametrize("floor", (60, 299, 3601))
def test_settings_refuse_a_floor_outside_300_to_3600(
    tmp_path: Path, floor: int
) -> None:
    """A floor of 60 with no history rolls back every activation again."""

    _write_minimal_config(tmp_path)
    (tmp_path / "config/policies.yaml").write_text(
        f"mode: observe\nactivation_verify_floor_seconds: {floor}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="activation_verify_floor_seconds"):
        load_settings(tmp_path, tmp_path / "state")


# -- the real apply entry point ----------------------------------------------


def test_a_120s_startup_activates_through_apply(
    database: Database, activator: RuntimeActivator, tmp_path: Path
) -> None:
    """The acceptance case: the old fixed 60s rolled this back."""

    prior = _prior(activator, database, tmp_path)
    target = _checkout(database, tmp_path, "co-target")
    clock = FakeClock()
    launchd = Launchd()
    lock = DaemonLock(tmp_path / "daemon.lock")
    lock.hold()  # the old daemon

    def kickstart() -> None:
        # ``kickstart -k``: the old daemon keeps stopping (holding the
        # lock) for 40s; the new instance exits DaemonAlreadyRunning and
        # launchd throttles it; then it reconciles and starts at 120s.
        launchd.running, launchd.last_exit_code = False, 1
        launchd.runs = (launchd.runs or 0) + 1

    def daemon(elapsed: float) -> None:
        if elapsed == 40.0:
            lock.release()
        if elapsed == 70.0:
            launchd.running, launchd.runs = True, (launchd.runs or 0) + 1
            lock.hold()  # the new daemon, starting
        if elapsed == 120.0:
            activator.confirm_startup(
                checkout_root=target,
                binary_path=Path("/bin/target"),
                pid=NEW_PID,
                bootstrap=False,
            )

    clock.hooks.append(daemon)
    applier = ActivationApplier(
        activator,
        database,
        kickstart=kickstart,
        sleep=clock.sleep,
        exit_probe=launchd_exit_probe(
            launchd_status=lambda: launchd, lock_held=lock.held
        ),
    )

    report = applier.apply(checkout_root=target, binary_path=Path("/bin/target"))
    lock.release()

    # The kickstart is journaled BEFORE the new daemon's start, so the
    # next probe measures this startup from it.
    order = [
        str(row["event_type"])
        for row in database.execute(
            "SELECT event_type FROM events WHERE event_type IN "
            "('activation.kickstarted', 'daemon.started') ORDER BY sequence"
        ).fetchall()
    ]
    assert order[-2:] == ["activation.kickstarted", "daemon.started"]
    assert len(activator.startup_durations()) == 1
    assert report.state == "verified", report.reason
    assert report.verified_pid == NEW_PID
    assert clock.elapsed == 120.0
    current = activator.current()
    assert current is not None and current.checkout_root != str(prior)
    assert applier.verify_timeout().seconds == 300.0


def test_measured_history_extends_the_probe_past_the_floor(
    database: Database, activator: RuntimeActivator, tmp_path: Path
) -> None:
    _prior(activator, database, tmp_path)
    _seed_startups(database, [380.0] * 20)
    target = _checkout(database, tmp_path, "co-target")
    clock = FakeClock()

    def daemon(elapsed: float) -> None:
        if elapsed == 400.0:
            activator.confirm_startup(
                checkout_root=target,
                binary_path=Path("/bin/target"),
                pid=NEW_PID,
                bootstrap=False,
            )

    clock.hooks.append(daemon)
    applier = ActivationApplier(
        activator, database, kickstart=lambda: None, sleep=clock.sleep
    )

    report = applier.apply(checkout_root=target, binary_path=Path("/bin/target"))

    assert report.state == "verified", report.reason
    assert applier.verify_timeout().seconds == 440.0


def test_a_start_that_never_comes_rolls_back_at_the_floor_naming_it(
    database: Database, activator: RuntimeActivator, tmp_path: Path
) -> None:
    prior = _prior(activator, database, tmp_path)
    target = _checkout(database, tmp_path, "co-target")
    clock = FakeClock()
    kicks: list[int] = []

    def kickstart() -> None:
        kicks.append(1)
        if len(kicks) == 2:  # the rollback restart proves the prior
            activator.confirm_startup(
                checkout_root=prior,
                binary_path=Path("/bin/prior"),
                pid=777,
                bootstrap=False,
            )

    applier = ActivationApplier(
        activator, database, kickstart=kickstart, sleep=clock.sleep
    )

    report = applier.apply(checkout_root=target, binary_path=Path("/bin/target"))

    assert report.state == "rolled_back"
    assert clock.elapsed == 300.0
    assert "health probe waited 300s of 300s [floor 300s (no measured" in str(
        report.reason
    )


def _locked_kickstart_journal(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Every ``activation.kickstarted`` write fails the way a busy daemon's
    database does; returns the rollback flag of each attempt."""

    attempts: list[bool] = []
    append = EventStore.append

    def locked(self: EventStore, connection: object, event: EventInput):
        if event.event_type == "activation.kickstarted":
            attempts.append(bool(event.payload["rollback"]))
            raise sqlite3.OperationalError("database is locked")
        return append(self, connection, event)  # type: ignore[arg-type]

    monkeypatch.setattr(activation_module.EventStore, "append", locked)
    return attempts


def test_a_locked_kickstart_journal_still_kickstarts_the_target(
    database: Database,
    activator: RuntimeActivator,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _prior(activator, database, tmp_path)
    target = _checkout(database, tmp_path, "co-target")
    attempts = _locked_kickstart_journal(monkeypatch)
    # The history read fails too: the probe falls back to the floor.
    monkeypatch.setattr(
        activator,
        "startup_durations",
        lambda **_: (_ for _ in ()).throw(
            sqlite3.OperationalError("database is locked")
        ),
    )
    clock = FakeClock()
    kicks: list[int] = []

    def kickstart() -> None:
        kicks.append(1)
        activator.confirm_startup(
            checkout_root=target,
            binary_path=Path("/bin/target"),
            pid=NEW_PID,
            bootstrap=False,
        )

    applier = ActivationApplier(
        activator, database, kickstart=kickstart, sleep=clock.sleep
    )

    report = applier.apply(checkout_root=target, binary_path=Path("/bin/target"))

    assert report.state == "verified", report.reason
    assert kicks == [1]
    assert attempts == [False]
    assert applier.verify_timeout().seconds == 300.0


def test_a_locked_kickstart_journal_still_kickstarts_the_rollback(
    database: Database,
    activator: RuntimeActivator,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prior = _prior(activator, database, tmp_path)
    target = _checkout(database, tmp_path, "co-target")
    attempts = _locked_kickstart_journal(monkeypatch)
    clock = FakeClock()
    kicks: list[int] = []

    def kickstart() -> None:
        kicks.append(1)
        if len(kicks) == 2:  # the rollback restart proves the prior
            activator.confirm_startup(
                checkout_root=prior,
                binary_path=Path("/bin/prior"),
                pid=777,
                bootstrap=False,
            )

    applier = ActivationApplier(
        activator, database, kickstart=kickstart, sleep=clock.sleep
    )

    report = applier.apply(checkout_root=target, binary_path=Path("/bin/target"))

    assert report.state == "rolled_back", report.reason
    assert kicks == [1, 1]
    assert attempts == [False, True]
    assert clock.elapsed == 300.0


def test_a_crashed_daemon_fails_fast_and_rolls_back(
    database: Database, activator: RuntimeActivator, tmp_path: Path
) -> None:
    prior = _prior(activator, database, tmp_path)
    target = _checkout(database, tmp_path, "co-target")
    clock = FakeClock()
    launchd = Launchd(runs=5)
    lock = DaemonLock(tmp_path / "daemon.lock")
    lock.hold()
    kicks: list[int] = []

    def kickstart() -> None:
        kicks.append(1)
        if len(kicks) == 1:
            # The old daemon exits promptly; the new one crashes on
            # every launch (a bad migration, an import error).
            lock.release()
            launchd.running, launchd.last_exit_code = False, 1
            launchd.runs = (launchd.runs or 0) + 1
            return
        launchd.running = True
        activator.confirm_startup(
            checkout_root=prior,
            binary_path=Path("/bin/prior"),
            pid=777,
            bootstrap=False,
        )

    def relaunch(elapsed: float) -> None:
        # launchd's ThrottleInterval relaunch, which crashes again.
        if len(kicks) == 1 and elapsed % 30.0 == 0:
            launchd.runs = (launchd.runs or 0) + 1

    clock.hooks.append(relaunch)
    applier = ActivationApplier(
        activator,
        database,
        kickstart=kickstart,
        sleep=clock.sleep,
        exit_probe=launchd_exit_probe(
            launchd_status=lambda: launchd, lock_held=lock.held
        ),
    )

    report = applier.apply(checkout_root=target, binary_path=Path("/bin/target"))

    assert report.state == "rolled_back"
    assert clock.elapsed <= 30.0  # well under the 300s timeout
    reason = str(report.reason)
    assert "the restarted daemon exited after 30s, before the 300s" in reason
    assert "launchd daemon job not running after run 7 (watching from run 6)" in (
        reason
    )
    assert "daemon.lock was free when the baseline was taken" in reason
    assert len(kicks) == 2


def test_an_orphan_holding_the_lock_never_ends_the_probe_early(
    database: Database, activator: RuntimeActivator, tmp_path: Path
) -> None:
    """INFRA-613 F1: a ``kickstart -k`` orphan (or a daemon still
    starting) holds ``daemon.lock`` without ever writing
    ``daemon.started``. Every relaunch meanwhile exits
    ``DaemonAlreadyRunning``; that is never the target failing, so the
    probe keeps waiting and the rollback happens only at its timeout."""

    prior = _prior(activator, database, tmp_path)
    target = _checkout(database, tmp_path, "co-target")
    clock = FakeClock()
    launchd = Launchd(runs=5)
    lock = DaemonLock(tmp_path / "daemon.lock")
    kicks: list[int] = []

    def kickstart() -> None:
        kicks.append(1)
        if len(kicks) == 1:
            # The orphan: holds the lock, never journals daemon.started.
            lock.hold()
            launchd.running, launchd.last_exit_code = False, 1
            launchd.runs = (launchd.runs or 0) + 1
            return
        lock.release()
        launchd.running = True
        activator.confirm_startup(
            checkout_root=prior,
            binary_path=Path("/bin/prior"),
            pid=777,
            bootstrap=False,
        )

    def relaunch(elapsed: float) -> None:
        if len(kicks) == 1 and elapsed % 10.0 == 0:
            launchd.runs = (launchd.runs or 0) + 1  # DaemonAlreadyRunning

    clock.hooks.append(relaunch)
    applier = ActivationApplier(
        activator,
        database,
        kickstart=kickstart,
        sleep=clock.sleep,
        exit_probe=launchd_exit_probe(
            launchd_status=lambda: launchd, lock_held=lock.held
        ),
    )

    report = applier.apply(checkout_root=target, binary_path=Path("/bin/target"))

    assert report.state == "rolled_back"
    assert clock.elapsed == 300.0  # the full timeout, never an early exit
    reason = str(report.reason)
    assert "the restarted daemon exited" not in reason
    assert "health probe waited 300s of 300s" in reason


class ScriptedLaunchd:
    """launchd plus ``daemon.lock`` as a function of fake elapsed time.

    Each entry of ``launches`` is ``(start, end)``: launchd counts the
    run at ``start`` and the daemon holds ``daemon.lock`` until ``end``
    (``None``: it keeps running). Between launches the job is not
    running and the lock is free.
    """

    def __init__(
        self, launches: list[tuple[float, float | None]], *, runs: int = 5
    ) -> None:
        self.launches = launches
        self.base_runs = runs
        self.elapsed = 0.0
        self.kicked = False

    def tick(self, elapsed: float) -> None:
        self.elapsed = elapsed

    def _started(self) -> list[tuple[float, float | None]]:
        if not self.kicked:
            return []
        return [(a, b) for a, b in self.launches if a <= self.elapsed]

    def _live(self) -> bool:
        started = self._started()
        if not started:
            return False
        end = started[-1][1]
        return end is None or self.elapsed < end

    def status(self) -> Launchd:
        live = self._live()
        return Launchd(
            running=live,
            last_exit_code=None if live else 1,
            runs=self.base_runs + len(self._started()),
        )

    def held(self) -> bool:
        return self._live()


def test_a_daemon_that_crashes_holding_the_lock_is_reported_on_its_second_crash(
    database: Database, activator: RuntimeActivator, tmp_path: Path
) -> None:
    """INFRA-613 correction: each launch takes ``daemon.lock`` first and
    holds it 30s through a failing migration, then exits non-zero;
    launchd relaunches it 10s later. The baseline taken in the first
    gap is kept while the relaunch holds the lock, so the second crash
    ends the probe at 70s, far inside the 300s timeout."""

    prior = _prior(activator, database, tmp_path)
    target = _checkout(database, tmp_path, "co-target")
    clock = FakeClock()
    launchd = ScriptedLaunchd(
        [(0.0, 30.0), (40.0, 70.0), (80.0, 110.0), (120.0, 150.0)]
    )
    clock.hooks.append(launchd.tick)
    kicks: list[int] = []

    def kickstart() -> None:
        kicks.append(1)
        if len(kicks) == 1:
            launchd.kicked = True
            return
        activator.confirm_startup(
            checkout_root=prior,
            binary_path=Path("/bin/prior"),
            pid=777,
            bootstrap=False,
        )

    applier = ActivationApplier(
        activator,
        database,
        kickstart=kickstart,
        sleep=clock.sleep,
        exit_probe=launchd_exit_probe(
            launchd_status=launchd.status, lock_held=launchd.held
        ),
    )

    report = applier.apply(checkout_root=target, binary_path=Path("/bin/target"))

    assert report.state == "rolled_back", report.reason
    assert clock.elapsed == 70.0
    assert len(kicks) == 2
    reason = str(report.reason)
    assert "the restarted daemon exited after 70s, before the 300s" in reason
    assert "not running after run 7 (watching from run 6)" in reason


def test_a_slow_healthy_start_holding_the_lock_120s_still_verifies(
    database: Database, activator: RuntimeActivator, tmp_path: Path
) -> None:
    """The kept baseline never ends a healthy start early: the old
    daemon frees the lock, the probe takes its baseline in the gap, and
    the new daemon then holds the lock 120s before ``daemon.started``."""

    _prior(activator, database, tmp_path)
    target = _checkout(database, tmp_path, "co-target")
    clock = FakeClock()
    launchd = ScriptedLaunchd([(5.0, None)])

    def daemon(elapsed: float) -> None:
        launchd.tick(elapsed)
        if elapsed == 125.0:
            activator.confirm_startup(
                checkout_root=target,
                binary_path=Path("/bin/target"),
                pid=NEW_PID,
                bootstrap=False,
            )

    clock.hooks.append(daemon)

    def kickstart() -> None:
        launchd.kicked = True

    probe = launchd_exit_probe(
        launchd_status=launchd.status, lock_held=launchd.held
    )
    applier = ActivationApplier(
        activator,
        database,
        kickstart=kickstart,
        sleep=clock.sleep,
        exit_probe=probe,
    )

    report = applier.apply(checkout_root=target, binary_path=Path("/bin/target"))

    assert report.state == "verified", report.reason
    assert report.verified_pid == NEW_PID
    assert clock.elapsed == 125.0


def test_daemon_lock_held_sees_a_holder_and_never_keeps_the_lock(
    tmp_path: Path,
) -> None:
    lock = DaemonLock(tmp_path / "daemon.lock")
    assert daemon_lock_held(tmp_path / "missing.lock") is False
    assert lock.held() is False
    lock.hold()
    assert lock.held() is True
    lock.release()
    assert lock.held() is False
    # The check released its own attempt: a holder can still take it.
    lock.hold()
    lock.release()


_DAEMON_HOLDER = """
import sys
from pathlib import Path
from hermes_orchestrator.runtime import _DaemonLock
lock = _DaemonLock(Path(sys.argv[1]))
lock.acquire()
print("held", flush=True)
sys.stdin.readline()
lock.release()
"""


@pytest.mark.skipif(sys.platform != "darwin", reason="F_GETLK sees flock on macOS")
def test_daemon_lock_held_sees_a_real_daemon_lock_in_another_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = tmp_path / "daemon.lock"
    lock_path.touch()
    # The probe must observe, never acquire: any flock call fails the test.
    real_flock = fcntl.flock

    def no_flock(*args: object) -> None:
        raise AssertionError("daemon_lock_held took a lock")

    holder = subprocess.Popen(
        [sys.executable, "-c", _DAEMON_HOLDER, str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdin is not None
        assert holder.stdout.readline().strip() == "held"
        monkeypatch.setattr(fcntl, "flock", no_flock)
        assert daemon_lock_held(lock_path) is True
        monkeypatch.setattr(fcntl, "flock", real_flock)
        # The daemon's own acquisition still refuses while it is held.
        with pytest.raises(DaemonAlreadyRunning):
            _DaemonLock(lock_path).acquire()
        holder.stdin.write("\n")
        holder.stdin.flush()
        assert holder.wait(timeout=10) == 0
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait()
    monkeypatch.setattr(fcntl, "flock", no_flock)
    assert daemon_lock_held(lock_path) is False
    monkeypatch.setattr(fcntl, "flock", real_flock)
    # Probing a free lock left nothing behind: a starting daemon takes it.
    started = _DaemonLock(lock_path)
    started.acquire()
    assert daemon_lock_held(lock_path) is True
    started.release()


def test_daemon_lock_held_off_macos_never_allows_an_early_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = tmp_path / "daemon.lock"
    lock_path.touch()
    monkeypatch.setattr(sys, "platform", "linux")
    assert daemon_lock_held(lock_path) is True


def test_the_exit_probe_never_fails_on_what_it_cannot_prove(
    tmp_path: Path,
) -> None:
    since = datetime.now(UTC).isoformat()
    launchd: Launchd | None = Launchd(running=False, last_exit_code=1, runs=3)
    lock = DaemonLock(tmp_path / "daemon.lock")
    lock.hold()
    probe = launchd_exit_probe(launchd_status=lambda: launchd, lock_held=lock.held)

    # Something still holds the lock: its exits are that holder's doing,
    # however many runs launchd counts.
    assert probe(since) is None
    launchd.runs = 9
    assert probe(since) is None
    lock.release()
    # The first look after it is free waits one more poll (F5) ...
    assert probe(since) is None
    launchd.runs = 10  # a launch racing the release: inside the baseline
    # ... and only the next one records the baseline.
    assert probe(since) is None
    # A throttled relaunch not yet run is slowness, not a crash.
    assert probe(since) is None
    # launchd unreadable, or no runs counter: unprovable.
    saved, launchd = launchd, None
    assert probe(since) is None
    launchd = Launchd(running=False, last_exit_code=1, runs=None)
    assert probe(since) is None
    launchd = saved
    launchd.running, launchd.runs = True, 11
    assert probe(since) is None
    # The relaunch takes the lock and dies holding it (a failing
    # migration): the baseline is kept, never discarded by the lock.
    lock.hold()
    launchd.running = False
    reason = probe(since)
    assert reason is not None
    assert "after run 11 (watching from run 10)" in reason
    lock.release()

    # Before a baseline exists, a lock taken during the one-poll wait
    # defers it: the wait starts over once the lock is free again.
    other = datetime.now(UTC).isoformat() + "-other"
    assert probe(other) is None  # seen free: wait one poll
    lock.hold()
    launchd.runs = 12
    assert probe(other) is None  # held again: no baseline yet
    lock.release()
    assert probe(other) is None  # seen free: wait one poll
    assert probe(other) is None  # baseline 12
    launchd.runs = 13
    reason = probe(other)
    assert reason is not None
    assert "after run 13 (watching from run 12)" in reason


def test_the_cli_applier_takes_the_floor_from_policy(
    database: Database,
    activator: RuntimeActivator,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    settings = SimpleNamespace(
        policy=PolicyConfig(activation_verify_floor_seconds=450),
        state_dir=tmp_path,
    )
    monkeypatch.setattr(cli, "_fleet_kickstart", lambda: None)

    applier = cli._activation_applier(activator, database, settings)  # type: ignore[arg-type]

    assert applier.verify_timeout().seconds == 450.0
    # A replaced kickstart restarts no launchd job, so no launchd probe.
    assert applier._exit_probe is None
    monkeypatch.setattr(cli, "_fleet_kickstart", cli._LAUNCHD_FLEET_KICKSTART)
    real = cli._activation_applier(activator, database, settings)  # type: ignore[arg-type]
    assert real._exit_probe is not None  # built, never called here
