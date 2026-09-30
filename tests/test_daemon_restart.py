"""INFRA-626: ``restart``, the one supported restart of daemon and console.

Every boundary is faked through ``cli._restart_ports``: the process table
(with lock and port owners), launchctl, and the clock. One test drives the
production psutil/lsof host against a throwaway child of its own.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator import cli
from hermes_orchestrator import daemon_restart as dr
from hermes_orchestrator.cli import main
from hermes_orchestrator.db import Database
from hermes_orchestrator.deploy.launchd import ORCHESTRATOR_LABEL
from hermes_orchestrator.events import EventInput, EventStore

OWN_PID = 999


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.on_sleep: list[Callable[[], None]] = []

    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds
        for hook in list(self.on_sleep):
            hook()


@dataclass
class FakeProc:
    proc: dr.Proc
    lock: bool = False
    port: bool = False
    ignores_term: bool = False


class FakeHost:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.table: dict[int, FakeProc] = {}
        self.signals: list[tuple[int, str, float]] = []
        #: every path ``lock_holders``/``lock_held`` was asked about.
        self.lock_paths: list[Path] = []
        self.add(OWN_PID, ppid=800, pgid=OWN_PID, command="hermes-orchestrator restart")
        self.add(800, ppid=1, pgid=800, command="-zsh")

    def add(
        self,
        pid: int,
        *,
        ppid: int,
        pgid: int,
        command: str,
        lock: bool = False,
        port: bool = False,
        ignores_term: bool = False,
    ) -> None:
        self.table[pid] = FakeProc(
            dr.Proc(pid, ppid, pgid, float(pid), command),
            lock=lock,
            port=port,
            ignores_term=ignores_term,
        )

    def own_pid(self) -> int:
        return OWN_PID

    def processes(self) -> list[dr.Proc]:
        return [entry.proc for entry in self.table.values()]

    def lock_holders(self, path: Path) -> tuple[int, ...]:
        self.lock_paths.append(path)
        return tuple(pid for pid, e in self.table.items() if e.lock)

    def lock_held(self, path: Path) -> bool:
        """``F_GETLK``: a process flagged ``lock`` holds the flock; a
        brief opener (injected into ``lock_holders`` only) never does."""

        self.lock_paths.append(path)
        return any(e.lock for e in self.table.values())

    def port_listeners(self, port: int) -> tuple[int, ...]:
        return tuple(pid for pid, e in self.table.items() if e.port)

    def alive(self, proc: dr.Proc) -> bool:
        entry = self.table.get(proc.pid)
        return entry is not None and entry.proc.create_time == proc.create_time

    def send(self, proc: dr.Proc, sig: int) -> bool:
        if not self.alive(proc):
            return False
        self.signals.append((proc.pid, signal.Signals(sig).name, self.clock.t))
        if sig == signal.SIGTERM and self.table[proc.pid].ignores_term:
            return True
        del self.table[proc.pid]
        return True


class FakeLaunchd:
    """launchctl: ``bootout`` TERMs the job's process group like launchd
    (a member that ignores TERM survives, as the INFRA-616 orphan did)."""

    def __init__(self, host: FakeHost, plist: Path) -> None:
        self.host = host
        self.plist = plist
        self.jobs: dict[str, int | None] = {}
        self.calls: list[tuple[str, str]] = []
        self.on_bootout: list[Callable[[], None]] = []
        self.on_bootstrap: list[Callable[[int], None]] = []
        self.next_pid = 500

    def inspect(self, label: str) -> dr.JobState:
        self.calls.append(("print", label))
        loaded = label in self.jobs
        return dr.JobState(
            label=label,
            loaded=loaded,
            pid=self.jobs.get(label),
            plist=str(self.plist),
            last_exit_code=1 if loaded else None,
        )

    def bootout(self, label: str) -> None:
        self.calls.append(("bootout", label))
        pid = self.jobs.pop(label, None)
        if pid is not None and pid in self.host.table:
            group = self.host.table[pid].proc.pgid
            for member, entry in list(self.host.table.items()):
                if entry.proc.pgid == group and not entry.ignores_term:
                    del self.host.table[member]
        for hook in list(self.on_bootout):
            hook()

    def bootstrap(self, label: str, plist: str) -> None:
        self.calls.append(("bootstrap", label))
        pid = self.next_pid
        self.next_pid += 10
        self.jobs[label] = pid
        self.host.add(
            pid, ppid=1, pgid=pid, command="uv run hermes-orchestrator daemon"
        )
        for hook in list(self.on_bootstrap):
            hook(pid)


@dataclass
class Rig:
    repo: Path
    state: Path
    clock: FakeClock
    host: FakeHost
    launchd: FakeLaunchd

    def mutations(self) -> list[tuple[str, str]]:
        return [call for call in self.launchd.calls if call[0] != "print"]


def _journal_started(state: Path, daemon_pid: int) -> None:
    database = Database.open(state / "state.db")
    try:
        events = EventStore(database)
        with database.transaction() as connection:
            for service, pid in (("daemon", daemon_pid), ("console", daemon_pid + 1)):
                events.append(
                    connection,
                    EventInput(
                        event_type=f"{service}.started",
                        aggregate_type="runtime_activation",
                        aggregate_id="unactivated",
                        payload={
                            "pid": pid,
                            "activation_generation": None,
                            "matches_active": True,
                            "mismatches": [],
                        },
                    ),
                )
    finally:
        database.close()


@pytest.fixture
def rig(configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> Rig:
    repo, state = configured_repo
    state.mkdir(parents=True, exist_ok=True)
    Database.open(state / "state.db").close()
    plist = repo / f"{ORCHESTRATOR_LABEL}.plist"
    plist.write_text("<plist/>", encoding="utf-8")
    clock = FakeClock()
    host = FakeHost(clock)
    launchd = FakeLaunchd(host, plist)
    ports = dr.RestartPorts(host=host, launchd=launchd, clock=clock)
    monkeypatch.setattr(cli, "_restart_ports", lambda: ports)
    return Rig(repo, state, clock, host, launchd)


def _output(capsys: pytest.CaptureFixture[str]) -> dict:
    return json.loads(capsys.readouterr().out)


def _healthy_on_start(rig: Rig) -> None:
    rig.launchd.on_bootstrap.append(lambda pid: _journal_started(rig.state, pid + 2))


def _loaded_job(rig: Rig, *, daemon_ignores_term: bool = False) -> None:
    """launchd pid 100 (uv) -> uv 101 -> python 102 (daemon.lock) ->
    console 103 (port 8787), all in the job's group 100."""

    rig.launchd.jobs[ORCHESTRATOR_LABEL] = 100
    rig.host.add(100, ppid=1, pgid=100, command="uv run hermes-orchestrator daemon")
    rig.host.add(101, ppid=100, pgid=100, command="uv run runtime-exec")
    rig.host.add(
        102,
        ppid=101,
        pgid=100,
        command="python -m hermes_orchestrator daemon",
        lock=True,
        ignores_term=daemon_ignores_term,
    )
    rig.host.add(
        103,
        ppid=102,
        pgid=100,
        command="python -m hermes_orchestrator serve-console",
        port=True,
    )


