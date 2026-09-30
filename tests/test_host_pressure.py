"""INFRA-477: host memory pressure holds new children, never running ones.

Every scenario injects the pressure reading at the ONE boundary where
production reads it -- the OS reader handed to ``ResourceSampler`` (and,
for the reader itself, the ``sysctl`` runner) -- and lets the real
classifier, the real ``OrchestratorService.tick`` persistence, the real
``subagent-gate`` CLI entry, the real child-completion refill and the
real slot-refill sweep decide. Nothing fakes the decision.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_orchestrator.admission import PressureClassifier
from hermes_orchestrator.cli import main
from hermes_orchestrator.command_permits import CommandPermits
from hermes_orchestrator.config import PolicyConfig, ResourcePolicy
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_children import LeadChildTracker
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.resources import (
    PressureLevel,
    ResourceSampler,
    host_pressure_hold,
    read_os_memory_pressure,
)
from hermes_orchestrator.scheduler import Scheduler
from hermes_orchestrator.service import OrchestratorService

_GIB = 1024**3
SESSION = "11111111-2222-4333-8444-555555555555"

POLICY = PolicyConfig(
    resource_thresholds=ResourcePolicy(
        calibrated=True,
        yellow_available_memory_gib=6.0,
        red_available_memory_gib=4.0,
        yellow_available_disk_gib=12.0,
        red_available_disk_gib=8.0,
    )
)


class _AmplePsutil:
    """Plenty of memory by the GiB floors: only the OS level can say
    otherwise (the crash shape: 'available' read green while the
    kernel was already warning)."""

    def virtual_memory(self) -> SimpleNamespace:
        return SimpleNamespace(available=12 * _GIB, total=24 * _GIB)

    def swap_memory(self) -> SimpleNamespace:
        return SimpleNamespace(used=0)

    def getloadavg(self) -> tuple[float, float, float]:
        return (1.0, 1.0, 1.0)

    def cpu_count(self, logical: bool = True) -> int:
        return 14


class PressureHost:
    """The daemon's real sampling path with the OS reading injected."""

    def __init__(self, database: Database, clock: Callable[[], datetime]) -> None:
        self.os_level: str | None = "normal"
        events = EventStore(database)
        self.service = OrchestratorService(
            database=database,
            events=events,
            sampler=ResourceSampler(
                _AmplePsutil(),
                policy=POLICY,
                now=clock,
                memory_pressure=lambda: self.os_level,
                classifier=PressureClassifier(POLICY),
            ),
            scheduler=Scheduler(
                QueueService(database, events, {"demo"}), mode="observe"
            ),
            policy=POLICY,
            pid_exists=lambda _pid: False,
        )
        self.service.start()

    def tick(self, os_level: str) -> PressureLevel:
        self.os_level = os_level
        return self.service.tick().snapshot.pressure


# --- the reader --------------------------------------------------------


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [("1\n", "normal"), ("2\n", "warn"), ("4\n", "critical"), ("7\n", None)],
)
def test_os_reader_maps_the_kernel_pressure_level(
    stdout: str, expected: str | None
) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=stdout)

    assert read_os_memory_pressure(run, platform="darwin") == expected
    assert calls == [["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"]]


