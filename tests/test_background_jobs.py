"""INFRA-559: the daemon's job table, console supervision, the board/explain
job rows, and ``jobs migrate-launchd``.

Every test runs against a real ``Database.open``-migrated disposable file
and spawns real child processes (tiny ``python -c`` scripts). Scheduling
time is injected (``tick(now=...)``); process time is real. No test runs
``launchctl`` or touches ``~/Library/LaunchAgents``: migration tests use
a temp LaunchAgents dir and a fake runner.
"""

from __future__ import annotations

import json
import os
import plistlib
import signal
import sqlite3
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import psutil
import pytest

from hermes_orchestrator import cli as cli_module
from hermes_orchestrator.background_jobs import (
    BackgroundJobConfig,
    ConsoleSupervisionConfig,
    JobRunner,
    JobsConfig,
    load_jobs_config,
    next_run_after,
)
from hermes_orchestrator.cli import main
from hermes_orchestrator.config import load_settings
from hermes_orchestrator.db import Database, stable_launcher_for
from hermes_orchestrator.jobs_migration import (
    CENSUS_LABEL,
    OPERATIONS_LABEL,
    TOKEN_COST_LABEL,
)

T0 = datetime(2026, 9, 25, 12, 0, tzinfo=UTC)
PY = sys.executable
HANG = (PY, "-c", "import time; time.sleep(120)")
QUICK = (PY, "-c", "print('census ran')")


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database.open(tmp_path / "state" / "state.db")
    try:
        yield db
    finally:
        db.close()


def _job(name: str = "census", **overrides: object) -> BackgroundJobConfig:
    values: dict[str, object] = {
        "name": name,
        "command": QUICK,
        "interval_seconds": 900,
        "timeout_seconds": 60,
    }
    values.update(overrides)
    return BackgroundJobConfig.model_validate(values)


def _runner(
    database: Database, tmp_path: Path, *jobs: BackgroundJobConfig, **kw: object
) -> JobRunner:
    return JobRunner(
        database,
        config=JobsConfig(jobs=jobs, console=kw.pop("console", None)),  # type: ignore[arg-type]
        state_dir=tmp_path / "state",
        tz=kw.pop("tz", UTC),  # type: ignore[arg-type]
    )


def _row(database: Database, name: str):
    return database.execute(
        "SELECT * FROM background_jobs WHERE name = ?", (name,)
    ).fetchone()


def _finish(runner: JobRunner, name: str) -> None:
    live = runner.live[name]
    assert live.popen is not None
    live.popen.wait(timeout=20)


def _gone(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.05)
    return False


# -- timeout -------------------------------------------------------------------


def test_a_hung_job_is_killed_at_its_timeout_and_the_tick_never_waits(
    database: Database, tmp_path: Path
) -> None:
    runner = _runner(database, tmp_path, _job(command=HANG, timeout_seconds=60))

    started = time.monotonic()
    runner.tick(now=T0)
    assert time.monotonic() - started < 2.0
    pid = runner.live["census"].pid
    assert _row(database, "census")["last_outcome"] == "running"
    assert _row(database, "census")["running_pid"] == pid

    # Before the deadline: still running, the tick returns at once.
    started = time.monotonic()
    runner.tick(now=T0 + timedelta(seconds=59))
    assert time.monotonic() - started < 1.0
    assert "census" in runner.live

    started = time.monotonic()
    runner.tick(now=T0 + timedelta(seconds=61))
    assert time.monotonic() - started < 1.0
    row = _row(database, "census")
    assert row["last_outcome"] == "timed_out"
    assert row["running_pid"] is None
    assert row["last_exit_status"] is None
    assert "census" not in runner.live
    assert _gone(pid)
    runner.tick(now=T0 + timedelta(seconds=62))  # reaps the killed child


# -- interval schedule across a restart ----------------------------------------


def test_interval_job_neither_double_runs_nor_skips_across_a_restart(
    database: Database, tmp_path: Path
) -> None:
    first = _runner(database, tmp_path, _job())
    first.tick(now=T0)
    _finish(first, "census")
    first.tick(now=T0 + timedelta(seconds=1))
    row = _row(database, "census")
    assert (row["run_count"], row["last_outcome"], row["last_exit_status"]) == (
        1,
        "exited",
        0,
    )
    assert row["next_run_at"] == (T0 + timedelta(seconds=900)).isoformat()

    # Daemon restart: a fresh runner reads the durable next run.
    second = _runner(database, tmp_path, _job())
    second.tick(now=T0 + timedelta(seconds=2))
    assert _row(database, "census")["run_count"] == 1
    assert second.live == {}

    # Down across two slots: exactly one catch-up run, rescheduled from it.
    third = _runner(database, tmp_path, _job())
    late = T0 + timedelta(seconds=2000)
    third.tick(now=late)
    assert _row(database, "census")["run_count"] == 2
    _finish(third, "census")
    third.tick(now=late + timedelta(seconds=1))
    row = _row(database, "census")
    assert row["run_count"] == 2
    assert row["next_run_at"] == (late + timedelta(seconds=900)).isoformat()
    log = tmp_path / "state" / "jobs" / "census" / "output.log"
    assert log.read_text().splitlines().count("census ran") == 2


def test_a_restart_adopts_a_running_child_instead_of_spawning_another(
    database: Database, tmp_path: Path
) -> None:
    job = _job(command=HANG, timeout_seconds=60)
    first = _runner(database, tmp_path, job)
    first.tick(now=T0)
    pid = first.live["census"].pid

    second = _runner(database, tmp_path, job)
    second.tick(now=T0 + timedelta(seconds=10))
    assert second.live["census"].pid == pid
    assert second.live["census"].popen is None
    assert _row(database, "census")["run_count"] == 1

    # The adopted child's deadline is still enforced.
    second.tick(now=T0 + timedelta(seconds=61))
    assert _row(database, "census")["last_outcome"] == "timed_out"
    assert _gone(pid)
    first.live["census"].popen.wait(timeout=10)  # type: ignore[union-attr]


def test_a_crash_between_claim_and_pid_record_is_lost_not_rerun(
    database: Database, tmp_path: Path
) -> None:
    runner = _runner(database, tmp_path, _job())
    runner.tick(now=T0)
    _finish(runner, "census")
    # Simulate a daemon that claimed run 1 and died before recording a pid.
    database.execute(
        "UPDATE background_jobs SET last_outcome = 'running', running_pid = NULL, "
        "running_pid_created = NULL WHERE name = 'census'"
    )
    restarted = _runner(database, tmp_path, _job())
    restarted.tick(now=T0 + timedelta(seconds=5))
    row = _row(database, "census")
    assert (row["last_outcome"], row["run_count"]) == ("lost", 1)
    assert restarted.live == {}


def test_a_spawn_failure_is_recorded_and_waits_for_the_next_slot(
    database: Database, tmp_path: Path
) -> None:
    runner = _runner(
        database, tmp_path, _job(command=(str(tmp_path / "missing-binary"),))
    )
    runner.tick(now=T0)
    row = _row(database, "census")
    assert (row["last_outcome"], row["run_count"]) == ("spawn_failed", 1)
    runner.tick(now=T0 + timedelta(seconds=30))
    assert _row(database, "census")["run_count"] == 1


