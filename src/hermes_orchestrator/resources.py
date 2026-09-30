"""Read-only host resource sampling and pressure classification."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

import psutil

from hermes_orchestrator.config import PolicyConfig

_GIB = 1024**3

# INFRA-199 Finding 2: resource_samples persist up to
# ``PolicyConfig.resource_sample_retention_hours`` (24h by default) so an
# obsolete green row could otherwise authorize new work long after the
# host state it described has changed. The daemon's tick cadence is tens
# of seconds (``supervisor.Supervisor``'s default ``interval_seconds``),
# so a small multiple of that — minutes, not hours — is the right MVP
# bound: tight enough that a stalled sampler cannot silently keep
# admitting work, loose enough to absorb one or two missed ticks. A
# small, fixed clock-skew allowance (not policy-configurable — it is an
# implementation tolerance, not an operator knob) guards the same check
# against rejecting a genuinely fresh sample over sub-minute clock jitter
# between the sampling process and the reading process.
DEFAULT_RESOURCE_SAMPLE_CLOCK_SKEW = timedelta(seconds=60)


class SampleExecutor(Protocol):
    """The minimal read surface ``read_fresh_sample`` needs.

    Both :class:`~hermes_orchestrator.db.Database` and a raw
    ``sqlite3.Connection`` (as handed to callers inside
    ``Database.transaction()``) satisfy this, so the same freshness
    check can run outside a transaction (an initial snapshot read) and
    again, on the very same connection, inside the atomic transaction
    that consumes it.
    """

    def execute(self, sql: str, parameters: tuple[Any, ...] = ()) -> Any: ...


@dataclass(frozen=True, slots=True)
class FreshSample:
    """One resource sample proven fresh enough to authorize dispatch."""

    pressure: str
    sampled_at: datetime


def read_fresh_sample(
    executor: SampleExecutor,
    *,
    now: datetime,
    max_age: timedelta,
    clock_skew: timedelta = DEFAULT_RESOURCE_SAMPLE_CLOCK_SKEW,
) -> FreshSample | None:
    """Read the newest ``resource_samples`` row, or ``None`` when it
    cannot be trusted to authorize new work right now.

    Fails closed (returns ``None``) when the sample is absent, its
    ``sampled_at`` is unparseable, it is dated more than ``clock_skew``
    into the future, or it is older than ``max_age``. Every one of
    those is a caller signal to refuse dispatch, never to guess at
    current capacity from evidence it cannot trust.
    """

    row = executor.execute(
        "SELECT pressure, sampled_at FROM resource_samples "
        "ORDER BY sampled_at DESC LIMIT 1",
    ).fetchone()
    if row is None:
        return None
    try:
        sampled_at = datetime.fromisoformat(str(row["sampled_at"]))
    except ValueError:
        return None
    sampled_at = (
        sampled_at.replace(tzinfo=UTC)
        if sampled_at.tzinfo is None
        else sampled_at.astimezone(UTC)
    )
    if sampled_at - now > clock_skew:
        return None
    if now - sampled_at > max_age:
        return None
    return FreshSample(pressure=str(row["pressure"]), sampled_at=sampled_at)


@dataclass(frozen=True, slots=True)
class LatestSample:
    """The newest ``resource_samples`` row, however old or degraded.

    Unlike :func:`read_fresh_sample` (which fails closed to ``None`` for
    anything a dispatch decision cannot trust), this reports what the
    table actually holds -- INFRA-595: a stale or red sample must stay
    visible on the read surface, not disappear behind a silent "no
    signal" the way a stalled sampler otherwise would.
    """

    pressure: str
    sampled_at: datetime
    age: timedelta


def latest_resource_sample(
    executor: SampleExecutor, *, now: datetime
) -> LatestSample | None:
    """The newest ``resource_samples`` row's pressure and age, or
    ``None`` when the table is empty or its newest row is unparseable.

    INFRA-595: ``explain``/``board``'s host-pressure block reads this
    (not :func:`read_fresh_sample`) so a degraded *or* stale sample both
    stay visible instead of a stalled sampler silently reading as no
    signal at all.
    """

    row = executor.execute(
        "SELECT pressure, sampled_at FROM resource_samples "
        "ORDER BY sampled_at DESC LIMIT 1",
    ).fetchone()
    if row is None:
        return None
    try:
        sampled_at = datetime.fromisoformat(str(row["sampled_at"]))
    except ValueError:
        return None
    sampled_at = (
        sampled_at.replace(tzinfo=UTC)
        if sampled_at.tzinfo is None
        else sampled_at.astimezone(UTC)
    )
    return LatestSample(
        pressure=str(row["pressure"]), sampled_at=sampled_at, age=now - sampled_at
    )


#: INFRA-477: the kernel's own memory-pressure level, as
#: ``kern.memorystatus_vm_pressure_level`` reports it, mapped onto the
#: strings :class:`~hermes_orchestrator.admission.PressureClassifier`
#: already classifies ("warn" -> yellow, "critical" -> red).
_OS_PRESSURE_LEVELS = {"1": "normal", "2": "warn", "4": "critical"}

def read_os_memory_pressure(
    run: Callable[..., Any] | None = None,
    platform: str | None = None,
) -> str | None:
    """INFRA-477: the macOS memory-pressure level, or ``None``.

    One ``sysctl`` read (measured ``real 0.00`` on the production host).
    ``None`` off macOS, on any error, or on a value the kernel does not
    document -- a missing reading never classifies the host worse.
    """

    # Resolved per call (not bound at import) so the runtime composition
    # can be proven end to end with only the ``sysctl`` output faked.
    if (platform or sys.platform) != "darwin":
        return None
    try:
        completed = (run or subprocess.run)(
            ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return _OS_PRESSURE_LEVELS.get(str(completed.stdout).strip())


#: INFRA-477 critique 06795cef: the kernel level mapped onto the band it
#: implies when the hold reads it live (no fresh sample, or a sample
#: whose only non-memory cause must be told apart from memory).
_KERNEL_BANDS = {"warn": "yellow", "critical": "red"}


def live_os_memory_pressure() -> str | None:
    """INFRA-477: the hold's live kernel read -- the one seam the test
    suite replaces (``tests/conftest.py``) so no hold decision in a test
    depends on the host it runs on."""

    return read_os_memory_pressure()


@dataclass(frozen=True, slots=True)
class HostPressure:
    """INFRA-477: what the child-launch hold sees right now.

    ``pressure`` is the fresh daemon sample's band (``None`` when no
    sample is fresh); ``kernel`` is the live kernel level when the hold
    had to read it (``None`` when it did not, or the read failed);
    ``held`` is the reason new children are held, or ``None``;
    ``disk_low`` names a free-disk floor breach, which never holds
    (holding children frees no disk) but must stay visible.
    """

    pressure: str | None
    kernel: str | None
    held: str | None
    disk_low: str | None


def known_disk_free(disk_free_bytes: Mapping[str, object]) -> list[int]:
    """INFRA-591: the measured free-disk values of one sample, skipping
    unknown (``None``) targets.

    Every disk floor -- the sampler's own classification, the
    calibrated classifier, the child-launch hold and read surfaces --
    takes its minimum over this list, so an unreadable target never
    reads as 0 bytes and never turns the host red by itself.
    """

    return [
        int(value)
        for value in disk_free_bytes.values()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    ]


def _fresh_sample_row(
    executor: SampleExecutor, *, now: datetime, max_age: timedelta
) -> Any | None:
    row = executor.execute(
        "SELECT pressure, sampled_at, available_memory_bytes, disk_json, "
        "load_one, logical_cpus FROM resource_samples "
        "ORDER BY sampled_at DESC LIMIT 1",
    ).fetchone()
    if row is None:
        return None
    try:
        sampled_at = datetime.fromisoformat(str(row["sampled_at"]))
    except ValueError:
        return None
    sampled_at = (
        sampled_at.replace(tzinfo=UTC)
        if sampled_at.tzinfo is None
        else sampled_at.astimezone(UTC)
    )
    if sampled_at - now > DEFAULT_RESOURCE_SAMPLE_CLOCK_SKEW:
        return None
    if now - sampled_at > max_age:
        return None
    return row


def fresh_min_disk_free_gib(
    executor: SampleExecutor | None,
    *,
    now: datetime,
    policy: PolicyConfig | None = None,
) -> float | None:
    """INFRA-610: the smallest known free-disk figure (GiB) of the latest
    FRESH daemon sample -- the same row and freshness window
    :func:`read_host_pressure` reads -- or ``None`` with no fresh sample
    or no readable disk target. Never raises."""

    if executor is None:
        return None
    freshness = timedelta(
        minutes=(policy or PolicyConfig()).resource_sample_freshness_minutes
    )
    try:
        row = _fresh_sample_row(executor, now=now, max_age=freshness)
        if row is None:
            return None
        disks = known_disk_free(json.loads(str(row["disk_json"])))
    except Exception:
        return None
    return min(disks) / _GIB if disks else None


def read_host_pressure(
    executor: SampleExecutor | None,
    *,
    now: datetime,
    policy: PolicyConfig | None = None,
    os_pressure: Callable[[], str | None] | None = None,
) -> HostPressure:
    """INFRA-477: the ONE reading every child-spawn and refill site uses.

    A fresh daemon sample (already classified, hysteresis included)
    reading yellow or red holds new children -- unless the only causes
    are ones holding children cannot relieve: free disk at or below its
    floor, or a load ratio above its configured bound, with available
    memory above its yellow floor and the kernel not at warn/critical.
    Such a state is reported (``disk_low``), never held on.

    No fresh sample (a stalled daemon, none yet, an unreadable or
    future-dated row, no database at all): the kernel level is read
    live instead (one ``sysctl``, measured 0.00 s) and warn/critical
    hold. When that read also fails, nothing holds -- so no held state
    outlives its evidence and nothing is cleared by hand. Running
    children are never affected by this answer.
    """

    read_kernel = os_pressure or (lambda: live_os_memory_pressure())
    freshness = timedelta(
        minutes=(policy or PolicyConfig()).resource_sample_freshness_minutes
    )
    row = None
    if executor is not None:
        try:
            row = _fresh_sample_row(executor, now=now, max_age=freshness)
        except Exception:
            row = None
    if row is None:
        kernel = _safe_kernel(read_kernel)
        band = _KERNEL_BANDS.get(kernel or "")
        held = (
            f"host memory pressure {band} (kernel {kernel}; no fresh daemon "
            "sample)"
            if band
            else None
        )
        return HostPressure(pressure=None, kernel=kernel, held=held, disk_low=None)

    pressure = str(row["pressure"])
    thresholds = (policy or PolicyConfig()).resource_thresholds
    memory_gib = int(row["available_memory_bytes"]) / _GIB
    disk_low = None
    try:
        disks = known_disk_free(json.loads(str(row["disk_json"])))
    except (ValueError, TypeError, AttributeError):
        disks = []
    floor = thresholds.yellow_available_disk_gib
    if disks and floor is not None and min(disks) / _GIB <= floor:
        disk_low = (
            f"free disk {min(disks) / _GIB:.1f} GiB at or below the "
            f"{floor:g} GiB floor"
        )
    load_high = (
        thresholds.yellow_load_ratio is not None
        and int(row["logical_cpus"]) > 0
        and float(row["load_one"]) / int(row["logical_cpus"])
        > thresholds.yellow_load_ratio
    )
    if pressure not in {"yellow", "red"}:
        return HostPressure(
            pressure=pressure, kernel=None, held=None, disk_low=disk_low
        )
    memory_floor = thresholds.yellow_available_memory_gib
    memory_fine = memory_floor is not None and memory_gib > memory_floor
    if (disk_low is not None or load_high) and memory_fine:
        # The band may be disk or load alone: the kernel (read live;
        # the row does not store it) decides whether memory joins it.
        kernel = _safe_kernel(read_kernel)
        band = _KERNEL_BANDS.get(kernel or "")
        return HostPressure(
            pressure=pressure,
            kernel=kernel,
            held=f"host memory pressure {band} (kernel {kernel})" if band else None,
            disk_low=disk_low,
        )
    return HostPressure(
        pressure=pressure,
        kernel=None,
        held=f"host memory pressure {pressure}",
        disk_low=disk_low,
    )


def _safe_kernel(read: Callable[[], str | None]) -> str | None:
    try:
        return read()
    except Exception:
        return None


def host_pressure_hold(
    executor: SampleExecutor | None,
    *,
    now: datetime,
    policy: PolicyConfig | None = None,
    os_pressure: Callable[[], str | None] | None = None,
) -> str | None:
    """INFRA-477: why new children are held right now, or ``None``
    (:func:`read_host_pressure`'s ``held``)."""

    return read_host_pressure(
        executor, now=now, policy=policy, os_pressure=os_pressure
    ).held


class PressureLevel(StrEnum):
    """Resource admission band."""

    UNKNOWN = "unknown"
    GREEN = "green"
    YELLOW = "yellow"
    RED = "red"


@dataclass(frozen=True, slots=True)
class ResourceSnapshot:
    """One bounded observation of host capacity."""

    sampled_at: datetime
    pressure: PressureLevel
    can_admit: bool
    available_memory_bytes: int
    total_memory_bytes: int
    swap_used_bytes: int
    load_one: float
    logical_cpus: int
    disk_free_bytes: dict[str, int | None]
    managed_rss_bytes: int
    memory_pressure: str | None = None
    admission_max_priority: int | None = None
    pressure_reasons: tuple[str, ...] = ()


class PsutilLike(Protocol):
    def virtual_memory(self) -> Any: ...

    def swap_memory(self) -> Any: ...

    def getloadavg(self) -> tuple[float, float, float]: ...

    def cpu_count(self, logical: bool = True) -> int | None: ...


class DiskUsageLike(Protocol):
    free: int


def _utc_now() -> datetime:
    return datetime.now(UTC)


def bound_process_rss(
    database: SampleExecutor,
    *,
    process_iter: Callable[[], Iterable[Any]] = psutil.process_iter,
    daemon_pid: int | None = None,
) -> int:
    """Measure the daemon and Claude trees bound to current project cells."""

    active_states = ("starting", "active", "handoff_required", "paused")
    placeholders = ",".join("?" for _ in active_states)
    rows = database.execute(
        f"SELECT session_id FROM project_cells WHERE state IN ({placeholders}) "
        "AND session_id IS NOT NULL",
        active_states,
    ).fetchall()
    sessions = {str(row["session_id"]) for row in rows}
    daemon_pid = os.getpid() if daemon_pid is None else daemon_pid
    try:
        processes = tuple(process_iter())
    except (OSError, psutil.Error):
        return 0

    roots: list[Any] = []
    for process in processes:
        try:
            command = tuple(str(part) for part in process.cmdline())
            is_bound_lead = any(
                command[index] in {"--resume", "--session-id"}
                and command[index + 1] in sessions
                for index in range(len(command) - 1)
            )
            if int(process.pid) == daemon_pid or is_bound_lead:
                roots.append(process)
        except (OSError, psutil.Error):
            continue

    total = 0
    seen: set[int] = set()
    for root in roots:
        try:
            members = (root, *root.children(recursive=True))
        except (OSError, psutil.Error):
            members = (root,)
        for member in members:
            try:
                pid = int(member.pid)
                if pid not in seen:
                    total += int(member.memory_info().rss)
                    seen.add(pid)
            except (OSError, psutil.Error):
                continue
    return total


class ResourceSampler:
    """Collect host metrics without changing processes or repositories."""

    def __init__(
        self,
        psutil_module: PsutilLike = psutil,
        policy: PolicyConfig | None = None,
        repository_paths: Mapping[str, Path] | None = None,
        disk_usage: Callable[[Path], DiskUsageLike] = shutil.disk_usage,
        managed_rss: Callable[[], int] = lambda: 0,
        now: Callable[[], datetime] = _utc_now,
        memory_pressure: Callable[[], str | None] | None = None,
        classifier: Any | None = None,
    ) -> None:
        self._psutil = psutil_module
        self._policy = policy or PolicyConfig()
        self._repository_paths = dict(repository_paths or {})
        self._disk_usage = disk_usage
        self._managed_rss = managed_rss
        self._now = now
        self._memory_pressure = memory_pressure or (lambda: None)
        # The calibrated classifier (admission.PressureClassifier) owns the
        # bands and hysteresis; the sampler only measures.
        self._classifier = classifier
        self._previous: ResourceSnapshot | None = None

    def _free_bytes(self, path: Path) -> int | None:
        """Free bytes on the filesystem holding one sampling target.

        INFRA-591: a target that cannot be read (a project path that
        went missing, a worktree removed mid-flight) is *unknown* --
        ``None``, stored as JSON ``null`` -- never ``0``. Recording 0
        read as "no free disk" and turned the whole host red for a
        folder that simply was not there; an unknown target is instead
        ignored by every disk floor (:func:`known_disk_free`), and the
        missing project itself is held by its own path pause
        (``ProjectPauses.reconcile_project_paths``). Never raises, so a
        vanished target cannot crash the daemon's tick.
        """

        try:
            return int(self._disk_usage(path).free)
        except OSError:
            return None

    def sample(self) -> ResourceSnapshot:
        """Read current resource measurements and classify admission pressure."""

        memory = self._psutil.virtual_memory()
        swap = self._psutil.swap_memory()
        disk_free = {
            alias: self._free_bytes(path)
            for alias, path in self._repository_paths.items()
        }
        measured = ResourceSnapshot(
            sampled_at=self._now().astimezone(UTC),
            pressure=PressureLevel.UNKNOWN,
            can_admit=False,
            available_memory_bytes=int(memory.available),
            total_memory_bytes=int(memory.total),
            swap_used_bytes=int(swap.used),
            load_one=float(self._psutil.getloadavg()[0]),
            logical_cpus=int(self._psutil.cpu_count(logical=True) or 1),
            disk_free_bytes=disk_free,
            managed_rss_bytes=int(self._managed_rss()),
            memory_pressure=self._memory_pressure(),
        )
        if self._classifier is not None:
            decision = self._classifier.observe(measured, previous=self._previous)
            snapshot = replace(
                measured,
                pressure=decision.level,
                can_admit=decision.can_admit,
                admission_max_priority=decision.admission_max_priority,
                pressure_reasons=tuple(decision.reasons),
            )
        else:
            pressure = self._classify(int(memory.available), disk_free)
            snapshot = replace(
                measured,
                pressure=pressure,
                can_admit=pressure is PressureLevel.GREEN,
                admission_max_priority=4 if pressure is PressureLevel.GREEN else None,
            )
        self._previous = measured
        return snapshot

    def _classify(
        self,
        available_memory_bytes: int,
        disk_free_bytes: Mapping[str, int | None],
    ) -> PressureLevel:
        thresholds = self._policy.resource_thresholds
        values = (
            thresholds.yellow_available_memory_gib,
            thresholds.red_available_memory_gib,
            thresholds.yellow_available_disk_gib,
            thresholds.red_available_disk_gib,
        )
        if not thresholds.calibrated or any(value is None for value in values):
            return PressureLevel.UNKNOWN

        available_memory_gib = available_memory_bytes / _GIB
        known = known_disk_free(disk_free_bytes)
        minimum_disk_gib = min(known) / _GIB if known else float("inf")
        if (
            available_memory_gib <= thresholds.red_available_memory_gib
            or minimum_disk_gib <= thresholds.red_available_disk_gib
        ):
            return PressureLevel.RED
        if (
            available_memory_gib <= thresholds.yellow_available_memory_gib
            or minimum_disk_gib <= thresholds.yellow_available_disk_gib
        ):
            return PressureLevel.YELLOW
        return PressureLevel.GREEN