def test_os_reader_never_guesses() -> None:
    def broken(*_args: object, **_kwargs: object) -> SimpleNamespace:
        raise subprocess.TimeoutExpired("sysctl", 2)

    def failed(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(returncode=1, stdout="")

    assert read_os_memory_pressure(broken, platform="darwin") is None
    assert read_os_memory_pressure(failed, platform="darwin") is None
    assert read_os_memory_pressure(failed, platform="linux") is None


_TINY_FLOORS_POLICIES = (
    "mode: observe\nmax_unresolved_ci_merges: 2\n"
    "resource_thresholds:\n"
    "  calibrated: true\n"
    "  yellow_available_memory_gib: 0.002\n"
    "  red_available_memory_gib: 0.001\n"
    "  yellow_available_disk_gib: 0.002\n"
    "  red_available_disk_gib: 0.001\n"
)


def test_runtime_sampler_classifies_kernel_level_2_yellow_and_4_red(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique 06795cef minor 4: behaviour, not a source search. The
    daemon's own composition (``open_runtime``) samples the host with
    only the ``sysctl`` output faked; floors far below any real host
    leave the kernel level as the one signal: 1 -> green, 2 -> yellow,
    4 -> red, persisted by the real tick. Without the wiring every tick
    reads green (the pre-477 state)."""

    from hermes_orchestrator import resources
    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.runtime import open_runtime

    repo_root, state_dir = configured_repo
    (repo_root / "config" / "policies.yaml").write_text(
        _TINY_FLOORS_POLICIES, encoding="utf-8"
    )
    level = {"stdout": "1\n"}
    calls: list[list[str]] = []

    def sysctl(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=level["stdout"])

    monkeypatch.setattr(resources, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(
        resources,
        "subprocess",
        SimpleNamespace(run=sysctl, SubprocessError=subprocess.SubprocessError),
    )
    runtime = open_runtime(load_settings(repo_root, state_dir), enable_live=False)
    try:
        runtime.service.start()
        observed = []
        for stdout in ("1\n", "2\n", "4\n"):
            level["stdout"] = stdout
            observed.append(runtime.service.tick().snapshot.pressure)
    finally:
        runtime.close()
    assert observed == [PressureLevel.GREEN, PressureLevel.YELLOW, PressureLevel.RED]
    assert calls and all(
        argv == ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"]
        for argv in calls
    )


# --- acceptance 1: the OS level classifies above the GiB floors --------


def test_kernel_warn_is_yellow_and_critical_is_red_with_ample_memory(
    tmp_path: Path,
) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        host = PressureHost(database, clock=lambda: datetime.now(UTC))
        assert host.tick("normal") is PressureLevel.GREEN
        assert host.tick("warn") is PressureLevel.YELLOW
        assert host.tick("critical") is PressureLevel.RED
        stored = [
            str(row["pressure"])
            for row in database.execute(
                "SELECT pressure FROM resource_samples ORDER BY sampled_at, rowid"
            ).fetchall()
        ]
        assert stored == ["green", "yellow", "red"]
    finally:
        database.close()


# --- acceptance 2: the spawn gate, normal -> yellow -> normal ------------


def _gate(repo_root: Path, state_dir: Path, *, description: str) -> tuple[int, str]:
    freeze_dir = state_dir / "freezes"
    freeze_dir.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {
            "session_id": SESSION,
            "tool_name": "Agent",
            "tool_use_id": f"toolu_{description.replace(' ', '_')}",
            "tool_input": {"description": description, "prompt": "do the work"},
        }
    )
    stdin, stderr = sys.stdin, sys.stderr
    sys.stdin, sys.stderr = io.StringIO(payload), io.StringIO()
    try:
        code = main(
            [
                "--repo-root",
                str(repo_root),
                "--state-dir",
                str(state_dir),
                "subagent-gate",
                "--freeze-dir",
                str(freeze_dir),
            ]
        )
        return code, sys.stderr.getvalue()
    finally:
        sys.stdin, sys.stderr = stdin, stderr


def _host_pressure(repo_root: Path, state_dir: Path, *extra: str) -> tuple[int, dict]:
    stdout = sys.stdout
    sys.stdout = io.StringIO()
    try:
        code = main(
            [
                "--repo-root",
                str(repo_root),
                "--state-dir",
                str(state_dir),
                "host-pressure",
                "--json",
                *extra,
            ]
        )
        return code, json.loads(sys.stdout.getvalue().strip().splitlines()[-1])
    finally:
        sys.stdout = stdout


@pytest.fixture
def pressured(
    configured_repo: tuple[Path, Path],
) -> Iterator[tuple[Path, Path, Database, PressureHost, LeadChildTracker]]:
    """A lead durably waiting on two running (unmarked) children -- the
    production shape: 1843 child executions in 7 live days, none bound
    to a packet -- plus the daemon's sampling path."""

    repo_root, state_dir = configured_repo
    state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(state_dir / "state.db")
    clock = lambda: datetime.now(UTC)  # noqa: E731 - the gate reads wall time
    stamp = datetime.now(UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at) VALUES "
            "('cell-demo', 'demo', 'active', 'max-c', ?, ?, ?)",
            (SESSION, stamp, stamp),
        )
    tracker = LeadChildTracker(
        database,
        control=ControlOperations(database, events=EventStore(database), now=clock),
        now=clock,
    )
    tracker.child_started(SESSION, "child-a")
    tracker.child_started(SESSION, "child-b")
    assert tracker.record_turn_stop(SESSION) is not None
    try:
        yield repo_root, state_dir, database, PressureHost(database, clock), tracker
    finally:
        database.close()


def _child_states(database: Database) -> dict[str, str]:
    return {
        str(row["child_id"]): str(row["state"])
        for row in database.execute(
            "SELECT child_id, state FROM lead_children WHERE session_id = ?",
            (SESSION,),
        ).fetchall()
    }


def test_a_new_child_is_held_at_yellow_and_released_at_green(
    pressured: tuple[Path, Path, Database, PressureHost, LeadChildTracker],
) -> None:
    repo_root, state_dir, database, host, tracker = pressured
    pid = os.getpid()

    # normal: an unmarked launch passes the gate.
    assert host.tick("normal") is PressureLevel.GREEN
    assert _gate(repo_root, state_dir, description="first slice") == (0, "")

    # warn -> yellow at once: the same launch is held with the reason
    # and the one command that waits for green.
    assert host.tick("warn") is PressureLevel.YELLOW
    code, message = _gate(repo_root, state_dir, description="second slice")
    assert code == 2
    assert "new child held: host memory pressure yellow" in message
    assert "Running children are untouched" in message
    assert "hermes-orchestrator host-pressure --wait" in message
    code, status = _host_pressure(repo_root, state_dir, "--wait", "--timeout", "0")
    assert code == 3
    assert status["children_held"] == "host memory pressure yellow"
    assert status["pressure"] == "yellow"

    # A running child completing under yellow still reports the fact,
    # but the refill asks for nothing.
    refill = tracker.child_completed(SESSION, "child-a")
    assert refill is not None and refill.kind == "children.refill"
    assert refill.result["hold"] == "host memory pressure yellow"
    assert "selected" not in refill.result
    from hermes_orchestrator.channel_hub import control_packet_summary

    assert control_packet_summary("children.refill", refill.result).endswith(
        "; hold new children: host memory pressure yellow"
    )

    # Back to normal: the classifier relaxes only after its calmer
    # samples (hysteresis), then the gate and the wait both release.
    assert host.tick("normal") is PressureLevel.YELLOW
    assert _gate(repo_root, state_dir, description="second slice")[0] == 2
    assert host.tick("normal") is PressureLevel.GREEN
    assert _gate(repo_root, state_dir, description="second slice") == (0, "")
    code, status = _host_pressure(repo_root, state_dir, "--wait", "--timeout", "0")
    assert code == 0
    assert status["children_held"] is None

    # Nothing running was touched across the whole sequence: the second
    # child is still started, this process is still alive.
    assert _child_states(database) == {"child-a": "completed", "child-b": "started"}
    os.kill(pid, 0)


def test_a_missing_or_stale_sample_never_holds(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        now = datetime.now(UTC)
        assert host_pressure_hold(database, now=now) is None
        old = now - timedelta(hours=1)
        host = PressureHost(database, clock=lambda: old)
        assert host.tick("critical") is PressureLevel.RED
        assert host_pressure_hold(database, now=now) is None
        assert host_pressure_hold(database, now=old) == "host memory pressure red"
    finally:
        database.close()


def test_a_stale_sample_falls_back_to_the_live_kernel_level(
    tmp_path: Path,
) -> None:
    """Critique 06795cef important 2: a stalled daemon must not release
    every hold at once. With no fresh sample the kernel level is read
    live: warn/critical hold, normal does not, and a failed read (None
    or an exception) never holds."""

    database = Database.open(tmp_path / "state.db")
    try:
        now = datetime.now(UTC)
        old = now - timedelta(hours=1)
        PressureHost(database, clock=lambda: old).tick("critical")

        def broken() -> str | None:
            raise OSError("sysctl gone")

        assert host_pressure_hold(database, now=now, os_pressure=lambda: "warn") == (
            "host memory pressure yellow (kernel warn; no fresh daemon sample)"
        )
        assert host_pressure_hold(
            database, now=now, os_pressure=lambda: "critical"
        ) == ("host memory pressure red (kernel critical; no fresh daemon sample)")
        normal = host_pressure_hold(database, now=now, os_pressure=lambda: "normal")
        assert normal is None
        assert host_pressure_hold(database, now=now, os_pressure=lambda: None) is None
        assert host_pressure_hold(database, now=now, os_pressure=broken) is None
        # No database at all (the gate before the daemon ever ran).
        assert host_pressure_hold(None, now=now, os_pressure=lambda: "warn") == (
            "host memory pressure yellow (kernel warn; no fresh daemon sample)"
        )
    finally:
        database.close()


def test_a_stale_sample_and_a_live_warn_hold_the_gate_and_the_wait(
    pressured: tuple[Path, Path, Database, PressureHost, LeadChildTracker],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hermes_orchestrator import resources

    repo_root, state_dir, _database, _host, _tracker = pressured
    # No sample at all: the daemon has not ticked.
    monkeypatch.setattr(resources, "live_os_memory_pressure", lambda: "warn")
    code, message = _gate(repo_root, state_dir, description="stalled daemon")
    assert code == 2
    assert "kernel warn; no fresh daemon sample" in message
    code, status = _host_pressure(repo_root, state_dir, "--wait", "--timeout", "0")
    assert code == 3 and status["os_memory_pressure"] == "warn"

    monkeypatch.setattr(resources, "live_os_memory_pressure", lambda: None)
    assert _gate(repo_root, state_dir, description="stalled daemon") == (0, "")
    code, status = _host_pressure(repo_root, state_dir, "--wait", "--timeout", "0")
    assert code == 0 and status["children_held"] is None


class _DiskHost(PressureHost):
    """The daemon's sampling path with free memory, free disk and the
    kernel level injected."""

    def __init__(self, database: Database, clock: Callable[[], datetime]) -> None:
        self.os_level = "normal"
        self.disk_gib = 100.0
        self.memory_gib = 12.0
        host = self

        class _Psutil(_AmplePsutil):
            def virtual_memory(self) -> SimpleNamespace:
                return SimpleNamespace(
                    available=int(host.memory_gib * _GIB), total=24 * _GIB
                )

        events = EventStore(database)
        self.service = OrchestratorService(
            database=database,
            events=events,
            sampler=ResourceSampler(
                _Psutil(),
                policy=POLICY,
                repository_paths={"demo": Path("/unused")},
                disk_usage=lambda _path: SimpleNamespace(
                    free=int(host.disk_gib * _GIB)
                ),
                now=clock,
                memory_pressure=lambda: self.os_level,
                classifier=PressureClassifier(POLICY),
            ),
            scheduler=Scheduler(
                QueueService(database, events, {"demo"}), mode="observe"
            ),
            policy=POLICY,
            pid_exists=lambda _pid: False,
        )
        self.service.start()

    def sample(self, *, memory_gib: float, disk_gib: float, os_level: str) -> str:
        self.memory_gib, self.disk_gib = memory_gib, disk_gib
        return self.tick(os_level).value


def test_a_disk_only_band_never_holds_but_memory_still_does(tmp_path: Path) -> None:
    """Critique 06795cef important 1: holding children frees no disk, so
    a band whose only cause is the free-disk floor holds nothing (and
    is reported as disk-low); memory below its floor, or the kernel at
    warn, still holds with the disk low too."""

    from hermes_orchestrator.resources import read_host_pressure

    database = Database.open(tmp_path / "state.db")
    try:
        now = datetime.now(UTC)
        host = _DiskHost(database, clock=lambda: now)

        # memory fine + kernel normal + disk low -> yellow, NOT held.
        assert host.sample(memory_gib=14, disk_gib=11, os_level="normal") == "yellow"
        reading = read_host_pressure(
            database, now=now, policy=POLICY, os_pressure=lambda: "normal"
        )
        assert reading.pressure == "yellow"
        assert reading.held is None
        assert reading.disk_low == "free disk 11.0 GiB at or below the 12 GiB floor"
        # Disk at the RED floor alone holds nothing either.
        assert host.sample(memory_gib=14, disk_gib=7, os_level="normal") == "red"
        assert host_pressure_hold(
            database, now=now, policy=POLICY, os_pressure=lambda: "normal"
        ) is None
        # The same disk-low sample while the kernel (read live) warns: held.
        assert host_pressure_hold(
            database, now=now, policy=POLICY, os_pressure=lambda: "warn"
        ) == "host memory pressure yellow (kernel warn)"

        # memory below its floor + disk low -> held on the band.
        assert host.sample(memory_gib=5, disk_gib=11, os_level="normal") in {
            "yellow",
            "red",
        }
        assert host_pressure_hold(
            database, now=now, policy=POLICY, os_pressure=lambda: "normal"
        ) is not None
    finally:
        database.close()


def test_the_host_line_names_a_disk_low_band_and_the_gate_lets_children_through(
    pressured: tuple[Path, Path, Database, PressureHost, LeadChildTracker],
) -> None:
    repo_root, state_dir, database, _host, _tracker = pressured
    (repo_root / "config" / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n"
        "resource_thresholds:\n"
        "  calibrated: true\n"
        "  yellow_available_memory_gib: 6.0\n"
        "  red_available_memory_gib: 4.0\n"
        "  yellow_available_disk_gib: 12.0\n"
        "  red_available_disk_gib: 8.0\n",
        encoding="utf-8",
    )
    host = _DiskHost(database, clock=lambda: datetime.now(UTC))
    assert host.sample(memory_gib=14, disk_gib=11, os_level="normal") == "yellow"

    assert _gate(repo_root, state_dir, description="disk low") == (0, "")
    stdout = sys.stdout
    sys.stdout = io.StringIO()
    try:
        code = main(
            [
                "--repo-root",
                str(repo_root),
                "--state-dir",
                str(state_dir),
                "host-pressure",
            ]
        )
        line = sys.stdout.getvalue().strip().splitlines()[-1]
    finally:
        sys.stdout = stdout
    assert code == 0
    assert line.startswith("host: pressure=yellow ")
    assert "new_children=open" in line
    assert (
        "disk=low (free disk 11.0 GiB at or below the 12 GiB floor; "
        "not held: holding children frees no disk; clear with "
        "`worktree-cleanup --now`)"
    ) in line


def _host_line(repo_root: Path, state_dir: Path) -> str:
    stdout = sys.stdout
    sys.stdout = io.StringIO()
    try:
        code = main(
            [
                "--repo-root",
                str(repo_root),
                "--state-dir",
                str(state_dir),
                "host-pressure",
            ]
        )
        output = sys.stdout.getvalue()
    finally:
        sys.stdout = stdout
    assert code == 0
    return output.strip().splitlines()[-1]


def test_the_host_line_names_heavy_jobs_blocked_only_below_their_floor(
    pressured: tuple[Path, Path, Database, PressureHost, LeadChildTracker],
) -> None:
    """INFRA-610 outcome 2: below ``heavy_job_disk_floor_gib`` (30 GiB
    here) the status line says heavy jobs are blocked, with the floor and
    the fresh sample's free disk; above it the words are absent. The JSON
    view carries the same figures."""

    repo_root, state_dir, database, _host, _tracker = pressured
    (repo_root / "config" / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n"
        "resource_thresholds:\n"
        "  heavy_job_disk_floor_gib: 30\n",
        encoding="utf-8",
    )
    host = _DiskHost(database, clock=lambda: datetime.now(UTC))

    host.sample(memory_gib=14, disk_gib=21, os_level="normal")
    assert "heavy jobs blocked: need 30 GiB, have 21.0 GiB" in _host_line(
        repo_root, state_dir
    )
    code, status = _host_pressure(repo_root, state_dir)
    assert code == 0
    assert status["heavy_jobs_blocked"] == {"need_gib": 30.0, "have_gib": 21.0}

    host.sample(memory_gib=14, disk_gib=45, os_level="normal")
    assert "heavy jobs blocked" not in _host_line(repo_root, state_dir)
    code, status = _host_pressure(repo_root, state_dir)
    assert status["heavy_jobs_blocked"] is None


def test_gate_and_status_agree_when_the_config_does_not_load(
    pressured: tuple[Path, Path, Database, PressureHost, LeadChildTracker],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Critique 06795cef minor 2: with no loadable configuration neither
    the gate nor the view judges the daemon sample (no configured state
    directory, freshness or floors); both use the live kernel level
    alone, so they always agree."""

    from hermes_orchestrator import resources

    repo_root, state_dir, _database, host, _tracker = pressured
    assert host.tick("warn") is PressureLevel.YELLOW  # a fresh yellow row
    (repo_root / "config" / "policies.yaml").write_text(
        "mode: not-a-mode\n", encoding="utf-8"
    )

    assert _gate(repo_root, state_dir, description="no config")[0] == 0
    code, status = _host_pressure(repo_root, state_dir, "--wait", "--timeout", "0")
    assert code == 0
    assert status["children_held"] is None and status["config_error"] is True

    monkeypatch.setattr(resources, "live_os_memory_pressure", lambda: "critical")
    code, message = _gate(repo_root, state_dir, description="no config")
    assert code == 2 and "kernel critical" in message
    code, status = _host_pressure(repo_root, state_dir, "--wait", "--timeout", "0")
    assert code == 3
    assert status["children_held"] == (
        "host memory pressure red (kernel critical; no fresh daemon sample)"
    )


def test_the_refill_judges_the_sample_by_the_configured_freshness(
    pressured: tuple[Path, Path, Database, PressureHost, LeadChildTracker],
) -> None:
    """Critique 06795cef minor 3: a 10-minute-old yellow sample is stale
    under the 5-minute default but fresh under a configured 30."""

    _repo_root, _state_dir, database, _host, _tracker = pressured
    thirty = POLICY.model_copy(update={"resource_sample_freshness_minutes": 30})
    now = datetime.now(UTC)
    PressureHost(database, clock=lambda: now - timedelta(minutes=10)).tick("warn")
    assert host_pressure_hold(database, now=now) is None
    assert host_pressure_hold(database, now=now, policy=thirty) == (
        "host memory pressure yellow"
    )
    tracker = LeadChildTracker(
        database,
        control=ControlOperations(database, events=EventStore(database)),
        host_policy=thirty,
    )
    refill = tracker.child_completed(SESSION, "child-a")
    assert refill is not None
    assert refill.result["hold"] == "host memory pressure yellow"


# --- the slot-refill sweep resumes on its own -----------------------------


def test_slot_refill_is_silent_under_yellow_and_offers_the_slot_at_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_lead_wakes import (
        STOPPED_AT,
        WAKE_NOW,
        _seed_slot_refill_scene,
        _settle_child,
        _slot_refill_rows,
        build_wakes,
    )
    from tests.test_project_work_graph import text_worktree_identity

    monkeypatch.setattr(
        "hermes_orchestrator.subagent_packets.compute_worktree_identity",
        text_worktree_identity,
    )
    database = Database.open(tmp_path / "state.db")
    try:
        packet_id = _seed_slot_refill_scene(database, started_children=1)
        _settle_child(database, "child-1", completed_at=STOPPED_AT)
        wakes = build_wakes(database)
        ticks = iter(range(1, 100))
        host = PressureHost(
            database, clock=lambda: WAKE_NOW + timedelta(seconds=next(ticks))
        )

        assert host.tick("warn") is PressureLevel.YELLOW
        assert wakes.commit_slot_refill("demo", slot_limit=1) == ()
        assert _slot_refill_rows(database) == []

        host.tick("normal")
        assert host.tick("normal") is PressureLevel.GREEN
        minted = wakes.commit_slot_refill("demo", slot_limit=1)
        assert len(minted) == 1
        assert f"packet:{packet_id}" in minted[0].reason
    finally:
        database.close()


def test_a_held_slot_refill_still_supersedes_a_stale_directive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique 06795cef minor 1: the hold is checked AFTER the stale
    supersede, so a slot-refill wake whose packet was reserved elsewhere
    is retired even while new children are held -- it is never
    delivered as "launch with packet:X" once pressure clears."""

    from tests.test_lead_wakes import (
        SESSION_ID,
        STOPPED_AT,
        WAKE_NOW,
        _make_packets,
        _seed_slot_refill_scene,
        _settle_child,
        _slot_refill_rows,
        build_wakes,
    )
    from tests.test_project_work_graph import text_worktree_identity

    monkeypatch.setattr(
        "hermes_orchestrator.subagent_packets.compute_worktree_identity",
        text_worktree_identity,
    )
    database = Database.open(tmp_path / "state.db")
    try:
        packet_id = _seed_slot_refill_scene(database, started_children=1)
        _settle_child(database, "child-1", completed_at=STOPPED_AT)
        wakes = build_wakes(database)
        ticks = iter(range(1, 100))
        host = PressureHost(
            database, clock=lambda: WAKE_NOW + timedelta(seconds=next(ticks))
        )
        assert host.tick("normal") is PressureLevel.GREEN
        minted = wakes.commit_slot_refill("demo", slot_limit=1)
        assert len(minted) == 1

        _make_packets(database).reserve(
            packet_id, session_id=str(SESSION_ID), tool_use_id="toolu-477", limit=1
        )
        assert host.tick("warn") is PressureLevel.YELLOW
        assert wakes.commit_slot_refill("demo", slot_limit=1) == ()
        assert _slot_refill_rows(database) == [
            (minted[0].turn_key, "INFRA-313", "superseded")
        ]
    finally:
        database.close()


def test_the_slot_refill_judges_the_sample_by_the_configured_freshness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hermes_orchestrator.lead_wakes import LeadTerminalWakes
    from tests.test_lead_wakes import (
        STOPPED_AT,
        WAKE_NOW,
        _seed_slot_refill_scene,
        _settle_child,
    )
    from tests.test_project_work_graph import text_worktree_identity

    monkeypatch.setattr(
        "hermes_orchestrator.subagent_packets.compute_worktree_identity",
        text_worktree_identity,
    )
    thirty = POLICY.model_copy(update={"resource_sample_freshness_minutes": 30})
    database = Database.open(tmp_path / "state.db")
    try:
        _seed_slot_refill_scene(database, started_children=1)
        _settle_child(database, "child-1", completed_at=STOPPED_AT)
        PressureHost(database, clock=lambda: WAKE_NOW - timedelta(minutes=10)).tick(
            "warn"
        )

        def wakes(policy: PolicyConfig | None) -> LeadTerminalWakes:
            ids = iter(f"wake-{index}" for index in range(1, 100))
            return LeadTerminalWakes(
                database=database,
                events=EventStore(database),
                now=lambda: WAKE_NOW,
                ids=lambda: next(ids),
                host_policy=policy,
            )

        assert wakes(thirty).commit_slot_refill("demo", slot_limit=1) == ()
        assert len(wakes(None).commit_slot_refill("demo", slot_limit=1)) == 1
    finally:
        database.close()


# --- acceptance 4: the heavy-command queue is visible ---------------------


def test_permit_waiters_are_counted_while_they_wait(tmp_path: Path) -> None:
    permits = CommandPermits(tmp_path / "permits")
    assert permits.waiting("typecheck") == 0
    alive = {os.getpid()}
    counted = CommandPermits(tmp_path / "permits", pid_alive=lambda pid: pid in alive)
    with permits.acquire(
        "typecheck", session_id="s1", command=["pnpm", "tsc"], timeout_seconds=None
    ):
        seen: list[int] = []

        def observe_then_give_up() -> None:
            with (
                pytest.raises(TimeoutError),
                counted.acquire(
                    "typecheck",
                    session_id="s2",
                    command=["pnpm", "tsc"],
                    timeout_seconds=0.3,
                    poll_interval=0.05,
                ),
            ):
                pass

        waiter = threading.Thread(target=observe_then_give_up)
        waiter.start()
        deadline = datetime.now(UTC) + timedelta(seconds=2)
        while not seen and datetime.now(UTC) < deadline:
            if counted.waiting("typecheck"):
                seen.append(counted.waiting("typecheck"))
            time.sleep(0.01)
        waiter.join()
        assert seen == [1]
    # The wait ended: its marker is gone, and a dead waiter's leftover
    # is neither counted nor kept.
    assert counted.waiting("typecheck") == 0
    leftover = tmp_path / "permits" / "typecheck.waiting" / "999999-dead"
    leftover.touch()
    assert counted.waiting("typecheck") == 0
    assert not leftover.exists()
