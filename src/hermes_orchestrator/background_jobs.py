"""The daemon's job table and console supervision (INFRA-559).

The daemon is the one background system. ``config/jobs.yaml`` (optional;
absent means no jobs and no console) lists scheduled jobs -- name,
command argv, an interval or a daily local time, a timeout -- and,
opt-in, the operations console to supervise. :class:`JobRunner.tick` is
composed into the daemon's maintenance pass as one zero-argument call per
tick that never blocks. INFRA-439's token-cost snapshot is one of its jobs
(``token-cost``, produced by ``jobs migrate-launchd``), not an in-process
daemon call.

* A due job is claimed durably first (``next_run_at`` advanced and
  ``run_count`` bumped in one compare-and-set), then spawned as a child
  in its own session with its output appended to
  ``<state_dir>/jobs/<name>/output.log``. A restart therefore never
  double-runs a slot, and a daemon that was down across a slot runs it
  once when it comes back.
* Each tick polls live children without waiting. A child past its
  deadline has its process group killed, and the run is recorded
  ``timed_out``; the tick never waits for it to die.
* The console is spawned in the daemon's own process group (so launchd
  stopping the daemon stops it too) and restarted with exponential
  backoff when it exits.
* A restarted daemon adopts a scheduled child that is still running
  (same pid and creation time) and keeps enforcing its deadline; it
  stops a console left by the previous daemon so its own generation
  starts one (runtime activation verifies ``console.started`` on the new
  generation).

The ``board`` and ``explain job`` read model lives here too
(:func:`read_job_rows`), over the same read-only connection those
commands already use.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from hermes_orchestrator.db import Database

JOBS_CONFIG_FILENAME = "jobs.yaml"
CONSOLE_JOB_NAME = "console"
#: INFRA-616: how often the daemon polls the console between
#: maintenance passes (:meth:`JobRunner.console_tick`).
CONSOLE_POLL_SECONDS = 2.0
LOG_FILENAME = "output.log"
#: The log is rotated once (to ``output.log.1``) when a run starts and it
#: has grown past this.
LOG_ROTATE_BYTES = 5 * 1024 * 1024
#: A console that stayed up this long is healthy again: its next exit
#: restarts at the initial backoff.
CONSOLE_STABLE_SECONDS = 300
#: Grace between SIGTERM and SIGKILL for a console left by a previous
#: daemon.
REPLACE_GRACE_SECONDS = 10

_NAME = r"^[a-z0-9][a-z0-9-]{0,62}$"
_DAILY = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])$")


# -- configuration -------------------------------------------------------------


class BackgroundJobConfig(BaseModel):
    """One scheduled job: exactly one of ``interval_seconds``/``daily_at``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=_NAME)
    command: tuple[str, ...] = Field(min_length=1)
    interval_seconds: int | None = Field(default=None, ge=60)
    #: Local wall-clock ``HH:MM``.
    daily_at: str | None = None
    timeout_seconds: int = Field(gt=0)
    working_directory: str | None = None
    environment: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _one_schedule(self) -> BackgroundJobConfig:
        if (self.interval_seconds is None) == (self.daily_at is None):
            raise ValueError(
                f"job {self.name!r} needs exactly one of interval_seconds "
                "or daily_at"
            )
        if self.daily_at is not None and not _DAILY.fullmatch(self.daily_at):
            raise ValueError(f"job {self.name!r} daily_at must be HH:MM")
        if self.name == CONSOLE_JOB_NAME:
            raise ValueError(f"job name {CONSOLE_JOB_NAME!r} is reserved")
        return self

    @property
    def schedule(self) -> str:
        if self.interval_seconds is not None:
            return f"interval:{self.interval_seconds}"
        return f"daily:{self.daily_at}"