class _BusyOn:
    """A ``Database`` stand-in whose writes matching ``fragment`` raise
    ``database is locked`` while ``armed`` -- the busy-db failure a real
    settle or pid-record write can hit."""

    def __init__(self, database: Database, fragment: str) -> None:
        self._database = database
        self.fragment = fragment
        self.armed = True

    def execute(self, *args: object) -> object:
        return self._database.execute(*args)  # type: ignore[arg-type]

    @contextmanager
    def transaction(self) -> Iterator[object]:
        with self._database.transaction() as connection:
            yield _BusyConnection(connection, self)


class _BusyConnection:
    def __init__(self, connection: sqlite3.Connection, busy: _BusyOn) -> None:
        self._connection = connection
        self._busy = busy

    def execute(self, sql: str, *args: object) -> sqlite3.Cursor:
        if self._busy.armed and self._busy.fragment in sql:
            raise sqlite3.OperationalError("database is locked")
        return self._connection.execute(sql, *args)  # type: ignore[arg-type]



def test_a_failed_console_pid_record_kills_the_wrapped_server(
    database: Database, tmp_path: Path
) -> None:
    marker = tmp_path / "server.pid"  # ``uv run`` keeps the server as a child
    sleeper = "import time; time.sleep(60)"
    spawn = f"import subprocess as s; p=s.Popen([{PY!r}, '-c', {sleeper!r}])"
    record_pid = f"open({str(marker)!r},'w').write(str(p.pid))"
    wrapper = (PY, "-c", f"{spawn}; {record_pid}; p.wait()")
    busy = _BusyOn(database, "SET running_pid = ?")
    console = ConsoleSupervisionConfig(command=wrapper)
    config = JobsConfig(console=console)
    runner = JobRunner(busy, config=config, state_dir=tmp_path, tz=UTC)  # type: ignore[arg-type]
    record = runner._record_pid

    def record_once_the_server_runs(*args: object, **kwargs: object) -> object:
        while not marker.exists():
            time.sleep(0.05)
        return record(*args, **kwargs)  # type: ignore[arg-type]

    runner._record_pid = record_once_the_server_runs  # type: ignore[method-assign]
    with pytest.raises(sqlite3.OperationalError):
        runner.tick(now=T0)
    server = int(marker.read_text())
    gone = _gone(server)
    with suppress(psutil.Error):
        psutil.Process(server).kill()
    assert gone


def test_a_busy_settle_never_wedges_the_job(
    database: Database, tmp_path: Path
) -> None:
    """Correction S1: a settle write that raises leaves the row
    ``running``; the NEXT tick (no daemon restart) recovers it and the
    job runs again at its next slot."""

    busy = _BusyOn(database, "SET last_outcome = ?")
    busy.armed = False
    runner = JobRunner(
        busy,  # type: ignore[arg-type]
        config=JobsConfig(jobs=(_job(),)),
        state_dir=tmp_path / "state",
        tz=UTC,
    )
    runner.tick(now=T0)
    _finish(runner, "census")
    busy.armed = True
    with pytest.raises(sqlite3.OperationalError):
        runner.tick(now=T0 + timedelta(seconds=1))
    assert _row(database, "census")["last_outcome"] == "running"
    busy.armed = False

    runner.tick(now=T0 + timedelta(seconds=2))
    row = _row(database, "census")
    assert (row["last_outcome"], row["run_count"]) == ("lost", 1)
    runner.tick(now=T0 + timedelta(seconds=901))
    assert _row(database, "census")["run_count"] == 2
    _finish(runner, "census")
    runner.tick(now=T0 + timedelta(seconds=902))
    assert _row(database, "census")["last_outcome"] == "exited"


def test_a_failed_pid_record_kills_the_child_before_raising(
    database: Database, tmp_path: Path
) -> None:
    busy = _BusyOn(database, "SET running_pid = ?")
    spawned: list[object] = []

    def spawn(*args: object, **kwargs: object):
        import subprocess

        popen = subprocess.Popen(*args, **kwargs)  # type: ignore[call-overload]
        spawned.append(popen)
        return popen

    runner = JobRunner(
        busy,  # type: ignore[arg-type]
        config=JobsConfig(jobs=(_job(command=HANG),)),
        state_dir=tmp_path / "state",
        spawn=spawn,
        tz=UTC,
    )
    with pytest.raises(sqlite3.OperationalError):
        runner.tick(now=T0)
    [popen] = spawned
    assert popen.wait(timeout=10) == -signal.SIGKILL  # type: ignore[attr-defined]
    assert runner.live == {}
    busy.armed = False
    runner.tick(now=T0 + timedelta(seconds=30))
    row = _row(database, "census")
    assert (row["last_outcome"], row["run_count"]) == ("lost", 1)


def test_a_grandchild_dies_with_its_exited_job(
    database: Database, tmp_path: Path
) -> None:
    """Nit N1: the job's leftover process group is killed after a normal
    leader exit, so a backgrounded grandchild cannot outlive its run."""

    marker = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys; "
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(120)']); "
        f"open({str(marker)!r}, 'w').write(str(child.pid))"
    )
    runner = _runner(database, tmp_path, _job(command=(PY, "-c", script)))
    runner.tick(now=T0)
    _finish(runner, "census")
    grandchild = int(marker.read_text())
    assert not _gone(grandchild, timeout=0.2)
    runner.tick(now=T0 + timedelta(seconds=1))
    assert _row(database, "census")["last_exit_status"] == 0
    assert _gone(grandchild)


# -- daily schedule --------------------------------------------------------------


def test_daily_schedule_uses_the_local_wall_clock() -> None:
    local = timezone(timedelta(hours=-5))
    job = _job(interval_seconds=None, daily_at="23:51")
    before = datetime(2026, 9, 25, 20, 0, tzinfo=local)
    assert next_run_after(job, before, tz=local) == datetime(
        2026, 9, 25, 23, 51, tzinfo=local
    )
    at = datetime(2026, 9, 25, 23, 51, tzinfo=local)
    assert next_run_after(job, at, tz=local) == datetime(
        2026, 9, 26, 23, 51, tzinfo=local
    )


def test_daily_job_waits_for_its_time_then_catches_up_once(
    database: Database, tmp_path: Path
) -> None:
    job = _job(interval_seconds=None, daily_at="23:51")
    runner = _runner(database, tmp_path, job)
    runner.tick(now=T0)  # 12:00 UTC: first sighting schedules, never runs
    row = _row(database, "census")
    assert row["run_count"] == 0
    assert row["next_run_at"] == datetime(2026, 9, 25, 23, 51, tzinfo=UTC).isoformat()
    runner.tick(now=datetime(2026, 9, 25, 23, 50, tzinfo=UTC))
    assert _row(database, "census")["run_count"] == 0

    # The daemon was down over 23:51; it comes back at 00:10 the next day.
    restarted = _runner(database, tmp_path, job)
    back = datetime(2026, 9, 26, 0, 10, tzinfo=UTC)
    restarted.tick(now=back)
    row = _row(database, "census")
    assert row["run_count"] == 1
    assert row["next_run_at"] == datetime(2026, 9, 26, 23, 51, tzinfo=UTC).isoformat()
    _finish(restarted, "census")
    restarted.tick(now=back + timedelta(seconds=30))
    assert _row(database, "census")["run_count"] == 1