# -- normal success ------------------------------------------------------------


def test_a_clean_restart_reports_healthy(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _loaded_job(rig)
    _healthy_on_start(rig)

    code = main(
        [
            "--repo-root",
            str(rig.repo),
            "--state-dir",
            str(rig.state),
            "restart",
            "--json",
        ]
    )
    out = _output(capsys)

    assert code == 0, out
    assert out["restarted"] is True
    assert out["phase"] == "healthy"
    assert out["blocker"] is None
    assert out["daemon"] == {"pid": 502}
    assert out["console"] == {"pid": 503}
    # launchd stopped the whole group itself: nothing needed a signal.
    assert out["signalled"] == []
    assert rig.host.signals == []
    assert rig.mutations() == [
        ("bootout", ORCHESTRATOR_LABEL),
        ("bootstrap", ORCHESTRATOR_LABEL),
    ]
    assert out["jobs"] == [
        {"label": ORCHESTRATOR_LABEL, "was_loaded": True, "pid": 100}
    ]
    # INFRA-613's derived timeout: no measured startups, so the floor.
    assert out["timeout_seconds"] == 300.0
    assert out["timeout_basis"] == "floor 300s (no measured startups)"
    # The restart lock is released.
    assert not _lock_is_held(rig.state / dr.LOCK_FILENAME)


# -- the INFRA-616 orphan ----------------------------------------------------------


def test_an_orphan_holding_the_lock_gets_term_then_kill_after_the_grace(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    # The 2026-09-29 shape: an old python (50) under its old uv wrapper
    # (41, reparented to launchd) still holds daemon.lock and ignores
    # SIGTERM; the new launchd job (100) crash-loops without the lock.
    rig.launchd.jobs[ORCHESTRATOR_LABEL] = 100
    rig.host.add(100, ppid=1, pgid=100, command="uv run hermes-orchestrator daemon")
    rig.host.add(41, ppid=1, pgid=40, command="uv run hermes-orchestrator daemon")
    rig.host.add(
        50,
        ppid=41,
        pgid=40,
        command="python -m hermes_orchestrator daemon",
        lock=True,
        ignores_term=True,
    )
    rig.host.add(
        51,
        ppid=50,
        pgid=40,
        command="python -m hermes_orchestrator serve-console",
        port=True,
    )
    _healthy_on_start(rig)

    code = main(
        [
            "--repo-root",
            str(rig.repo),
            "--state-dir",
            str(rig.state),
            "restart",
            "--json",
            "--term-grace",
            "20",
        ]
    )
    out = _output(capsys)

    assert code == 0, out
    terms = {pid for pid, sig, _ in rig.host.signals if sig == "SIGTERM"}
    kills = [(pid, at) for pid, sig, at in rig.host.signals if sig == "SIGKILL"]
    assert terms == {41, 50, 51}
    # Only the process that ignored SIGTERM is killed, after the grace.
    assert [pid for pid, _ in kills] == [50]
    term_at = max(at for pid, sig, at in rig.host.signals if sig == "SIGTERM")
    assert kills[0][1] - term_at >= 20
    reasons = {row["pid"]: row["reason"] for row in out["signalled"]}
    assert reasons[50] == "lock"
    assert reasons[51] == "port"
    assert reasons[41] == "tree"
    # Stop came before the kill, the start after it.
    assert rig.mutations() == [
        ("bootout", ORCHESTRATOR_LABEL),
        ("bootstrap", ORCHESTRATOR_LABEL),
    ]


def test_a_process_that_survives_sigkill_is_the_blocker_and_the_job_restarts(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _loaded_job(rig, daemon_ignores_term=True)
    real_send = rig.host.send

    def stuck(proc: dr.Proc, sig: int) -> bool:
        if proc.pid == 102:
            rig.host.signals.append((102, signal.Signals(sig).name, rig.clock.t))
            return True
        return real_send(proc, sig)

    rig.host.send = stuck  # type: ignore[method-assign]

    code = main(
        [
            "--repo-root",
            str(rig.repo),
            "--state-dir",
            str(rig.state),
            "restart",
            "--json",
        ]
    )
    out = _output(capsys)

    assert code == 1
    assert out["phase"] == "terminate"
    assert "pid 102 (python -m hermes_orchestrator daemon)" in out["blocker"]
    assert out["next_command"] == "hermes-orchestrator restart"
    # The booted-out job is loaded again, so KeepAlive is back.
    assert rig.mutations() == [
        ("bootout", ORCHESTRATOR_LABEL),
        ("bootstrap", ORCHESTRATOR_LABEL),
    ]
    assert ORCHESTRATOR_LABEL in rig.launchd.jobs


# -- a start that never journals ------------------------------------------------------


def test_a_start_that_never_journals_times_out_with_the_exact_blocker(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _loaded_job(rig)

    code = main(
        [
            "--repo-root",
            str(rig.repo),
            "--state-dir",
            str(rig.state),
            "restart",
            "--json",
            "--timeout",
            "45",
        ]
    )
    out = _output(capsys)

    assert code == 1
    assert out["restarted"] is False
    assert out["phase"] == "health"
    blocker = out["blocker"]
    assert blocker.startswith("waited 45s of 45s since ")
    assert f"daemon.started: none since {out['since']}" in blocker
    assert f"console.started: none since {out['since']}" in blocker
    assert "newest startup milestone: none" in blocker
    # launchd's own view of the new job rides the blocker.
    assert f"launchd {ORCHESTRATOR_LABEL}: loaded=True, pid 500" in blocker
    assert rig.clock.t >= 45
    assert out["timeout_basis"] == "--timeout"


def test_a_start_event_older_than_the_restart_proves_nothing(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _journal_started(rig.state, 42)
    _loaded_job(rig)

    code = main(
        [
            "--repo-root",
            str(rig.repo),
            "--state-dir",
            str(rig.state),
            "restart",
            "--json",
            "--timeout",
            "5",
        ]
    )
    out = _output(capsys)

    assert code == 1
    assert out["phase"] == "health"
    assert "daemon.started: none since" in out["blocker"]


# -- replay while a restart runs ------------------------------------------------------


def test_a_replay_while_a_restart_is_running_is_refused_with_zero_effects(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _loaded_job(rig)
    _healthy_on_start(rig)
    inner: list[tuple[int, dict, int, int]] = []

    def replay() -> None:
        calls, signals = len(rig.mutations()), len(rig.host.signals)
        code = main(
            [
                "--repo-root",
                str(rig.repo),
                "--state-dir",
                str(rig.state),
                "restart",
                "--json",
            ]
        )
        out = json.loads(capsys.readouterr().out)
        inner.append(
            (code, out, len(rig.mutations()) - calls, len(rig.host.signals) - signals)
        )

    rig.launchd.on_bootout.append(replay)

    code = main(
        [
            "--repo-root",
            str(rig.repo),
            "--state-dir",
            str(rig.state),
            "restart",
            "--json",
        ]
    )
    out = _output(capsys)

    assert code == 0, out
    [(inner_code, inner_out, new_calls, new_signals)] = inner
    assert inner_code == 1
    assert inner_out["phase"] == "refused"
    assert inner_out["blocker"].startswith("restart_in_progress:")
    assert "next_command" not in inner_out
    assert (new_calls, new_signals) == (0, 0)


def test_the_applier_restart_waits_for_a_running_restart(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``runtime-activate --apply``'s kickstart (``_fleet_kickstart``) is the
    restart's stop and start, and it waits for a restart already running."""

    _loaded_job(rig)
    monkeypatch.setattr(cli, "_photon_kickstart_outcome", lambda run: ())
    held = (rig.state / dr.LOCK_FILENAME).open("a+")
    fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def release() -> None:
        if rig.clock.t >= 3 and not held.closed:
            held.close()

    rig.clock.on_sleep.append(release)
    try:
        assert cli._bound_fleet_kickstart(rig.state)() == ()
    finally:
        if not held.closed:
            held.close()

    assert rig.clock.t >= 3
    assert rig.mutations() == [
        ("bootout", ORCHESTRATOR_LABEL),
        ("bootstrap", ORCHESTRATOR_LABEL),
    ]
    assert not any(call[0] == "kickstart" for call in rig.launchd.calls)


# -- only the tree is ever signalled ---------------------------------------------------


def test_a_pid_outside_the_tree_is_never_signalled(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _loaded_job(rig, daemon_ignores_term=True)
    # Not in the tree, whatever its name: the same daemon command line in
    # its own group, holding nothing.
    rig.host.add(300, ppid=1, pgid=300, command="python -m hermes_orchestrator daemon")
    # The daemon's post-merge applier, started in its own session.
    rig.host.add(
        200,
        ppid=102,
        pgid=200,
        command="uv run hermes-orchestrator runtime-activate --apply",
    )
    # A worker the daemon launched in its own session, and its child.
    rig.host.add(210, ppid=102, pgid=210, command="claude --session x")
    rig.host.add(211, ppid=210, pgid=210, command="node mcp")

    code = main(
        [
            "--repo-root",
            str(rig.repo),
            "--state-dir",
            str(rig.state),
            "restart",
            "--json",
            "--timeout",
            "1",
        ]
    )
    out = _output(capsys)

    assert out["phase"] == "health"  # nothing journals here; not the point
    assert code == 1
    signalled = {pid for pid, _, _ in rig.host.signals}
    assert signalled == {102}
    for pid in (300, 200, 210, 211, OWN_PID, 800):
        assert pid in rig.host.table
    assert {row["pid"] for row in out["spared"]} >= {200, 210}


def test_a_lock_holder_run_from_a_shell_never_brings_the_shell(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    # ``orchestrator-workspace ensure`` holding the fence, run from a shell
    # (not launchd-parented) sharing its group: only the holder is stopped.
    rig.host.add(900, ppid=800, pgid=900, command="bash -c hermes-orchestrator ...")
    rig.host.add(
        901,
        ppid=900,
        pgid=900,
        command="hermes-orchestrator orchestrator-workspace ensure",
        lock=True,
    )
    _healthy_on_start(rig)

    code = main(
        [
            "--repo-root",
            str(rig.repo),
            "--state-dir",
            str(rig.state),
            "restart",
            "--json",
        ]
    )
    out = _output(capsys)

    assert code == 0, out
    assert {pid for pid, _, _ in rig.host.signals} == {901}
    assert 900 in rig.host.table
    # The job was not loaded: nothing to boot out, only a start.
    assert rig.mutations() == [("bootstrap", ORCHESTRATOR_LABEL)]


def test_a_restart_inside_the_job_group_is_refused_before_any_effect(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _loaded_job(rig)
    rig.host.add(OWN_PID, ppid=102, pgid=100, command="hermes-orchestrator restart")

    code = main(
        [
            "--repo-root",
            str(rig.repo),
            "--state-dir",
            str(rig.state),
            "restart",
            "--json",
        ]
    )
    out = _output(capsys)

    assert code == 1
    assert out["phase"] == "refused"
    assert out["blocker"].startswith("restart_inside_job:")
    assert rig.mutations() == []
    assert rig.host.signals == []


def test_a_new_holder_after_the_stop_is_the_blocker_and_the_job_restarts(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _loaded_job(rig)
    real_holders = rig.host.port_listeners
    seen = {"n": 0}

    def late_listener(port: int) -> tuple[int, ...]:
        # Something outside the process table binds the port after the
        # kill: it can never be signalled, only named.
        seen["n"] += 1
        return real_holders(port) + ((777,) if seen["n"] >= 3 else ())

    rig.host.port_listeners = late_listener  # type: ignore[method-assign]

    code = main(
        [
            "--repo-root",
            str(rig.repo),
            "--state-dir",
            str(rig.state),
            "restart",
            "--json",
        ]
    )
    out = _output(capsys)

    assert code == 1
    assert out["phase"] == "verify"
    assert "port 8787 held by pid 777 (not in the process table)" in out["blocker"]
    assert rig.mutations()[-1] == ("bootstrap", ORCHESTRATOR_LABEL)
    assert ORCHESTRATOR_LABEL in rig.launchd.jobs


def _restart(rig: Rig, *extra: str) -> int:
    return main(
        [
            "--repo-root",
            str(rig.repo),
            "--state-dir",
            str(rig.state),
            "restart",
            "--json",
            *extra,
        ]
    )


def _applier(rig: Rig) -> object:
    """``runtime-activate --apply``'s applier, built by the CLI from the
    rig's settings (its ``--state-dir``)."""

    from hermes_orchestrator.activation import RuntimeActivator

    database = Database.open(rig.state / "state.db")
    settings = cli.load_settings(rig.repo, rig.state)
    activator = RuntimeActivator(database, events=EventStore(database))
    return cli._activation_applier(activator, database, settings)


def _failing_bootstrap(rig: Rig, failures: int) -> None:
    real = rig.launchd.bootstrap
    left = {"n": failures}

    def flaky(label: str, plist: str) -> None:
        if left["n"] > 0:
            left["n"] -= 1
            rig.launchd.calls.append(("bootstrap", label))
            raise dr.RestartBlocked(
                "start", "launchctl bootstrap exited 5: Input/output error"
            )
        real(label, plist)

    rig.launchd.bootstrap = flaky  # type: ignore[method-assign]


# -- finding 1: a failed bootstrap never leaves the job unloaded ---------------


def test_the_apply_kickstart_retries_a_bootstrap_that_fails_twice(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _loaded_job(rig)
    _failing_bootstrap(rig, 2)
    monkeypatch.setattr(cli, "_photon_kickstart_outcome", lambda run: ())

    applier = _applier(rig)
    assert applier._kickstart_extras() == ()  # type: ignore[attr-defined]

    assert rig.mutations() == [
        ("bootout", ORCHESTRATOR_LABEL),
        ("bootstrap", ORCHESTRATOR_LABEL),
        ("bootstrap", ORCHESTRATOR_LABEL),
        ("bootstrap", ORCHESTRATOR_LABEL),
    ]
    assert ORCHESTRATOR_LABEL in rig.launchd.jobs
    # Backed off 2s, then 4s, between the attempts.
    assert rig.clock.t >= dr.BOOTSTRAP_BACKOFF_SECONDS * 3


def test_a_bootstrap_that_never_succeeds_names_the_exact_command(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _loaded_job(rig)
    _failing_bootstrap(rig, 10**6)
    monkeypatch.setattr(cli, "_photon_kickstart_outcome", lambda run: ())
    command = f"launchctl bootstrap gui/{os.getuid()} {rig.launchd.plist}"

    with pytest.raises(dr.RestartBlocked) as blocked:
        _applier(rig)._kickstart_extras()  # type: ignore[attr-defined]
    assert blocked.value.phase == "start"
    assert blocked.value.blocker.endswith(f"start it with: {command}")
    assert rig.mutations().count(("bootstrap", ORCHESTRATOR_LABEL)) == 3

    assert _restart(rig) == 1
    out = _output(capsys)
    assert out["phase"] == "start"
    assert (
        f"not loaded after {dr.BOOTSTRAP_ATTEMPTS} bootstrap attempts"
        in (out["blocker"])
    )
    assert out["blocker"].endswith(f"start it with: {command}")


def test_an_exception_after_bootout_still_bootstraps_the_job(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _loaded_job(rig)
    monkeypatch.setattr(cli, "_photon_kickstart_outcome", lambda run: ())
    real_processes = rig.host.processes

    def broken() -> list[dr.Proc]:
        if ("bootout", ORCHESTRATOR_LABEL) in rig.mutations():
            raise RuntimeError("process table unreadable")
        return real_processes()

    rig.host.processes = broken  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="process table unreadable"):
        _applier(rig)._kickstart_extras()  # type: ignore[attr-defined]

    assert rig.mutations() == [
        ("bootout", ORCHESTRATOR_LABEL),
        ("bootstrap", ORCHESTRATOR_LABEL),
    ]
    assert ORCHESTRATOR_LABEL in rig.launchd.jobs


def test_a_rerun_after_an_unrecoverable_start_converges(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _loaded_job(rig)
    _failing_bootstrap(rig, dr.BOOTSTRAP_ATTEMPTS)
    _healthy_on_start(rig)

    assert _restart(rig) == 1
    assert _output(capsys)["phase"] == "start"
    assert _restart(rig) == 0
    assert _output(capsys)["restarted"] is True
    # The stopped job is not booted out twice.
    assert rig.mutations().count(("bootout", ORCHESTRATOR_LABEL)) == 1
    assert rig.mutations()[-1] == ("bootstrap", ORCHESTRATOR_LABEL)


def test_the_production_host_treats_access_denied_as_not_delivered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import psutil

    def denied(pid: int) -> object:
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr(psutil, "Process", denied)
    proc = dr.Proc(4242, 1, 4242, 1.0, "python")
    assert dr.PsutilHost().send(proc, signal.SIGTERM) is False


# -- finding 2: a brief opener of daemon.lock is never a target ----------------


def _brief_opener(rig: Rig, pid: int, *, on_calls: set[int]) -> None:
    """``pid`` shows in ``lsof`` only on the given ``lock_holders`` calls
    (1-based), like ``daemon_lock_held`` or the workspace fence."""

    rig.host.add(
        pid,
        ppid=1,
        pgid=pid,
        command="hermes-orchestrator orchestrator-workspace ensure",
    )
    real = rig.host.lock_holders
    calls = {"n": 0}

    def holders(path: Path) -> tuple[int, ...]:
        calls["n"] += 1
        extra = (pid,) if calls["n"] in on_calls else ()
        return tuple(sorted(real(path) + extra))

    rig.host.lock_holders = holders  # type: ignore[method-assign]


def test_a_process_that_opens_daemon_lock_before_the_stop_is_never_signalled(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _loaded_job(rig)
    _brief_opener(rig, 700, on_calls={1})
    _healthy_on_start(rig)

    assert _restart(rig) == 0, _output(capsys)
    assert 700 not in {pid for pid, _, _ in rig.host.signals}
    assert 700 in rig.host.table


def test_a_process_that_opens_daemon_lock_after_the_stop_is_never_signalled(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    # The lock IS held (by an orphan seen in both samples), so F_GETLK
    # says held; the probe is gone again on the third look.
    rig.host.add(41, ppid=1, pgid=40, command="uv run hermes-orchestrator daemon")
    rig.host.add(
        50, ppid=41, pgid=40, command="python -m hermes_orchestrator daemon", lock=True
    )
    _brief_opener(rig, 701, on_calls={2})
    _healthy_on_start(rig)

    assert _restart(rig) == 0, _output(capsys)
    signalled = {pid for pid, _, _ in rig.host.signals}
    assert 50 in signalled
    assert 701 not in signalled
    assert 701 in rig.host.table


def test_a_holder_seen_only_after_the_stop_counts_once_f_getlk_confirms_it(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _loaded_job(rig)

    def take_the_lock() -> None:
        rig.host.add(
            710,
            ppid=1,
            pgid=710,
            command="python -m hermes_orchestrator daemon",
            lock=True,
        )

    rig.launchd.on_bootout.append(take_the_lock)
    _healthy_on_start(rig)

    assert _restart(rig) == 0, _output(capsys)
    assert (710, "SIGTERM") in {(pid, sig) for pid, sig, _ in rig.host.signals}


# -- finding 4: the verify timeout is INFRA-613's derived one ------------------


def test_the_restart_waits_the_derived_verify_timeout(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from hermes_orchestrator.activation import RuntimeActivator

    _loaded_job(rig)
    monkeypatch.setattr(
        RuntimeActivator, "startup_durations", lambda self: (400.0,) * 5
    )

    assert _restart(rig) == 1
    out = _output(capsys)
    assert out["phase"] == "health"
    assert out["timeout_seconds"] == 460.0
    assert out["timeout_basis"].startswith("startup p95 400s over 5 starts + 60s")
    assert out["blocker"].startswith("waited 460s of 460s since ")


# -- finding 5: --state-dir reaches the apply kickstart --------------------------


def test_the_apply_kickstart_uses_the_settings_state_dir(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("HARNESS_STATE_DIR", str(elsewhere))
    monkeypatch.setattr(cli, "_photon_kickstart_outcome", lambda run: ())
    _loaded_job(rig)

    applier = _applier(rig)
    # INFRA-613's identity check still sees the real launchd kickstart.
    assert applier._exit_probe is not None  # type: ignore[attr-defined]
    applier._kickstart_extras()  # type: ignore[attr-defined]

    assert (rig.state / dr.LOCK_FILENAME).exists()
    assert not (elsewhere / dr.LOCK_FILENAME).exists()
    assert set(rig.host.lock_paths) == {rig.state / "daemon.lock"}


# -- finding 6: a console respawned during the TERM grace is killed ---------------


def test_a_console_respawned_during_the_term_grace_is_killed(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.host.add(41, ppid=1, pgid=40, command="uv run hermes-orchestrator daemon")
    rig.host.add(
        50,
        ppid=41,
        pgid=40,
        command="python -m hermes_orchestrator daemon",
        lock=True,
        ignores_term=True,
    )
    rig.host.add(
        51,
        ppid=50,
        pgid=40,
        command="python -m hermes_orchestrator serve-console",
        port=True,
    )

    def respawn() -> None:
        if (
            51 not in rig.host.table
            and 52 not in rig.host.table
            and 50 in (rig.host.table)
        ):
            rig.host.add(
                52,
                ppid=50,
                pgid=40,
                command="python -m hermes_orchestrator serve-console",
                port=True,
            )

    rig.clock.on_sleep.append(respawn)
    _healthy_on_start(rig)

    assert _restart(rig) == 0, _output(capsys)
    kills = {pid for pid, sig, _ in rig.host.signals if sig == "SIGKILL"}
    assert kills == {50, 52}
    assert 52 not in rig.host.table


def test_since_is_taken_immediately_before_the_bootstrap(
    rig: Rig, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _loaded_job(rig, daemon_ignores_term=True)
    stamps = iter([datetime(2026, 9, 30, 12, 0, s, tzinfo=UTC) for s in range(0, 60)])
    rig.clock.now = lambda: next(stamps)  # type: ignore[method-assign]
    at_bootstrap: list[int] = []
    rig.launchd.on_bootstrap.append(
        lambda pid: at_bootstrap.append(len(rig.host.signals))
    )

    assert _restart(rig, "--timeout", "1") == 1
    out = _output(capsys)
    # The first clock reading is the one right before the bootstrap,
    # after every signal was sent.
    assert out["since"] == "2026-09-30T12:00:00+00:00"
    assert at_bootstrap == [len(rig.host.signals)] and at_bootstrap[0] >= 2


# -- finding 7: restart.lock is held across the health wait ------------------------


def test_the_restart_lock_is_held_across_the_health_wait(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _loaded_job(rig)
    held: list[bool] = []

    def watch() -> None:
        if ORCHESTRATOR_LABEL in rig.launchd.jobs:  # started: now waiting
            held.append(_lock_is_held(rig.state / dr.LOCK_FILENAME))

    rig.clock.on_sleep.append(watch)

    assert _restart(rig, "--timeout", "3") == 1
    assert _output(capsys)["phase"] == "health"
    assert held and all(held)
    assert not _lock_is_held(rig.state / dr.LOCK_FILENAME)


# -- finding 8: any target in this process's group refuses ---------------------


def test_an_orphan_in_the_restarts_own_group_is_refused_with_no_job_pid(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    # No launchd job at all; the lock holder shares this process's group.
    rig.host.add(
        60,
        ppid=1,
        pgid=OWN_PID,
        command="python -m hermes_orchestrator daemon",
        lock=True,
    )

    assert _restart(rig) == 1
    out = _output(capsys)
    assert out["phase"] == "refused"
    assert out["blocker"].startswith("restart_inside_job:")
    assert "pids 60" in out["blocker"]
    assert rig.mutations() == []
    assert rig.host.signals == []


# -- finding 10: the exec shape, launchctl parsing, a missing plist ------------------


def test_the_exec_shape_where_the_job_pid_holds_the_lock_directly(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    """INFRA-669: the launchd job execs python, so its own pid holds
    daemon.lock; one that ignores TERM survives the bootout."""

    rig.launchd.jobs[ORCHESTRATOR_LABEL] = 100
    rig.host.add(
        100,
        ppid=1,
        pgid=100,
        command="python -m hermes_orchestrator daemon",
        lock=True,
        ignores_term=True,
    )
    rig.host.add(
        101,
        ppid=100,
        pgid=100,
        command="python -m hermes_orchestrator serve-console",
        port=True,
    )
    _healthy_on_start(rig)

    assert _restart(rig) == 0
    out = _output(capsys)
    assert [(row["pid"], row["signal"]) for row in out["signalled"]] == [
        (100, "SIGTERM"),
        (100, "SIGKILL"),
    ]
    assert out["signalled"][0]["reason"] == f"launchd:{ORCHESTRATOR_LABEL}"
    assert 100 not in rig.host.table


def test_a_missing_plist_is_refused_before_any_effect(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _loaded_job(rig)
    rig.launchd.plist.unlink()

    assert _restart(rig) == 1
    out = _output(capsys)
    assert out["phase"] == "refused"
    assert out["blocker"].startswith(
        f"no plist for {ORCHESTRATOR_LABEL} at {rig.launchd.plist}"
    )
    assert rig.mutations() == []
    assert rig.host.signals == []


_PRINT = b"""gui/501/com.josystem.hermes-orchestrator = {
\tactive count = 1
\tpath = /Users/me/Library/LaunchAgents/com.josystem.hermes-orchestrator.plist
\tstate = running
\truns = 7
\tpid = 4242
\tlast exit code = 78: EX_CONFIG
}
"""


def _launchctl(
    codes: dict[str, int], stdout: bytes = b""
) -> tuple[dr.LaunchctlControl, list[tuple[str, ...]]]:
    calls: list[tuple[str, ...]] = []

    def run(argv: tuple[str, ...], **_kw: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        return subprocess.CompletedProcess(
            argv, codes[argv[1]], stdout=stdout, stderr=b"boom"
        )

    return dr.LaunchctlControl(run, launch_agents_dir=Path("/agents")), calls


def test_launchctl_print_is_parsed_into_the_job_state() -> None:
    control, _ = _launchctl({"print": 0}, _PRINT)
    job = control.inspect(ORCHESTRATOR_LABEL)
    assert job == dr.JobState(
        label=ORCHESTRATOR_LABEL,
        loaded=True,
        pid=4242,
        plist="/Users/me/Library/LaunchAgents/com.josystem.hermes-orchestrator.plist",
        last_exit_code=78,
    )
    parsed = dr.parse_launchctl_print(_PRINT.decode())
    assert (parsed.running, parsed.runs) == (True, 7)


def test_launchctl_print_113_is_not_loaded_and_other_codes_prove_nothing() -> None:
    control, _ = _launchctl({"print": 113})
    job = control.inspect("x.label")
    assert (job.loaded, job.pid, job.plist) == (False, None, "/agents/x.label.plist")

    control, _ = _launchctl({"print": 5})
    with pytest.raises(dr.RestartBlocked) as blocked:
        control.inspect("x.label")
    assert blocked.value.phase == "resolve"
    assert "state is unproven" in blocked.value.blocker


@pytest.mark.parametrize("code", [0, 3, 113])
def test_launchctl_bootout_of_an_unloaded_job_is_not_a_failure(code: int) -> None:
    control, calls = _launchctl({"bootout": code})
    control.bootout("x.label")
    assert calls == [("launchctl", "bootout", f"gui/{os.getuid()}/x.label")]


def test_launchctl_bootout_and_bootstrap_failures_are_typed_blockers() -> None:
    control, _ = _launchctl({"bootout": 5, "bootstrap": 5})
    with pytest.raises(dr.RestartBlocked) as stop:
        control.bootout("x.label")
    assert stop.value.phase == "stop"
    assert stop.value.blocker.startswith("launchctl_bootout_failed:")
    with pytest.raises(dr.RestartBlocked) as start:
        control.bootstrap("x.label", "/agents/x.label.plist")
    assert start.value.phase == "start"
    assert start.value.blocker.startswith(
        f"launchctl bootstrap gui/{os.getuid()} /agents/x.label.plist exited 5"
    )


# -- the production host against a throwaway child ------------------------------------


_CHILD = """
import fcntl, signal, socket, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
lock = open(sys.argv[1], "a+")
fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
server = socket.socket()
server.bind(("127.0.0.1", 0))
server.listen(1)
print(server.getsockname()[1], flush=True)
while True:
    time.sleep(1)
"""


@pytest.mark.skipif(sys.platform != "darwin", reason="lsof and launchd are macOS")
def test_the_production_host_terms_then_kills_its_own_child(tmp_path: Path) -> None:
    lock = tmp_path / "daemon.lock"
    plist = tmp_path / "job.plist"
    plist.write_text("<plist/>", encoding="utf-8")
    child = subprocess.Popen(
        [sys.executable, "-c", _CHILD, str(lock)],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert child.stdout is not None
        port = int(child.stdout.readline())
        host = dr.PsutilHost()
        assert host.lock_holders(lock) == (child.pid,)
        assert host.port_listeners(port) == (child.pid,)

        class NotLoaded:
            def __init__(self) -> None:
                self.calls: list[str] = []

            def inspect(self, label: str) -> dr.JobState:
                return dr.JobState(label=label, loaded=False, plist=str(plist))

            def bootout(self, label: str) -> None:
                raise AssertionError("not loaded")

            def bootstrap(self, label: str, path: str) -> None:
                self.calls.append(label)

        launchd = NotLoaded()
        ports = dr.RestartPorts(host=host, launchd=launchd, clock=dr.SystemClock())
        report = dr.stop_and_start(
            ports,
            labels=["test.job"],
            lock_path=lock,
            port=port,
            term_grace=1.0,
            kill_grace=5.0,
        )
        child.wait(timeout=5)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()

    assert child.returncode == -signal.SIGKILL
    assert [(row["pid"], row["signal"]) for row in report.signalled] == [
        (child.pid, "SIGTERM"),
        (child.pid, "SIGKILL"),
    ]
    assert launchd.calls == ["test.job"]
    assert host.lock_holders(lock) == ()
    assert host.port_listeners(port) == ()


def _lock_is_held(path: Path) -> bool:
    with path.open("a+") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return False