class ConsoleSupervisionConfig(BaseModel):
    """The opt-in supervised operations console (``serve-console``)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    command: tuple[str, ...] = Field(min_length=1)
    working_directory: str | None = None
    environment: dict[str, str] = Field(default_factory=dict)
    backoff_initial_seconds: int = Field(default=5, ge=1)
    backoff_max_seconds: int = Field(default=300, ge=1)


class JobsConfig(BaseModel):
    """``config/jobs.yaml``. Empty (the default) runs nothing."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    jobs: tuple[BackgroundJobConfig, ...] = ()
    console: ConsoleSupervisionConfig | None = None

    @model_validator(mode="after")
    def _unique_names(self) -> JobsConfig:
        names = [job.name for job in self.jobs]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError("duplicate job names: " + ", ".join(duplicates))
        return self

    @property
    def empty(self) -> bool:
        return not self.jobs and self.console is None


class JobsConfigError(ValueError):
    """``config/jobs.yaml`` exists but does not validate."""


def load_jobs_config(config_dir: Path) -> JobsConfig:
    """Load ``<config_dir>/jobs.yaml``; an absent file is the empty table."""

    path = config_dir / JOBS_CONFIG_FILENAME
    if not path.exists():
        return JobsConfig()
    try:
        with path.open(encoding="utf-8") as stream:
            document = yaml.safe_load(stream)
        return JobsConfig.model_validate(document or {})
    except (OSError, yaml.YAMLError, ValueError) as error:
        raise JobsConfigError(
            f"{path}: {' '.join(str(error).split())}"
        ) from error


def jobs_config_document(config: JobsConfig) -> dict[str, Any]:
    """The YAML document for ``config`` (defaults omitted)."""

    return config.model_dump(mode="json", exclude_defaults=True)


# -- schedule ------------------------------------------------------------------


def next_run_after(
    job: BackgroundJobConfig, after: datetime, *, tz: tzinfo | None = None
) -> datetime:
    """When ``job`` is next due after a run that started at ``after``.

    Interval: ``after + interval``. Daily: the first local ``HH:MM``
    strictly after ``after`` (``tz`` ``None`` is the host's local zone).
    """

    if job.interval_seconds is not None:
        return after + timedelta(seconds=job.interval_seconds)
    assert job.daily_at is not None
    hour, minute = (int(part) for part in job.daily_at.split(":"))
    local = after.astimezone(tz)
    for offset in range(3):
        day = local.date() + timedelta(days=offset)
        naive = datetime.combine(day, time(hour, minute))
        candidate = (
            naive.replace(tzinfo=tz) if tz is not None else naive.astimezone()
        )
        if candidate > after:
            return candidate.astimezone(UTC)
    raise AssertionError("unreachable: a daily time recurs within 3 days")


def first_run_at(
    job: BackgroundJobConfig, now: datetime, *, tz: tzinfo | None = None
) -> datetime:
    """A job never run before: an interval job is due now; a daily job
    waits for its next wall-clock time."""

    if job.interval_seconds is not None:
        return now
    return next_run_after(job, now, tz=tz)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _parse(stamp: str | None) -> datetime | None:
    if stamp is None:
        return None
    moment = datetime.fromisoformat(stamp)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


# -- process identity ----------------------------------------------------------


# The (pid, create_time) identity is ``processes.PsutilProcessInfo``'s,
# the one every other harness process check uses (imported lazily:
# ``processes`` imports ``db``, which this config-time module must not).


def _kill_group(pid: int) -> None:
    """SIGKILL the job's process group (its leader is ``pid``: jobs run in
    their own session), falling back to the leader alone."""

    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        with suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)


def _kill_leftover_group(pgid: int) -> None:
    """SIGKILL whatever is left in a job's group after its leader exited.

    Never falls back to a plain ``kill``: the leader's pid is free now and
    may belong to an unrelated process. A group id cannot be reused while
    any member of the group is alive, so ``killpg`` only reaches the
    job's own leftovers (``ESRCH`` when there are none)."""

    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)


# -- runner --------------------------------------------------------------------