def test_a_schedule_change_recomputes_from_the_durable_last_run(
    database: Database, tmp_path: Path
) -> None:
    runner = _runner(database, tmp_path, _job())
    runner.tick(now=T0)
    _finish(runner, "census")
    changed = _runner(database, tmp_path, _job(interval_seconds=3600))
    changed.tick(now=T0 + timedelta(seconds=5))
    row = _row(database, "census")
    assert row["schedule"] == "interval:3600"
    assert row["next_run_at"] == (T0 + timedelta(seconds=3600)).isoformat()
    assert row["run_count"] == 1


# -- console supervision ---------------------------------------------------------


def test_the_console_is_restarted_with_backoff_after_it_exits(
    database: Database, tmp_path: Path
) -> None:
    console = ConsoleSupervisionConfig(
        command=(PY, "-c", "import sys; print('console up'); sys.exit(3)"),
        backoff_initial_seconds=5,
        backoff_max_seconds=60,
    )
    runner = _runner(database, tmp_path, console=console)
    runner.tick(now=T0)
    assert _row(database, "console")["last_outcome"] == "running"
    _finish(runner, "console")

    runner.tick(now=T0 + timedelta(seconds=1))
    row = _row(database, "console")
    assert (row["last_outcome"], row["last_exit_status"]) == ("exited", 3)
    assert row["consecutive_failures"] == 1
    assert row["next_run_at"] == (T0 + timedelta(seconds=6)).isoformat()

    runner.tick(now=T0 + timedelta(seconds=3))  # still backing off
    assert _row(database, "console")["run_count"] == 1
    runner.tick(now=T0 + timedelta(seconds=7))
    assert _row(database, "console")["run_count"] == 2
    _finish(runner, "console")
    runner.tick(now=T0 + timedelta(seconds=8))
    row = _row(database, "console")
    assert row["consecutive_failures"] == 2
    assert row["next_run_at"] == (T0 + timedelta(seconds=18)).isoformat()
    log = tmp_path / "state" / "jobs" / "console" / "output.log"
    assert log.read_text().splitlines().count("console up") == 2


def test_a_restarted_daemon_replaces_the_previous_console(
    database: Database, tmp_path: Path
) -> None:
    console = ConsoleSupervisionConfig(
        command=(PY, "-c", "import time; time.sleep(120)")
    )
    first = _runner(database, tmp_path, console=console)
    first.tick(now=T0)
    old_pid = first.live["console"].pid

    second = _runner(database, tmp_path, console=console)
    second.tick(now=T0 + timedelta(seconds=30))
    assert _row(database, "console")["last_outcome"] == "replaced"
    first.live["console"].popen.wait(timeout=10)  # type: ignore[union-attr]
    second.tick(now=T0 + timedelta(seconds=60))
    row = _row(database, "console")
    assert (row["last_outcome"], row["run_count"]) == ("running", 2)
    new_pid = second.live["console"].pid
    assert new_pid != old_pid
    os.kill(new_pid, signal.SIGKILL)
    second.live["console"].popen.wait(timeout=10)  # type: ignore[union-attr]


# -- configuration ---------------------------------------------------------------


def test_the_checked_in_example_is_a_valid_jobs_table(tmp_path: Path) -> None:
    example = Path(__file__).resolve().parents[1] / "config" / "jobs.example.yaml"
    (tmp_path / "jobs.yaml").write_text(example.read_text())
    config = load_jobs_config(tmp_path)
    assert [job.schedule for job in config.jobs] == [
        "interval:900",
        "daily:23:51",
        "daily:23:55",
        "interval:300",
        "daily:03:00",
        "daily:04:30",
    ]
    assert config.console is not None


def test_jobs_config_is_optional_and_a_bad_file_never_fails_settings(
    configured_repo: tuple[Path, Path],
) -> None:
    repo, state_dir = configured_repo
    settings = load_settings(repo, state_dir)
    assert settings.jobs.empty and settings.jobs_error is None
    assert cli_module._daemon_background_jobs_tick(settings, None) is None  # type: ignore[arg-type]

    (repo / "config" / "jobs.yaml").write_text("jobs:\n  - name: x\n    bogus: 1\n")
    settings = load_settings(repo, state_dir)
    assert settings.jobs.empty
    assert "jobs.yaml" in (settings.jobs_error or "")

    (repo / "config" / "jobs.yaml").write_text(
        "jobs:\n  - name: census\n    command: [/bin/true]\n"
        "    interval_seconds: 900\n    timeout_seconds: 60\n"
    )
    settings = load_settings(repo, state_dir)
    assert [job.name for job in settings.jobs.jobs] == ["census"]
    database = Database.open(state_dir / "state.db")
    try:
        assert callable(cli_module._daemon_background_jobs_tick(settings, database))
    finally:
        database.close()


def test_the_daemon_maintenance_pass_calls_the_job_tick(database: Database) -> None:
    """The production entry point: ``_run_daemon`` composes the tick into
    its maintenance pass (and runs it once at startup)."""

    import asyncio

    calls: list[str] = []

    class _Service:
        def start(self) -> object:
            return None

        def tick(self) -> object:
            return None

    asyncio.run(
        cli_module._run_daemon(
            _Service(),  # type: ignore[arg-type]
            once=True,
            interval=1,
            background_jobs_tick=lambda: calls.append("tick"),
        )
    )
    assert calls == ["tick", "tick"]


# -- board / explain ---------------------------------------------------------------


def _census_row(state_dir: Path) -> None:
    database = Database.open(state_dir / "state.db")
    try:
        runner = JobRunner(
            database,
            config=JobsConfig(jobs=(_job(),)),
            state_dir=state_dir,
            tz=UTC,
        )
        runner.tick(now=T0)
        _finish(runner, "census")
        runner.tick(now=T0 + timedelta(seconds=1))
    finally:
        database.close()


_CENSUS_YAML = (
    "jobs:\n  - name: census\n    command: [/bin/true]\n"
    "    interval_seconds: 900\n    timeout_seconds: 60\n"
)