Spawn = Callable[..., subprocess.Popen[bytes]]


@dataclass(slots=True)
class _Live:
    name: str
    run: int
    pid: int
    created: float | None
    deadline: datetime | None
    popen: subprocess.Popen[bytes] | None
    started: datetime


class JobRunner:
    """Runs due jobs and supervises the console; one :meth:`tick` per
    daemon maintenance pass. Holds only process handles in memory:
    everything a restart needs is durable in ``background_jobs``."""

    def __init__(
        self,
        database: Database,
        *,
        config: JobsConfig,
        state_dir: Path,
        spawn: Spawn = subprocess.Popen,
        tz: tzinfo | None = None,
        log: Callable[[str], None] | None = None,
        process_info: Any = None,
    ) -> None:
        if process_info is None:
            from hermes_orchestrator.processes import PsutilProcessInfo

            process_info = PsutilProcessInfo()
        self._process_info = process_info
        self._database = database
        self._config = config
        self._jobs = {job.name: job for job in config.jobs}
        self._state_dir = state_dir
        self._spawn = spawn
        self._tz = tz
        self._log = log or (lambda _line: None)
        self._live: dict[str, _Live] = {}
        self._reaping: list[subprocess.Popen[bytes]] = []
        #: A console left by a previous daemon: (pid, created, SIGTERM at).
        self._replacing: tuple[int, float | None, datetime] | None = None

    @property
    def live(self) -> Mapping[str, _Live]:
        return self._live

    # -- the tick ---------------------------------------------------------

    def tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        self._reap()
        for name in list(self._live):
            if name == CONSOLE_JOB_NAME:
                continue
            self._poll_scheduled(self._live[name], now)
        # Every tick, not once per daemon start: a ``running`` row this
        # runner does not track -- left by a previous daemon, or by a
        # settle/pid-record write of this one that failed (a busy
        # database) -- is adopted or settled here, so no row can wedge
        # its job until the next restart.
        self._recover(now)
        for job in self._config.jobs:
            if job.name not in self._live:
                self._maybe_run(job, now)
        if self._config.console is not None:
            self._supervise_console(self._config.console, now)

    @property
    def supervises_console(self) -> bool:
        return self._config.console is not None

    def console_tick(self, now: datetime | None = None) -> None:
        """INFRA-616: console supervision alone, polled every
        :data:`CONSOLE_POLL_SECONDS` by the daemon between maintenance
        passes, so a console that exited -- or a previous daemon's
        console that finished stopping -- is restarted within seconds
        instead of a maintenance interval later.

        Same event-loop thread and same in-memory state as :meth:`tick`,
        so the two never interleave, and never a second spawn: a
        ``running`` row (this runner's live child, or a previous
        daemon's console :meth:`tick` has not yet recovered) or a
        pending ``replacing`` grace window both return without spawning,
        and the spawn itself is still the durable compare-and-set claim.
        """

        if self._config.console is None:
            return
        now = now or datetime.now(UTC)
        self._reap()
        self._supervise_console(self._config.console, now)

    # -- restart recovery -------------------------------------------------

    def _alive(self, pid: int | None, created: float | None) -> bool:
        if pid is None or created is None:
            return False
        return bool(self._process_info.is_running(int(pid), float(created)))

    def _recover(self, now: datetime) -> None:
        rows = self._database.execute(
            "SELECT name, kind, run_count, running_pid, running_pid_created, "
            "running_deadline_at, last_started_at FROM background_jobs "
            "WHERE last_outcome = 'running'"
        ).fetchall()
        for row in rows:
            name = str(row["name"])
            if name in self._live:
                continue
            run = int(row["run_count"])
            pid = row["running_pid"]
            created = row["running_pid_created"]
            alive = self._alive(pid, created)
            if row["kind"] == "supervised":
                if alive:
                    with suppress(ProcessLookupError, PermissionError):
                        os.kill(int(pid), signal.SIGTERM)
                    self._replacing = (int(pid), created, now)
                    self._log(f"job {name}: stopping previous console pid {pid}")
                self._settle(name, run, "replaced" if alive else "lost", None, now)
                continue
            if name not in self._jobs:
                # No longer configured: never adopted, never re-run.
                self._settle(name, run, "lost", None, now)
                continue
            if alive:
                self._live[name] = _Live(
                    name=name,
                    run=run,
                    pid=int(pid),
                    created=created,
                    deadline=_parse(row["running_deadline_at"]),
                    popen=None,
                    started=_parse(row["last_started_at"]) or now,
                )
                self._log(f"job {name}: adopted run {run} pid {pid}")
            else:
                self._settle(name, run, "lost", None, now)
                self._log(f"job {name}: run {run} lost (untracked, not alive)")

    # -- scheduled jobs ---------------------------------------------------

    def _poll_scheduled(self, live: _Live, now: datetime) -> None:
        if live.popen is not None:
            code = live.popen.poll()
            if code is not None:
                # A leader that exited may leave its own children behind
                # in its group; they die with the run.
                _kill_leftover_group(live.pid)
                del self._live[live.name]
                self._settle(live.name, live.run, "exited", code, now)
                return
        elif not self._alive(live.pid, live.created):
            _kill_leftover_group(live.pid)
            del self._live[live.name]
            self._settle(live.name, live.run, "lost", None, now)
            return
        if live.deadline is not None and now >= live.deadline:
            _kill_group(live.pid)
            del self._live[live.name]
            if live.popen is not None:
                self._reaping.append(live.popen)
            self._settle(live.name, live.run, "timed_out", None, now)
            self._log(f"job {live.name}: run {live.run} killed at its timeout")

    def _maybe_run(self, job: BackgroundJobConfig, now: datetime) -> None:
        row = self._ensure_row(job, now)
        if row["last_outcome"] == "running":
            # Only reachable when the row was claimed after this tick's
            # recovery pass (another writer); the next tick handles it.
            return
        due = _parse(row["next_run_at"])
        if due is None or due > now:
            return
        run = int(row["run_count"]) + 1
        deadline = now + timedelta(seconds=job.timeout_seconds)
        with self._database.transaction() as connection:
            claimed = connection.execute(
                "UPDATE background_jobs SET last_outcome = 'running', "
                "run_count = ?, last_started_at = ?, last_finished_at = NULL, "
                "last_exit_status = NULL, next_run_at = ?, "
                "running_deadline_at = ?, updated_at = ? "
                "WHERE name = ? AND run_count = ? AND next_run_at = ? "
                "AND coalesce(last_outcome, '') != 'running'",
                (
                    run,
                    _stamp(now),
                    _stamp(next_run_after(job, now, tz=self._tz)),
                    _stamp(deadline),
                    _stamp(now),
                    job.name,
                    run - 1,
                    row["next_run_at"],
                ),
            ).rowcount
        if claimed != 1:
            return
        popen = self._start(
            job.name,
            run,
            job.command,
            job.working_directory,
            job.environment,
            now,
            new_session=True,
        )
        if popen is None:
            return
        self._live[job.name] = _Live(
            name=job.name,
            run=run,
            pid=popen.pid,
            created=self._record_pid(job.name, run, popen, group=True),
            deadline=deadline,
            popen=popen,
            started=now,
        )

    def _ensure_row(self, job: BackgroundJobConfig, now: datetime) -> Any:
        row = self._row(job.name)
        if row is None:
            with self._database.transaction() as connection:
                connection.execute(
                    "INSERT OR IGNORE INTO background_jobs(name, kind, schedule, "
                    "next_run_at, updated_at) VALUES (?, 'scheduled', ?, ?, ?)",
                    (
                        job.name,
                        job.schedule,
                        _stamp(first_run_at(job, now, tz=self._tz)),
                        _stamp(now),
                    ),
                )
        elif row["schedule"] != job.schedule:
            last = _parse(row["last_started_at"])
            due = (
                first_run_at(job, now, tz=self._tz)
                if last is None
                else next_run_after(job, last, tz=self._tz)
            )
            with self._database.transaction() as connection:
                connection.execute(
                    "UPDATE background_jobs SET schedule = ?, next_run_at = ?, "
                    "updated_at = ? WHERE name = ? AND schedule = ?",
                    (job.schedule, _stamp(due), _stamp(now), job.name, row["schedule"]),
                )
        return self._row(job.name)

    # -- console supervision ----------------------------------------------

    def _supervise_console(
        self, console: ConsoleSupervisionConfig, now: datetime
    ) -> None:
        live = self._live.get(CONSOLE_JOB_NAME)
        if live is not None:
            assert live.popen is not None
            code = live.popen.poll()
            if code is None:
                return
            del self._live[CONSOLE_JOB_NAME]
            self._settle(CONSOLE_JOB_NAME, live.run, "exited", code, now)
            self._console_backoff(console, live, now)
            self._log(f"job console: exited {code}; restart backs off")
            return
        if self._replacing is not None:
            pid, created, since = self._replacing
            if self._alive(pid, created):
                if now - since >= timedelta(seconds=REPLACE_GRACE_SECONDS):
                    _kill_group_member(pid)
                return
            self._replacing = None
        row = self._row(CONSOLE_JOB_NAME)
        if row is None:
            with self._database.transaction() as connection:
                connection.execute(
                    "INSERT OR IGNORE INTO background_jobs(name, kind, schedule, "
                    "next_run_at, updated_at) VALUES (?, 'supervised', "
                    "'supervised', NULL, ?)",
                    (CONSOLE_JOB_NAME, _stamp(now)),
                )
            row = self._row(CONSOLE_JOB_NAME)
        due = _parse(row["next_run_at"])
        if row["last_outcome"] == "running" or (due is not None and due > now):
            return
        run = int(row["run_count"]) + 1
        with self._database.transaction() as connection:
            claimed = connection.execute(
                "UPDATE background_jobs SET last_outcome = 'running', "
                "run_count = ?, last_started_at = ?, last_finished_at = NULL, "
                "last_exit_status = NULL, next_run_at = NULL, updated_at = ? "
                "WHERE name = ? AND run_count = ? "
                "AND coalesce(last_outcome, '') != 'running'",
                (run, _stamp(now), _stamp(now), CONSOLE_JOB_NAME, run - 1),
            ).rowcount
        if claimed != 1:
            return
        popen = self._start(
            CONSOLE_JOB_NAME,
            run,
            console.command,
            console.working_directory,
            console.environment,
            now,
            new_session=False,
        )
        if popen is None:
            failed = _Live(CONSOLE_JOB_NAME, run, 0, None, None, None, now)
            self._console_backoff(console, failed, now)
            return
        self._live[CONSOLE_JOB_NAME] = _Live(
            name=CONSOLE_JOB_NAME,
            run=run,
            pid=popen.pid,
            created=self._record_pid(CONSOLE_JOB_NAME, run, popen, group=False),
            deadline=None,
            popen=popen,
            started=now,
        )

    def _console_backoff(
        self, console: ConsoleSupervisionConfig, live: _Live, now: datetime
    ) -> None:
        row = self._row(CONSOLE_JOB_NAME)
        failures = 0 if row is None else int(row["consecutive_failures"])
        if now - live.started >= timedelta(seconds=CONSOLE_STABLE_SECONDS):
            failures = 0
        failures += 1
        delay = min(
            console.backoff_max_seconds,
            console.backoff_initial_seconds * 2 ** min(failures - 1, 20),
        )
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE background_jobs SET consecutive_failures = ?, "
                "next_run_at = ?, updated_at = ? WHERE name = ? AND run_count = ?",
                (
                    failures,
                    _stamp(now + timedelta(seconds=delay)),
                    _stamp(now),
                    CONSOLE_JOB_NAME,
                    live.run,
                ),
            )

    # -- shared -----------------------------------------------------------

    def _start(
        self,
        name: str,
        run: int,
        command: Sequence[str],
        working_directory: str | None,
        environment: Mapping[str, str],
        now: datetime,
        *,
        new_session: bool,
    ) -> subprocess.Popen[bytes] | None:
        handle: IO[bytes] | None = None
        try:
            handle = open_job_log(self._state_dir, name)
            handle.write(
                f"=== {name} run {run} started {_stamp(now)}: "
                f"{' '.join(command)}\n".encode()
            )
            handle.flush()
            popen = self._spawn(
                list(command),
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                cwd=working_directory,
                env={**os.environ, **environment},
                start_new_session=new_session,
                close_fds=True,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            self._settle(name, run, "spawn_failed", None, now)
            self._log(f"job {name}: run {run} failed to spawn: {error}")
            return None
        finally:
            if handle is not None:
                handle.close()
        return popen

    def _record_pid(
        self, name: str, run: int, popen: subprocess.Popen[bytes], *, group: bool
    ) -> float | None:
        """Record the child's identity; if that write fails, the child is
        killed (its whole group for a scheduled job; the console shares
        the daemon's group, so only its own tree) before the error propagates.
        The row stays ``running`` with no pid, and the next tick's
        recovery settles it ``lost`` -- an untracked, untimed child is
        never left behind."""

        created = self._process_info.create_time(popen.pid)
        try:
            with self._database.transaction() as connection:
                connection.execute(
                    "UPDATE background_jobs SET running_pid = ?, "
                    "running_pid_created = ? WHERE name = ? AND run_count = ? "
                    "AND last_outcome = 'running'",
                    (popen.pid, created, name, run),
                )
        except BaseException:
            if group:
                _kill_group(popen.pid)
            else:
                _kill_group_member(popen.pid)
            self._reaping.append(popen)
            raise
        return created

    def _settle(
        self,
        name: str,
        run: int,
        outcome: str,
        exit_status: int | None,
        now: datetime,
    ) -> None:
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE background_jobs SET last_outcome = ?, "
                "last_exit_status = ?, last_finished_at = ?, running_pid = NULL, "
                "running_pid_created = NULL, running_deadline_at = NULL, "
                "updated_at = ? WHERE name = ? AND run_count = ? "
                "AND last_outcome = 'running'",
                (outcome, exit_status, _stamp(now), _stamp(now), name, run),
            )

    def _reap(self) -> None:
        self._reaping = [popen for popen in self._reaping if popen.poll() is None]

    def _row(self, name: str) -> Any:
        return self._database.execute(
            "SELECT * FROM background_jobs WHERE name = ?", (name,)
        ).fetchone()


def _kill_group_member(pid: int) -> None:
    """SIGKILL ``pid`` and its descendants (``uv run`` does not forward it)."""
    import psutil

    with suppress(psutil.Error):
        leader = psutil.Process(pid)
        for member in [*leader.children(recursive=True), leader]:
            with suppress(psutil.Error):
                member.kill()


def job_log_dir(state_dir: Path, name: str) -> Path:
    return state_dir / "jobs" / name


def open_job_log(state_dir: Path, name: str) -> IO[bytes]:
    """Append handle on ``<state_dir>/jobs/<name>/output.log``, rotated
    once to ``output.log.1`` past :data:`LOG_ROTATE_BYTES`."""

    directory = job_log_dir(state_dir, name)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / LOG_FILENAME
    try:
        if path.stat().st_size > LOG_ROTATE_BYTES:
            path.replace(directory / f"{LOG_FILENAME}.1")
    except FileNotFoundError:
        pass
    return path.open("ab")


# -- read model (board / explain job) ------------------------------------------


@dataclass(frozen=True, slots=True)
class JobRow:
    name: str
    kind: str
    schedule: str
    last_started_at: str | None
    last_finished_at: str | None
    last_outcome: str | None
    last_exit_status: int | None
    next_run_at: str | None
    run_count: int
    running_pid: int | None
    log_path: str | None
    #: ``False`` when ``config/jobs.yaml`` no longer names this job (or is
    #: missing or invalid): the row is history, not a live schedule.
    configured: bool = True

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def unconfigured_rows_note(config_dir: Path, rows: Sequence[object]) -> str | None:
    """The note ``board`` and the dashboard print when job rows exist but
    ``<config_dir>/jobs.yaml`` is absent (INFRA-559 follow-up). An absent
    jobs.yaml is not an error on its own -- no jobs is a valid setup --
    only when stale rows are left with nothing to compare them against."""

    path = config_dir / JOBS_CONFIG_FILENAME
    if rows and not path.exists():
        return f"{path} absent; rows below are not configured"
    return None