def test_board_and_explain_show_job_rows(
    configured_repo: tuple[Path, Path], capsys
) -> None:
    repo, state_dir = configured_repo
    _census_row(state_dir)
    (repo / "config" / "jobs.yaml").write_text(_CENSUS_YAML)
    # Packet 3: the retired in-daemon token-cost trend file is not a job
    # row; board shows token-cost only from its background_jobs row.
    trend = state_dir / "usage" / "token-history.jsonl"
    trend.parent.mkdir(parents=True)
    trend.write_text(json.dumps({"at": T0.isoformat()}) + "\n")

    base = ["--repo-root", str(repo), "--state-dir", str(state_dir)]
    assert main([*base, "board"]) == 0
    out = capsys.readouterr().out
    assert "Jobs (1)" in out
    census = next(line for line in out.splitlines() if "census" in line)
    assert "status=exited 0" in census
    assert f"last={T0.isoformat()}" in census
    assert f"next={(T0 + timedelta(seconds=900)).isoformat()}" in census
    assert "not configured" not in census
    assert "token-cost" not in out
    assert "jobs_error" not in out

    assert main([*base, "explain", "job", "census", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["last_outcome"] == "exited"
    assert payload["last_exit_status"] == 0
    assert payload["next_run_at"] == (T0 + timedelta(seconds=900)).isoformat()
    assert payload["log_path"].endswith("jobs/census/output.log")
    assert payload["configured"] is True

    assert main([*base, "explain", "job", "nope"]) == 1
    capsys.readouterr()


def test_board_shows_token_cost_from_its_job_row_only(
    configured_repo: tuple[Path, Path], capsys
) -> None:
    repo, state_dir = configured_repo
    token_cost = _job("token-cost", interval_seconds=None, daily_at="23:51")
    (repo / "config" / "jobs.yaml").write_text(
        "jobs:\n  - name: token-cost\n    command: [/bin/true]\n"
        "    daily_at: '23:51'\n    timeout_seconds: 60\n"
    )
    database = Database.open(state_dir / "state.db")
    try:
        JobRunner(
            database,
            config=JobsConfig(jobs=(token_cost,)),
            state_dir=state_dir,
            tz=UTC,
        ).tick(now=T0)
    finally:
        database.close()
    base = ["--repo-root", str(repo), "--state-dir", str(state_dir)]
    assert main([*base, "board", "--project", "demo", "--json"]) == 0
    [board, *_] = json.loads(capsys.readouterr().out)
    assert [row["name"] for row in board["jobs"]] == ["token-cost"]
    [row] = board["jobs"]
    assert (row["kind"], row["schedule"]) == ("scheduled", "daily:23:51")
    assert row["configured"] is True and board["jobs_error"] is None


@pytest.mark.parametrize("case", ["removed", "invalid"])
def test_board_marks_unconfigured_rows_and_shows_the_jobs_error(
    case: str, configured_repo: tuple[Path, Path], capsys
) -> None:
    """Packet 4(d): after rollback removes jobs.yaml, or a typo makes it
    invalid, board marks the stale rows unconfigured and prints the
    error line the daemon printed at start. A removed file is not itself
    an error (INFRA-559 follow-up), but with rows left behind it still
    gets a jobs_error line naming the absent file."""

    repo, state_dir = configured_repo
    _census_row(state_dir)
    jobs_yaml = repo / "config" / "jobs.yaml"
    if case == "invalid":
        jobs_yaml.write_text("jobs:\n  - name: census\n    bogus: 1\n")
    base = ["--repo-root", str(repo), "--state-dir", str(state_dir)]

    assert main([*base, "board"]) == 0
    out = capsys.readouterr().out
    census = next(line for line in out.splitlines() if "census [" in line)
    assert "(not configured in config/jobs.yaml)" in census
    assert "jobs_error: " in out and "jobs.yaml" in out
    if case == "removed":
        assert "absent" in out
    assert "restart it to pick up edits" in out

    assert main([*base, "board", "--project", "demo", "--json"]) == 0
    [board, *_] = json.loads(capsys.readouterr().out)
    assert board["jobs"][0]["configured"] is False
    assert board["jobs_error"] is not None


def test_board_reads_the_launchers_config_root_not_the_cwd(
    configured_repo: tuple[Path, Path], tmp_path: Path, capsys
) -> None:
    repo, state_dir = configured_repo
    _census_row(state_dir)
    (repo / "config" / "jobs.yaml").write_text(_CENSUS_YAML)
    _launcher(state_dir, repo)
    elsewhere = tmp_path / "lane"
    (elsewhere / "config").mkdir(parents=True)
    assert (
        main(["--repo-root", str(elsewhere), "--state-dir", str(state_dir), "board"])
        == 0
    )
    census = next(
        line for line in capsys.readouterr().out.splitlines() if "census [" in line
    )
    assert "not configured" not in census


# -- token-cost as a job (correction 9be48d14 packet 3) ---------------------------


def test_the_daemon_no_longer_calls_token_cost_in_process(
    database: Database, monkeypatch
) -> None:
    import asyncio
    import inspect

    from hermes_orchestrator import token_cost

    assert "token_cost_tick" not in inspect.signature(
        cli_module._run_daemon
    ).parameters
    assert not hasattr(cli_module, "_daemon_token_cost_tick")
    calls: list[str] = []
    monkeypatch.setattr(
        token_cost, "token_cost_tick", lambda **_kw: calls.append("tick")
    )

    class _Service:
        def start(self) -> object:
            return None

        def tick(self) -> object:
            return None

    asyncio.run(
        cli_module._run_daemon(
            _Service(),  # type: ignore[arg-type]
            once=True,
            interval=1,
            background_jobs_tick=lambda: None,
        )
    )
    assert calls == []


def test_the_token_cost_command_records_once_per_day(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """The ``token-cost`` job's command: ``token-cost --record`` appends
    one snapshot line; a second run the same day records nothing."""

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    state_dir = tmp_path / "state"
    argv = [
        "--state-dir", str(state_dir), "token-cost", "--record",
        "--window-hours", "24", "--json",
    ]
    assert main(argv) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["recorded"] is True and first["window_hours"] == 24.0
    trend = state_dir / "usage" / "token-history.jsonl"
    assert len(trend.read_text().splitlines()) == 1

    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out) == {"recorded": False}
    assert len(trend.read_text().splitlines()) == 1


def test_the_token_census_command_passes_its_arguments(
    tmp_path: Path, monkeypatch
) -> None:
    from hermes_orchestrator import token_census

    seen: list[object] = []
    monkeypatch.setattr(token_census, "run", lambda args: seen.append(args) or 0)
    assert (
        main(
            [
                "--state-dir", str(tmp_path), "token-census",
                "--out", "x.md", "--days", "1",
            ]
        )
        == 0
    )
    [args] = seen
    assert (args.out, args.days) == (Path("x.md"), 1.0)  # type: ignore[attr-defined]
    assert args.projects_config == Path("config/projects.yaml")  # type: ignore[attr-defined]


# -- migrate-launchd -----------------------------------------------------------------


class _FakeLaunchctl:
    def __init__(
        self,
        loaded: Sequence[str],
        fail_bootout: bool = False,
        fail_labels: Sequence[str] = (),
    ) -> None:
        self.loaded = set(loaded)
        self.fail_bootout = fail_bootout
        self.fail_labels = set(fail_labels)
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, argv: Sequence[str]) -> int:
        self.calls.append(tuple(argv))
        label = argv[2].rsplit("/", 1)[1]
        if argv[1] == "print":
            return 0 if label in self.loaded else 113
        if argv[1] == "bootout":
            if self.fail_bootout or label in self.fail_labels:
                return 5
            self.loaded.discard(label)
            return 0
        raise AssertionError(argv)


def _launcher(state_dir: Path, config_root: Path) -> Path:
    """The installed launcher, rendered like ``render_bootstrap``: its
    ``PROJECT=`` fallback line names the daemon's config root."""

    launcher = stable_launcher_for(state_dir)
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text(
        "#!/bin/sh\n"
        f'ACTIVE=$(cat "{state_dir}/runtimes/ACTIVE" 2>/dev/null || true)\n'
        f'PROJECT="{config_root}"\n'
        'if [ -n "$ACTIVE" ] && [ -f "$ACTIVE/pyproject.toml" ]; then\n'
        '  PROJECT="$ACTIVE"\n'
        "fi\n"
        'exec /opt/homebrew/bin/uv run --project "$PROJECT" hermes-orchestrator "$@"\n'
    )
    return launcher


def _plists(agents: Path, *, state_dir: Path, repo: Path) -> None:
    """Production-shaped plists: the key sets of the live
    ``~/Library/LaunchAgents/com.josystem.*.plist`` (read 2026-09-25),
    with this test's own paths."""

    agents.mkdir(parents=True, exist_ok=True)
    logs = state_dir / "Logs"
    documents = {
        CENSUS_LABEL: {
            "Label": CENSUS_LABEL,
            "ProgramArguments": [
                "/usr/bin/python3",
                f"{state_dir}/operator-tools/usage-census.py",
            ],
            "StartInterval": 900,
            "RunAtLoad": True,
            "StandardOutPath": f"{state_dir}/usage/census.log",
            "StandardErrorPath": f"{state_dir}/usage/census.err",
        },
        OPERATIONS_LABEL: {
            "Label": OPERATIONS_LABEL,
            "ProgramArguments": [
                str(stable_launcher_for(state_dir)),
                "--repo-root", str(repo),
                "--state-dir", str(state_dir),
                "serve-console", "--host", "127.0.0.1", "--port", "8787",
            ],
            "WorkingDirectory": str(state_dir),
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ExitTimeOut": 15,
            "ProcessType": "Background",
            "SoftResourceLimits": {"NumberOfFiles": 256},
            "ThrottleInterval": 30,
            "StandardOutPath": f"{logs}/{OPERATIONS_LABEL}.out.log",
            "StandardErrorPath": f"{logs}/{OPERATIONS_LABEL}.err.log",
        },
        TOKEN_COST_LABEL: {
            "Label": TOKEN_COST_LABEL,
            "ProgramArguments": [
                "/usr/bin/python3",
                f"{state_dir}/operator-tools/token-cost.py",
                "24",
                "--record",
            ],
            "StartCalendarInterval": {"Hour": 23, "Minute": 51},
            "StandardOutPath": f"{state_dir}/usage/token-cost.log",
            "StandardErrorPath": f"{state_dir}/usage/token-cost.err",
        },
    }
    for label, document in documents.items():
        with (agents / f"{label}.plist").open("wb") as stream:
            plistlib.dump(document, stream)


def _live_shaped_config(repo: Path, state_dir: Path) -> dict[str, object]:
    """The ``config/jobs.yaml`` document the production-shaped plists
    migrate to."""

    launcher = [
        str(stable_launcher_for(state_dir)),
        "--repo-root", str(repo),
        "--state-dir", str(state_dir),
    ]
    return {
        "jobs": [
            {
                "name": "usage-census",
                "command": [
                    "/usr/bin/python3",
                    f"{state_dir}/operator-tools/usage-census.py",
                ],
                "interval_seconds": 900,
                "timeout_seconds": 840,
            },
            {
                "name": "token-cost",
                "command": [
                    *launcher, "token-cost", "--record", "--window-hours", "24"
                ],
                "daily_at": "23:51",
                "timeout_seconds": 3600,
            },
            {
                "name": "token-census",
                "command": [
                    *launcher,
                    "token-census",
                    "--out", f"{state_dir}/usage/token-latest.md",
                    "--db", f"{state_dir}/state.db",
                    "--projects-config", f"{repo}/config/projects.yaml",
                ],
                "daily_at": "23:55",
                "timeout_seconds": 3600,
            },
            {
                "name": "stall-surface",
                "command": [
                    *launcher,
                    "stall-surface",
                    "--out", f"{state_dir}/stalls/stall-summary.json",
                    "--db", f"{state_dir}/state.db",
                ],
                "interval_seconds": 300,
                "timeout_seconds": 240,
            },
            {
                # INFRA-616: the full integrity check, off the startup path.
                "name": "integrity-check",
                "command": [
                    *launcher,
                    "tools", "integrity-check",
                    "--db", f"{state_dir}/state.db",
                ],
                "daily_at": "04:30",
                "timeout_seconds": 3600,
            },
        ],
        "console": {
            "command": [
                *launcher,
                "serve-console", "--host", "127.0.0.1", "--port", "8787",
            ],
            "working_directory": str(state_dir),
        },
    }


@pytest.fixture
def live_root(
    configured_repo: tuple[Path, Path], tmp_path: Path
) -> tuple[Path, Path, Path]:
    """``(repo, state_dir, agents)``: the launcher names ``repo`` as the
    daemon's config root, and LaunchAgents holds production-shaped
    plists."""

    repo, state_dir = configured_repo
    _launcher(state_dir, repo)
    agents = tmp_path / "LaunchAgents"
    _plists(agents, state_dir=state_dir, repo=repo)
    return repo, state_dir, agents


def _snapshot(*roots: Path) -> dict[str, bytes]:
    return {
        str(path): path.read_bytes()
        for root in roots
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _migrate(state_dir: Path, repo: Path, agents: Path, *mode: str) -> list[str]:
    return [
        "--repo-root", str(repo), "--state-dir", str(state_dir),
        "jobs", "migrate-launchd", *mode,
        "--launch-agents-dir", str(agents), "--json",
    ]


def test_migrate_launchd_dry_run_writes_nothing(
    live_root: tuple[Path, Path, Path], capsys, monkeypatch
) -> None:
    repo, state_dir, agents = live_root
    fake = _FakeLaunchctl(loaded=())
    monkeypatch.setattr(cli_module, "_jobs_launchctl_runner", fake)
    before = _snapshot(agents, repo / "config", state_dir)

    assert main(_migrate(state_dir, repo, agents, "--dry-run")) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["applied"] is False and plan["config_changed"] is True
    actions = {step["label"]: step["action"] for step in plan["steps"]}
    assert actions == {
        CENSUS_LABEL: "job",
        OPERATIONS_LABEL: "console",
        TOKEN_COST_LABEL: "job",
    }
    assert [item["status"] for item in plan["added"]] == ["added", "added", "added"]
    assert fake.calls == []
    assert _snapshot(agents, repo / "config", state_dir) == before
    assert not (state_dir / "jobs").exists()


def test_migrate_launchd_plan_over_production_shaped_plists(
    live_root: tuple[Path, Path, Path], capsys
) -> None:
    """Correction 9be48d14 packet 4(f): the live plists' key sets (census
    with RunAtLoad and both log paths; operations with the full argv,
    ExitTimeOut, ProcessType, SoftResourceLimits, ThrottleInterval;
    token-cost's calendar) plan to the live-shaped entries, and every
    key the daemon does not carry is reported as dropped."""

    repo, state_dir, agents = live_root
    assert main(_migrate(state_dir, repo, agents, "--dry-run")) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["config_after"] == _live_shaped_config(repo, state_dir)
    dropped = {step["label"]: step["dropped"] for step in plan["steps"]}
    assert dropped == {
        CENSUS_LABEL: ["RunAtLoad", "StandardErrorPath", "StandardOutPath"],
        OPERATIONS_LABEL: [
            "ExitTimeOut",
            "KeepAlive",
            "ProcessType",
            "RunAtLoad",
            "SoftResourceLimits",
            "StandardErrorPath",
            "StandardOutPath",
            "ThrottleInterval",
        ],
        TOKEN_COST_LABEL: [
            "ProgramArguments", "StandardErrorPath", "StandardOutPath"
        ],
    }


def test_migration_carries_a_census_working_directory_and_environment(
    tmp_path: Path,
) -> None:
    """The carried keys a live plist does not use today still carry."""

    from hermes_orchestrator import jobs_migration

    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    with (agents / f"{CENSUS_LABEL}.plist").open("wb") as stream:
        plistlib.dump(
            {
                "Label": CENSUS_LABEL,
                "ProgramArguments": ["/usr/bin/python3", "/ops/usage-census.py"],
                "StartInterval": 900,
                "WorkingDirectory": "/ops",
                "EnvironmentVariables": {"PATH": "/usr/bin:/bin"},
            },
            stream,
        )
    (tmp_path / "config").mkdir()
    _plan, config = jobs_migration.plan_migration(
        config_dir=tmp_path / "config",
        launch_agents_dir=agents,
        harness=jobs_migration.HarnessCommand(
            tmp_path / "bin" / "harness", tmp_path, tmp_path / "state"
        ),
    )
    census = next(job for job in config.jobs if job.name == "usage-census")
    assert census.working_directory == "/ops"
    assert census.environment == {"PATH": "/usr/bin:/bin"}


def test_migrate_launchd_apply_writes_entries_and_retires_the_plists(
    live_root: tuple[Path, Path, Path], capsys, monkeypatch
) -> None:
    repo, state_dir, agents = live_root
    fake = _FakeLaunchctl(loaded=(CENSUS_LABEL, OPERATIONS_LABEL))
    monkeypatch.setattr(cli_module, "_jobs_launchctl_runner", fake)
    argv = _migrate(state_dir, repo, agents, "--apply")

    assert main(argv) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["applied"] is True
    assert list(agents.iterdir()) == []
    retired = sorted(p.name for p in (state_dir / "jobs" / "launchd-retired").iterdir())
    assert retired == sorted(
        f"{label}.plist" for label in (CENSUS_LABEL, OPERATIONS_LABEL, TOKEN_COST_LABEL)
    )
    uid = os.getuid()
    assert ("launchctl", "bootout", f"gui/{uid}/{CENSUS_LABEL}") in fake.calls
    assert ("launchctl", "bootout", f"gui/{uid}/{OPERATIONS_LABEL}") in fake.calls
    assert ("launchctl", "bootout", f"gui/{uid}/{TOKEN_COST_LABEL}") not in fake.calls

    config = load_jobs_config(repo / "config")
    assert config.model_dump(mode="json", exclude_defaults=True) == (
        _live_shaped_config(repo, state_dir)
    )
    # Packet 3: token-cost is a daily 23:51 child-process job, and the
    # INFRA-555 census is scheduled with it.
    token_cost = next(job for job in config.jobs if job.name == "token-cost")
    assert token_cost.schedule == "daily:23:51"
    assert token_cost.command[-4:] == (
        "token-cost", "--record", "--window-hours", "24"
    )
    census = next(job for job in config.jobs if job.name == "token-census")
    assert census.schedule == "daily:23:55"
    assert load_settings(repo, state_dir).jobs == config

    # Replay: every plan is read back from the retired copies, nothing
    # changes, no launchctl call.
    fake.calls.clear()
    written = (repo / "config" / "jobs.yaml").read_bytes()
    assert main(argv) == 0
    replay = json.loads(capsys.readouterr().out)
    assert replay["config_changed"] is False
    assert [item["status"] for item in replay["added"]] == ["kept", "kept", "kept"]
    assert {step["location"] for step in replay["steps"]} == {"retired"}
    assert {tuple(step["effects"]) for step in replay["steps"]} == {
        ("already_retired",)
    }
    assert fake.calls == []
    assert (repo / "config" / "jobs.yaml").read_bytes() == written


def test_an_operator_token_census_entry_is_kept(
    live_root: tuple[Path, Path, Path], capsys, monkeypatch
) -> None:
    repo, state_dir, agents = live_root
    monkeypatch.setattr(cli_module, "_jobs_launchctl_runner", _FakeLaunchctl(()))
    (repo / "config" / "jobs.yaml").write_text(
        "jobs:\n  - name: token-census\n    command: [/bin/census]\n"
        "    daily_at: '23:55'\n    timeout_seconds: 60\n"
    )
    assert main(_migrate(state_dir, repo, agents, "--apply")) == 0
    plan = json.loads(capsys.readouterr().out)
    assert [item["status"] for item in plan["added"]] == ["kept", "added", "added"]
    census = next(
        job
        for job in load_jobs_config(repo / "config").jobs
        if job.name == "token-census"
    )
    assert census.command == ("/bin/census",)


@pytest.mark.parametrize("case", ["no_config_dir", "not_the_live_root", "no_launcher"])
def test_apply_refuses_an_unproven_config_root_with_zero_effects(
    case: str,
    live_root: tuple[Path, Path, Path],
    tmp_path: Path,
    capsys,
    monkeypatch,
) -> None:
    """Correction 9be48d14 packet 2: ``--apply`` refuses before any
    launchctl call, plist move or file write unless ``--repo-root`` is
    the launcher's PROJECT= root and has a ``config/``."""

    repo, state_dir, agents = live_root
    requested = repo
    if case == "no_config_dir":
        # The launcher names a root with no config/ (a cwd default, say).
        requested = tmp_path / "bare"
        requested.mkdir()
        _launcher(state_dir, requested)
    elif case == "not_the_live_root":
        # A lane worktree with its own config/: not what the daemon reads.
        requested = tmp_path / "lane"
        (requested / "config").mkdir(parents=True)
    else:
        stable_launcher_for(state_dir).unlink()
    fake = _FakeLaunchctl(loaded=(CENSUS_LABEL, OPERATIONS_LABEL, TOKEN_COST_LABEL))
    monkeypatch.setattr(cli_module, "_jobs_launchctl_runner", fake)
    before = _snapshot(agents, state_dir, requested, repo / "config")

    assert main(_migrate(state_dir, requested, agents, "--apply")) == 1
    payload = json.loads(capsys.readouterr().out)
    clear = payload["refusal"]["clear"]
    # INFRA-559 follow-up: split so each case's clear actually clears
    # it -- a plain re-run of migrate-launchd (the old, single clear)
    # does not, for either "no_config_dir" or "no_launcher".
    if case == "no_config_dir":
        assert payload["refused"] == "jobs_config_dir_missing"
        assert f"{requested / 'config'}" in clear
        assert "jobs migrate-launchd" in clear and f"--repo-root {requested}" in clear
    elif case == "not_the_live_root":
        assert payload["refused"] == "jobs_config_root_unproven"
        assert "jobs migrate-launchd" in clear
        assert f"--repo-root {repo}" in clear
    else:
        assert payload["refused"] == "jobs_launcher_unrendered"
        assert "tools deploy install" in clear
        assert f"--config-repo {repo}" in clear
    assert fake.calls == []
    assert _snapshot(agents, state_dir, requested, repo / "config") == before
    assert not (state_dir / "jobs").exists()


def test_migrate_launchd_refusals(
    live_root: tuple[Path, Path, Path], capsys, monkeypatch
) -> None:
    repo, state_dir, agents = live_root
    fake = _FakeLaunchctl(loaded=(CENSUS_LABEL,), fail_bootout=True)
    monkeypatch.setattr(cli_module, "_jobs_launchctl_runner", fake)
    argv = _migrate(state_dir, repo, agents, "--apply")

    # A conflicting existing entry: refused before any write.
    (repo / "config" / "jobs.yaml").write_text(
        "jobs:\n  - name: usage-census\n    command: [/bin/other]\n"
        "    interval_seconds: 900\n    timeout_seconds: 60\n"
    )
    before = _snapshot(agents, repo / "config")
    assert main(argv) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["refused"] == "jobs_entry_conflict"
    assert payload["refusal"]["clear"]
    assert _snapshot(agents, repo / "config") == before
    assert fake.calls == []

    # bootout fails: the plist stays, no config is written; replay after
    # launchctl recovers converges.
    (repo / "config" / "jobs.yaml").unlink()
    assert main(argv) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["refused"] == "launchctl_bootout_failed"
    assert "is not written" in payload["refusal"]["meaning"]
    assert (agents / f"{CENSUS_LABEL}.plist").exists()
    assert not (repo / "config" / "jobs.yaml").exists()
    fake.fail_bootout = False
    assert main(argv) == 0
    capsys.readouterr()
    assert list(agents.iterdir()) == []

    # Human output carries the clearing command too.
    (repo / "config" / "jobs.yaml").write_text("jobs: nope\n")
    assert main(argv[:-1]) == 1
    human = capsys.readouterr().out
    assert "refused: jobs_config_invalid" in human
    assert "clear: " in human and "jobs migrate-launchd --dry-run" in human


def test_a_partial_apply_writes_no_config_and_a_rerun_converges(
    live_root: tuple[Path, Path, Path], capsys, monkeypatch
) -> None:
    """Correction S2: the SECOND bootout fails after the first label was
    already booted out and retired. No ``jobs.yaml`` exists (an
    activation restarting the daemon now runs nothing twice); the re-run
    -- from the live root -- reads the census plan back from the retired
    copy and converges on the same config a clean apply writes."""

    repo, state_dir, agents = live_root
    fake = _FakeLaunchctl(
        loaded=(CENSUS_LABEL, OPERATIONS_LABEL), fail_labels=(OPERATIONS_LABEL,)
    )
    monkeypatch.setattr(cli_module, "_jobs_launchctl_runner", fake)
    argv = _migrate(state_dir, repo, agents, "--apply")

    assert main(argv) == 1
    assert json.loads(capsys.readouterr().out)["refused"] == "launchctl_bootout_failed"
    assert not (repo / "config" / "jobs.yaml").exists()
    retired = state_dir / "jobs" / "launchd-retired"
    assert (retired / f"{CENSUS_LABEL}.plist").exists()
    assert not (agents / f"{CENSUS_LABEL}.plist").exists()
    assert (agents / f"{OPERATIONS_LABEL}.plist").exists()

    fake.fail_labels.clear()
    assert main(argv) == 0
    plan = json.loads(capsys.readouterr().out)
    locations = {step["label"]: step["location"] for step in plan["steps"]}
    assert locations == {
        CENSUS_LABEL: "retired",
        OPERATIONS_LABEL: "launch_agents",
        TOKEN_COST_LABEL: "launch_agents",
    }
    assert list(agents.iterdir()) == []
    config = load_jobs_config(repo / "config")
    assert config.model_dump(mode="json", exclude_defaults=True) == (
        _live_shaped_config(repo, state_dir)
    )


def test_a_hung_launchctl_is_the_typed_refusal(monkeypatch) -> None:
    import subprocess

    from hermes_orchestrator import jobs_migration

    def hang(*_args: object, **_kwargs: object) -> object:
        raise subprocess.TimeoutExpired(["/bin/launchctl"], 90)

    monkeypatch.setattr(subprocess, "run", hang)
    with pytest.raises(jobs_migration.JobsMigrationRefused) as refused:
        jobs_migration.run_launchctl(("launchctl", "print", "gui/1/x"))
    assert refused.value.code == "launchctl_bootout_failed"


def test_an_oserror_from_launchctl_is_the_typed_refusal_payload(
    live_root: tuple[Path, Path, Path], capsys, monkeypatch
) -> None:
    """Packet 4(b)/(c): ``subprocess.run`` raising OSError (no
    ``/bin/launchctl``, EPERM) is ``launchctl_bootout_failed`` with its
    registered clearing command, through the production runner."""

    import subprocess

    repo, state_dir, agents = live_root

    def cannot_run(*_args: object, **_kwargs: object) -> object:
        raise PermissionError(1, "Operation not permitted", "/bin/launchctl")

    monkeypatch.setattr(subprocess, "run", cannot_run)
    before = _snapshot(agents, repo / "config")
    assert main(_migrate(state_dir, repo, agents, "--apply")) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["refused"] == "launchctl_bootout_failed"
    assert "could not run" in payload["detail"]
    assert payload["refusal"]["code"] == "launchctl_bootout_failed"
    assert payload["refusal"]["clear"].endswith("tools jobs migrate-launchd --apply")
    assert _snapshot(agents, repo / "config") == before


def test_a_failed_plist_move_is_the_typed_refusal_and_a_rerun_converges(
    live_root: tuple[Path, Path, Path], capsys, monkeypatch
) -> None:
    """Packet 4(b): the retire move raising OSError is the typed refusal,
    not a traceback; the unloaded label's plist stays and the re-run
    (print -> 113) moves it."""

    repo, state_dir, agents = live_root
    fake = _FakeLaunchctl(loaded=(CENSUS_LABEL,))
    monkeypatch.setattr(cli_module, "_jobs_launchctl_runner", fake)
    blocker = state_dir / "jobs" / "launchd-retired"
    blocker.parent.mkdir(parents=True)
    blocker.write_text("not a directory")
    argv = _migrate(state_dir, repo, agents, "--apply")

    assert main(argv) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["refused"] == "launchctl_bootout_failed"
    assert "moving" in payload["detail"]
    assert payload["refusal"]["clear"]
    assert (agents / f"{CENSUS_LABEL}.plist").exists()
    assert not (repo / "config" / "jobs.yaml").exists()

    blocker.unlink()
    assert main(argv) == 0
    capsys.readouterr()
    assert list(agents.iterdir()) == []
    assert (repo / "config" / "jobs.yaml").exists()


# -- INFRA-616: console supervision on its own short cadence -------------------


def test_console_tick_restarts_an_exited_console_without_running_jobs(
    database: Database, tmp_path: Path
) -> None:
    console = ConsoleSupervisionConfig(
        command=(PY, "-c", "raise SystemExit(3)"),
        backoff_initial_seconds=5,
        backoff_max_seconds=60,
    )
    runner = _runner(database, tmp_path, _job(), console=console)
    assert runner.supervises_console is True
    runner.console_tick(now=T0)
    assert _row(database, "console")["run_count"] == 1
    _finish(runner, "console")
    runner.console_tick(now=T0 + timedelta(seconds=1))
    assert _row(database, "console")["last_outcome"] == "exited"
    runner.console_tick(now=T0 + timedelta(seconds=3))  # backing off
    assert _row(database, "console")["run_count"] == 1
    runner.console_tick(now=T0 + timedelta(seconds=7))
    assert _row(database, "console")["run_count"] == 2
    _finish(runner, "console")
    # Console only: the due census job is never started by it.
    assert _row(database, "census") is None


def test_console_tick_never_double_spawns_across_a_replacement(
    database: Database, tmp_path: Path
) -> None:
    # The old console outlives its SIGTERM, holding the grace window open.
    stubborn = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('ignoring' + '-sigterm', flush=True); time.sleep(120)"
    )
    console = ConsoleSupervisionConfig(command=(PY, "-c", stubborn))
    first = _runner(database, tmp_path, console=console)
    first.tick(now=T0)
    old = first.live["console"]
    log = tmp_path / "state" / "jobs" / "console" / "output.log"
    deadline = time.monotonic() + 10
    # (The log also echoes the command line, hence the split literal.)
    while "ignoring-sigterm" not in log.read_text() and time.monotonic() < deadline:
        time.sleep(0.02)

    second = _runner(database, tmp_path, console=console)
    # Before the new daemon's first full tick recovers the previous
    # console, its row is still ``running``: nothing is spawned.
    second.console_tick(now=T0 + timedelta(seconds=1))
    assert _row(database, "console")["run_count"] == 1
    assert "console" not in second.live
    second.tick(now=T0 + timedelta(seconds=2))
    assert _row(database, "console")["last_outcome"] == "replaced"
    # Inside the replacing grace window, while the old one is alive.
    second.console_tick(now=T0 + timedelta(seconds=3))
    assert _row(database, "console")["run_count"] == 1
    assert "console" not in second.live
    os.kill(old.pid, signal.SIGKILL)
    old.popen.wait(timeout=10)  # type: ignore[union-attr]
    second.console_tick(now=T0 + timedelta(seconds=4))
    second.console_tick(now=T0 + timedelta(seconds=5))
    second.tick(now=T0 + timedelta(seconds=6))
    row = _row(database, "console")
    assert (row["last_outcome"], row["run_count"]) == ("running", 2)
    new_pid = second.live["console"].pid
    assert new_pid != old.pid
    os.kill(new_pid, signal.SIGKILL)
    second.live["console"].popen.wait(timeout=10)  # type: ignore[union-attr]


def test_console_tick_is_a_no_op_without_a_console(
    database: Database, tmp_path: Path
) -> None:
    runner = _runner(database, tmp_path, _job())
    assert runner.supervises_console is False
    runner.console_tick(now=T0)
    assert database.scalar("SELECT count(*) FROM background_jobs") == 0


class _TickService:
    def start(self) -> object:
        return None

    def tick(self) -> object:
        return None


def test_the_daemon_polls_the_console_until_it_stops() -> None:
    import asyncio

    calls: list[str] = []

    async def scenario() -> None:
        stop = asyncio.Event()

        def console_tick() -> None:
            calls.append("console")
            if calls.count("console") == 2:
                raise RuntimeError("database is locked")  # skipped, not fatal
            if calls.count("console") >= 4:
                stop.set()

        await cli_module._run_daemon(
            _TickService(),  # type: ignore[arg-type]
            once=False,
            interval=3600,
            shutdown_event=stop,
            background_jobs_tick=lambda: calls.append("tick"),
            console_supervision_tick=console_tick,
            console_poll_seconds=0.01,
        )
        settled = len(calls)
        await asyncio.sleep(0.05)
        # Cancelled with the daemon: no poll after it returned.
        assert len(calls) == settled

    asyncio.run(scenario())
    assert calls[0] == "tick"
    assert calls.count("console") >= 4



def test_a_failing_startup_step_leaves_no_console_poller_running() -> None:
    """INFRA-616 finding 7(a): the poller is created inside the daemon's
    ``try``/``finally``, so a startup step that raises before it (here the
    cmux restore) never leaves a poll task behind."""

    import asyncio

    calls: list[str] = []

    class _BrokenCmux:
        async def reconcile(self) -> None:
            raise RuntimeError("cmux socket refused")

    async def scenario() -> None:
        with pytest.raises(RuntimeError, match="cmux socket refused"):
            await cli_module._run_daemon(
                _TickService(),  # type: ignore[arg-type]
                once=False,
                interval=3600,
                shutdown_event=asyncio.Event(),
                background_jobs_tick=lambda: calls.append("tick"),
                console_supervision_tick=lambda: calls.append("console"),
                console_poll_seconds=0.01,
                cmux_reconciler=_BrokenCmux(),  # type: ignore[arg-type]
            )
        await asyncio.sleep(0.05)
        others = [
            task
            for task in asyncio.all_tasks()
            if task is not asyncio.current_task()
        ]
        assert others == []

    asyncio.run(scenario())
    assert calls == ["tick"]


def test_a_once_daemon_starts_no_console_poller() -> None:
    import asyncio

    calls: list[str] = []
    asyncio.run(
        cli_module._run_daemon(
            _TickService(),  # type: ignore[arg-type]
            once=True,
            interval=1,
            background_jobs_tick=lambda: calls.append("tick"),
            console_supervision_tick=lambda: calls.append("console"),
            console_poll_seconds=0.0,
        )
    )
    assert calls == ["tick", "tick"]


def _locked() -> sqlite3.OperationalError:
    return sqlite3.OperationalError("database is locked")


def test_confirm_startup_retries_a_locked_database_with_bounded_jitter() -> None:
    attempts: list[int] = []
    pauses: list[float] = []
    bounds: list[tuple[float, float]] = []

    def call() -> str:
        attempts.append(1)
        if len(attempts) < 3:
            raise _locked()
        return "confirmed"

    def jitter(low: float, high: float) -> float:
        bounds.append((low, high))
        return (low + high) / 2

    assert (
        cli_module._retry_database_locked(
            call, sleep=pauses.append, jitter=jitter
        )
        == "confirmed"
    )
    assert len(attempts) == 3
    assert bounds == [cli_module.CONSOLE_CONFIRM_RETRY_SECONDS] * 2
    assert pauses == [1.25, 1.25]


def test_confirm_startup_gives_up_after_the_bound() -> None:
    attempts: list[int] = []

    def call() -> str:
        attempts.append(1)
        raise _locked()

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        cli_module._retry_database_locked(call, sleep=lambda _s: None)
    assert len(attempts) == cli_module.CONSOLE_CONFIRM_ATTEMPTS


def test_confirm_startup_never_retries_another_error() -> None:
    attempts: list[int] = []

    def call() -> str:
        attempts.append(1)
        raise sqlite3.OperationalError("no such table: runtime_activations")

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        cli_module._retry_database_locked(call, sleep=lambda _s: None)
    assert attempts == [1]


def test_serve_console_retries_a_locked_confirmation(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The real ``serve-console`` path: a locked confirmation is retried,
    and the retried result still goes through the identity refusal."""

    repo, state_dir = configured_repo
    confirms: list[str] = []

    class _Activator:
        def confirm_startup(self, **kwargs: object) -> object:
            confirms.append(str(kwargs["service"]))
            if len(confirms) == 1:
                raise _locked()
            return None  # a mismatch ...

        def current(self) -> object:
            return object()  # ... against an existing activation

    monkeypatch.setattr(cli_module, "_runtime_activator", lambda *a, **k: _Activator())
    monkeypatch.setattr(cli_module.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        cli_module,
        "run_console",
        lambda *a, **k: pytest.fail("a mismatched console must not serve"),
    )
    code = cli_module.main(
        [
            "--repo-root",
            str(repo),
            "--state-dir",
            str(state_dir),
            "tools",
            "serve-console",
            "--port",
            "0",
        ]
    )
    assert code == 1
    assert confirms == ["console", "console"]
    err = capsys.readouterr().err
    assert "database is locked (attempt 1/4); retrying" in err
    assert "serve-console refuses" in err