def configured_job_names(config_dir: Path) -> tuple[frozenset[str], str | None]:
    """The job names ``<config_dir>/jobs.yaml`` configures (``console``
    included when supervised), and the load error when it is invalid --
    the same file and validation the daemon reads at start."""

    try:
        config = load_jobs_config(config_dir)
    except JobsConfigError as error:
        return frozenset(), str(error)
    names = {job.name for job in config.jobs}
    if config.console is not None:
        names.add(CONSOLE_JOB_NAME)
    return frozenset(names), None


def read_job_rows(
    reader: Any,
    *,
    state_dir: Path | None = None,
    configured: frozenset[str] | None = None,
) -> tuple[JobRow, ...]:
    """Every ``background_jobs`` row -- the one representation of job
    state. With ``configured``, a row whose name is not in it is marked
    ``configured=False``."""

    return tuple(
        JobRow(
            name=str(row["name"]),
            kind=str(row["kind"]),
            schedule=str(row["schedule"]),
            last_started_at=row["last_started_at"],
            last_finished_at=row["last_finished_at"],
            last_outcome=row["last_outcome"],
            last_exit_status=row["last_exit_status"],
            next_run_at=row["next_run_at"],
            run_count=int(row["run_count"]),
            running_pid=row["running_pid"],
            log_path=(
                None
                if state_dir is None
                else str(job_log_dir(state_dir, str(row["name"])) / LOG_FILENAME)
            ),
            configured=configured is None or str(row["name"]) in configured,
        )
        for row in reader.execute(
            "SELECT name, kind, schedule, last_started_at, last_finished_at, "
            "last_outcome, last_exit_status, next_run_at, run_count, "
            "running_pid FROM background_jobs ORDER BY name"
        ).fetchall()
    )


def render_job(row: JobRow) -> str:
    status = row.last_outcome or "never run"
    if row.last_outcome == "exited":
        status = f"exited {row.last_exit_status}"
    elif row.last_outcome == "running" and row.running_pid is not None:
        status = f"running pid {row.running_pid}"
    line = (
        f"  {row.name} [{row.schedule}] last={row.last_started_at or '-'} "
        f"status={status} next={row.next_run_at or '-'}"
    )
    if not row.configured:
        line += " (not configured in config/jobs.yaml)"
    return line


def render_jobs(rows: Sequence[JobRow], *, error: str | None = None) -> str:
    lines = [f"Jobs ({len(rows)})"]
    if error is not None:
        lines.append(f"  jobs_error: {error}")
    lines.extend(render_job(row) for row in rows)
    # INFRA-559 follow-up: the daemon only reads jobs.yaml once at start,
    # so a row shown here as unconfigured (or an error above) reflects
    # what it loaded then, not a file edited since -- a restart is the
    # only way for either to clear.
    if error is not None or any(not row.configured for row in rows):
        lines.append(
            "  (the daemon reads jobs.yaml at start; restart it to pick up edits)"
        )
    return "\n".join(lines)
