"""INFRA-626: the one supported restart of the daemon and console.

``launchctl kickstart -k`` signals only the launchd job's own pid (a
``uv run`` wrapper). The python grandchild that holds ``daemon.lock`` can
outlive it, and every new instance then crash-loops on
``DaemonAlreadyRunning`` (INFRA-616 section 3a). This module replaces that
kickstart with a restart that proves the old processes are gone:

1. **Resolve.** The targets are found from evidence, never by name: the
   launchd job's pid, whatever holds ``daemon.lock``, and whatever
   listens on the console port. ``lsof`` lists every process that has
   ``daemon.lock`` open, including a probe that opens it for an instant
   (INFRA-613's ``daemon_lock_held``, the orchestrator-workspace fence),
   so an opener is a lock root only when it is seen both before and
   after the stop, or when ``F_GETLK`` proves the lock held and it is
   still an opener on a third look. Each root brings its process tree: its
   descendants in its own process group, and, when the group is
   launchd-parented (its topmost member has ppid 1), the group's wrapper
   ancestors. A descendant in another process group (a worker or an
   applier started in its own session) is spared and reported. This
   process is never a target, and a restart that runs in the process
   group of any target is refused before any effect.
2. **Stop.** ``launchctl bootout`` unloads each job, so launchd's
   ``KeepAlive`` cannot relaunch it while the old processes are still
   stopping. A job that is already not loaded is skipped, so a restart
   that stopped half way converges when run again.
3. **Terminate.** SIGTERM to every target still alive, a bounded wait,
   then the targets are resolved again (a console respawned during the
   grace is one) and SIGKILL goes to every one still alive, with a
   second bounded wait. Every signal goes to one exact
   ``(pid, create_time)``, so a reused pid is never signalled.
4. **Verify.** Nothing may still hold ``daemon.lock`` or listen on the
   port. A new holder is named as the blocker.
5. **Start.** ``launchctl bootstrap`` from the plist launchd reported,
   retried with backoff. Whatever happens after a job is booted out (a
   blocker, an exception), every job this restart booted out is
   bootstrapped again, so launchd's ``KeepAlive`` is never left off. A
   job still not loaded at the end is named in the blocker with the
   exact ``launchctl bootstrap`` command that starts it.
6. **Wait.** The ``restart`` command waits for a ``daemon.started`` and a
   ``console.started`` event newer than the restart (``--apply``'s
   applier does its own generation-exact wait instead).

A restart holds ``<state-dir>/restart.lock`` (``flock``) for the whole
run, the health wait included, so a second restart is refused (or, for
the applier, waits) instead of interleaving. The lock is released by
the kernel if the process dies.

Every boundary is a port (:class:`RestartHost`, :class:`LaunchdControl`,
:class:`Clock`), so tests fake the process table, launchctl and time.
"""

from __future__ import annotations

import fcntl
import os
import signal
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

#: SIGTERM grace before SIGKILL. The daemon's SIGTERM handler runs only
#: when its event loop is free (INFRA-616 3a.2), and launchd's own
#: ``ExitTimeOut`` is 15 s, so this waits a little longer than launchd.
TERM_GRACE_SECONDS = 20.0
#: How long a SIGKILLed process may take to disappear before it is the
#: blocker.
KILL_GRACE_SECONDS = 10.0
#: How often the restart re-reads the process table and the journal.
POLL_SECONDS = 0.5
#: ``launchctl bootstrap`` attempts per job, and the first backoff
#: between them (doubled after each failure).
BOOTSTRAP_ATTEMPTS = 3
BOOTSTRAP_BACKOFF_SECONDS = 2.0
#: How long the applier's restart waits for another restart to finish.
APPLIER_LOCK_WAIT_SECONDS = 600.0
LOCK_FILENAME = "restart.lock"
#: The services whose ``<service>.started`` events prove a restart.
HEALTH_SERVICES: tuple[str, ...] = ("daemon", "console")


class RestartBlocked(RuntimeError):
    """The restart stopped at ``phase`` for the exact ``blocker``."""

    def __init__(self, phase: str, blocker: str) -> None:
        super().__init__(f"{phase}: {blocker}")
        self.phase = phase
        self.blocker = blocker


# -- ports ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Proc:
    """One observed process. ``(pid, create_time)`` is its identity."""

    pid: int
    ppid: int
    pgid: int
    create_time: float
    command: str

    def describe(self) -> dict[str, Any]:
        return {"pid": self.pid, "pgid": self.pgid, "command": self.command}


@dataclass(frozen=True, slots=True)
class JobState:
    """What ``launchctl print`` proved about one job."""

    label: str
    loaded: bool
    pid: int | None = None
    plist: str | None = None
    last_exit_code: int | None = None


class RestartHost(Protocol):
    """The process table, open-file and socket owners, and signals."""

    def own_pid(self) -> int: ...

    def processes(self) -> Sequence[Proc]: ...

    def lock_holders(self, path: Path) -> tuple[int, ...]:
        """Pids with ``path`` open; raises :class:`RestartBlocked` if unknown."""
        ...

    def lock_held(self, path: Path) -> bool:
        """Whether any process holds the lock on ``path`` (``F_GETLK``)."""
        ...

    def port_listeners(self, port: int) -> tuple[int, ...]:
        """Pids listening on TCP ``port``; raises if unknown."""
        ...

    def alive(self, proc: Proc) -> bool: ...

    def send(self, proc: Proc, sig: int) -> bool:
        """Signal exactly ``proc``; ``False`` when it is gone or reused."""
        ...


class LaunchdControl(Protocol):
    def inspect(self, label: str) -> JobState:
        """Raises :class:`RestartBlocked` when launchd's answer proves nothing."""
        ...

    def bootout(self, label: str) -> None: ...

    def bootstrap(self, label: str, plist: str) -> None: ...


class Clock(Protocol):
    def now(self) -> datetime: ...

    def monotonic(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


@dataclass(frozen=True, slots=True)
class RestartPorts:
    host: RestartHost
    launchd: LaunchdControl
    clock: Clock


# -- production ports ----------------------------------------------------------


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def _lsof_pids(argv: Sequence[str], what: str) -> tuple[int, ...]:
    """``lsof -t``: rc 0 lists pids, rc 1 with no output means none."""

    try:
        completed = subprocess.run(
            list(argv), capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RestartBlocked("resolve", f"cannot read {what}: {error}") from error
    pids = tuple(
        sorted({int(line) for line in completed.stdout.split() if line.isdigit()})
    )
    if completed.returncode == 0 or (completed.returncode == 1 and not pids):
        return pids
    raise RestartBlocked(
        "resolve",
        f"cannot read {what}: {' '.join(argv)} exited {completed.returncode}: "
        f"{completed.stderr.strip()[:200]}",
    )


class PsutilHost:
    """Production host: psutil table, ``lsof`` owners, identity-checked kill."""

    def own_pid(self) -> int:
        return os.getpid()

    def processes(self) -> Sequence[Proc]:
        import psutil

        table: list[Proc] = []
        for process in psutil.process_iter(["pid", "ppid", "create_time", "cmdline"]):
            info = process.info
            try:
                pgid = os.getpgid(int(info["pid"]))
            except OSError:
                continue
            if info.get("create_time") is None:
                continue
            table.append(
                Proc(
                    pid=int(info["pid"]),
                    ppid=int(info["ppid"] or 0),
                    pgid=pgid,
                    create_time=float(info["create_time"]),
                    command=" ".join(info.get("cmdline") or ()) or "?",
                )
            )
        return table

    def lock_holders(self, path: Path) -> tuple[int, ...]:
        if not path.exists():
            return ()
        return _lsof_pids(("lsof", "-t", "--", str(path)), f"holders of {path}")

    def lock_held(self, path: Path) -> bool:
        from hermes_orchestrator.activation import daemon_lock_held

        return daemon_lock_held(path)

    def port_listeners(self, port: int) -> tuple[int, ...]:
        return _lsof_pids(
            ("lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"),
            f"listeners on port {port}",
        )

    def alive(self, proc: Proc) -> bool:
        from hermes_orchestrator.processes import PsutilProcessInfo

        return PsutilProcessInfo().is_running(proc.pid, proc.create_time)

    def send(self, proc: Proc, sig: int) -> bool:
        import psutil

        try:
            process = psutil.Process(proc.pid)
            if abs(process.create_time() - proc.create_time) > 1e-3:
                return False
            process.send_signal(sig)
        except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied):
            # Not delivered: a survivor is then the terminate blocker.
            return False
        return True


@dataclass(frozen=True, slots=True)
class LaunchctlPrint:
    """The fields read from ``launchctl print gui/<uid>/<label>``."""

    pid: int | None
    path: str | None
    last_exit_code: int | None
    running: bool
    runs: int | None


def parse_launchctl_print(text: str) -> LaunchctlPrint:
    """The one parser of ``launchctl print`` output (restart and the
    crash-loop read, ``cli._daemon_launchd_status``)."""

    import re

    pid = re.search(r"^\s*pid = (\d+)", text, re.MULTILINE)
    path = re.search(r"^\s*path = (\S.*)$", text, re.MULTILINE)
    code = re.search(r"last exit code = (-?\d+)", text)
    runs = re.search(r"\bruns = (\d+)", text)
    return LaunchctlPrint(
        pid=int(pid.group(1)) if pid else None,
        path=path.group(1).strip() if path else None,
        last_exit_code=int(code.group(1)) if code else None,
        running=re.search(r"state = running", text) is not None,
        runs=int(runs.group(1)) if runs else None,
    )


def bootstrap_command(plist: str) -> str:
    """The exact command that loads a job this restart could not."""

    return f"launchctl bootstrap gui/{os.getuid()} {plist}"


class LaunchctlControl:
    """Production launchd port: ``launchctl print/bootout/bootstrap``."""

    def __init__(
        self,
        run: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
        *,
        launch_agents_dir: Path | None = None,
    ) -> None:
        self._run = run
        self._agents = launch_agents_dir or Path.home() / "Library" / "LaunchAgents"

    @staticmethod
    def _target(label: str) -> str:
        return f"gui/{os.getuid()}/{label}"

    def _call(
        self, argv: Sequence[str], phase: str
    ) -> subprocess.CompletedProcess[bytes]:
        try:
            return self._run(tuple(argv), check=False, capture_output=True, timeout=90)
        except (OSError, subprocess.SubprocessError) as error:
            raise RestartBlocked(phase, f"{' '.join(argv)} failed: {error}") from error

    def inspect(self, label: str) -> JobState:
        from hermes_orchestrator.jobs_migration import LAUNCHCTL_NOT_LOADED

        probe = self._call(("launchctl", "print", self._target(label)), "resolve")
        if probe.returncode == LAUNCHCTL_NOT_LOADED:
            return JobState(
                label=label,
                loaded=False,
                plist=str(self._agents / f"{label}.plist"),
            )
        if probe.returncode != 0:
            raise RestartBlocked(
                "resolve",
                f"launchctl print {self._target(label)} exited "
                f"{probe.returncode}; the job's state is unproven",
            )
        parsed = parse_launchctl_print((probe.stdout or b"").decode("utf-8", "replace"))
        return JobState(
            label=label,
            loaded=True,
            pid=parsed.pid,
            plist=parsed.path or str(self._agents / f"{label}.plist"),
            last_exit_code=parsed.last_exit_code,
        )

    def bootout(self, label: str) -> None:
        result = self._call(("launchctl", "bootout", self._target(label)), "stop")
        from hermes_orchestrator.jobs_migration import LAUNCHCTL_NOT_LOADED

        # 3 ("No such process") and 113: already not loaded.
        if result.returncode not in (0, 3, LAUNCHCTL_NOT_LOADED):
            # The same typed code ``jobs migrate-launchd`` refuses with.
            raise RestartBlocked(
                "stop",
                f"launchctl_bootout_failed: launchctl bootout "
                f"{self._target(label)} exited "
                f"{result.returncode}: "
                f"{(result.stderr or b'').decode('utf-8', 'replace').strip()[:200]}",
            )

    def bootstrap(self, label: str, plist: str) -> None:
        result = self._call(
            ("launchctl", "bootstrap", f"gui/{os.getuid()}", plist), "start"
        )
        if result.returncode != 0:
            raise RestartBlocked(
                "start",
                f"{bootstrap_command(plist)} exited "
                f"{result.returncode}: "
                f"{(result.stderr or b'').decode('utf-8', 'replace').strip()[:200]}",
            )


def production_ports() -> RestartPorts:
    return RestartPorts(
        host=PsutilHost(), launchd=LaunchctlControl(), clock=SystemClock()
    )


# -- the restart lock ------------------------------------------------------------


@contextmanager
def restart_lock(
    state_dir: Path, *, clock: Clock, wait_seconds: float = 0.0
) -> Iterator[None]:
    """Hold ``<state_dir>/restart.lock`` or refuse ``restart_in_progress``."""

    path = state_dir / LOCK_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+", encoding="utf-8")
    try:
        deadline = clock.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if clock.monotonic() >= deadline:
                    handle.seek(0)
                    holder = handle.read().strip() or "unknown"
                    raise RestartBlocked(
                        "refused",
                        f"restart_in_progress: another restart holds {path} "
                        f"(pid {holder}); wait for it to finish, then re-run",
                    ) from None
                clock.sleep(POLL_SECONDS)
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        yield
    finally:
        handle.close()


# -- resolve ---------------------------------------------------------------------

#: The root reasons a plan carries across the stop: launchd's own pid and
#: the port listener. A lock root is re-proven after the stop instead
#: (:func:`_lock_roots`), so a pid that only opened ``daemon.lock`` for an
#: instant before the stop is never carried into a signal.
_CARRIED_ROOTS = ("launchd:", "port")


@dataclass(slots=True)
class Plan:
    jobs: list[JobState]
    targets: dict[int, Proc]
    #: why each target is one: ``launchd:<label>``, ``lock``, ``port``,
    #: ``tree``.
    reasons: dict[int, str]
    #: the root reason each target descends from.
    origins: dict[int, str]
    #: the pids ``lsof`` saw with ``daemon.lock`` open at resolve time.
    lock_openers: frozenset[int]
    spared: list[Proc] = field(default_factory=list)


@dataclass(slots=True)
class _Tree:
    targets: dict[int, Proc]
    reasons: dict[int, str]
    origins: dict[int, str]
    spared: list[Proc]


def _tree(
    roots: Iterable[tuple[int, str]], table: Sequence[Proc], own_pid: int
) -> _Tree:
    by_pid = {proc.pid: proc for proc in table}
    children: dict[int, list[Proc]] = {}
    for proc in table:
        children.setdefault(proc.ppid, []).append(proc)
    targets: dict[int, Proc] = {}
    reasons: dict[int, str] = {}
    origins: dict[int, str] = {}
    spared: dict[int, Proc] = {}

    def add(proc: Proc, reason: str, origin: str) -> None:
        if proc.pid == own_pid or proc.pid <= 1 or proc.pid in targets:
            return
        targets[proc.pid] = proc
        reasons[proc.pid] = reason
        origins[proc.pid] = origin

    roots = [(pid, reason) for pid, reason in roots if pid in by_pid]
    # Every root keeps its own reason, whichever root's tree also has it.
    for pid, reason in roots:
        add(by_pid[pid], reason, reason)
    for pid, reason in roots:
        root = by_pid[pid]
        # The launchd wrappers above a root share its group; the climb is
        # kept only when the group's topmost member is launchd-parented,
        # so a lock holder run from a shell never brings the shell.
        chain: list[Proc] = []
        cursor = root
        while (parent := by_pid.get(cursor.ppid)) is not None and (
            parent.pgid == root.pgid and parent.pid > 1
        ):
            chain.append(parent)
            cursor = parent
        if cursor.ppid == 1:
            for ancestor in chain:
                add(ancestor, "tree", origins.get(root.pid, reason))
    # Descendants in a target's own group are the job's; another group
    # (its own session) is detached work that must survive the restart.
    frontier = list(targets.values())
    while frontier:
        proc = frontier.pop()
        for child in children.get(proc.pid, ()):
            if child.pid in targets or child.pid == own_pid:
                continue
            if child.pgid == proc.pgid:
                add(child, "tree", origins[proc.pid])
                frontier.append(child)
            else:
                spared[child.pid] = child
    return _Tree(
        targets,
        reasons,
        origins,
        [p for p in spared.values() if p.pid not in targets],
    )


def resolve(
    ports: RestartPorts,
    *,
    labels: Sequence[str],
    lock_path: Path,
    port: int,
) -> Plan:
    """Every job and process this restart stops, with no effect yet."""

    jobs = [ports.launchd.inspect(label) for label in labels]
    table = ports.host.processes()
    lock_openers = frozenset(ports.host.lock_holders(lock_path))
    roots: list[tuple[int, str]] = [
        (job.pid, f"launchd:{job.label}") for job in jobs if job.pid
    ]
    roots += [(pid, "lock") for pid in sorted(lock_openers)]
    roots += [(pid, "port") for pid in ports.host.port_listeners(port)]
    own = ports.host.own_pid()
    tree = _tree(roots, table, own)
    own_proc = next((p for p in table if p.pid == own), None)
    # Any target in this process's own group -- the job's, or an orphan's
    # with no job pid at all -- would take the restart down with it.
    shared = (
        sorted(p.pid for p in tree.targets.values() if p.pgid == own_proc.pgid)
        if own_proc is not None
        else []
    )
    if shared:
        raise RestartBlocked(
            "refused",
            f"restart_inside_job: this process (pid {own}) is in process "
            f"group {own_proc.pgid if own_proc else '?'} with the restart's "
            f"targets (pids {', '.join(map(str, shared))}); stopping them "
            "would stop the restart itself. Run it from outside the daemon.",
        )
    for job in jobs:
        if not job.plist or not Path(job.plist).is_file():
            raise RestartBlocked(
                "refused",
                f"no plist for {job.label} at {job.plist}; the job could "
                "not be started again after it is stopped",
            )
    return Plan(
        jobs=jobs,
        targets=tree.targets,
        reasons=tree.reasons,
        origins=tree.origins,
        lock_openers=lock_openers,
        spared=tree.spared,
    )


def _lock_roots(
    ports: RestartPorts, lock_path: Path, before: frozenset[int]
) -> list[int]:
    """The ``daemon.lock`` openers that count as holders after the stop.

    An opener seen both before and after the stop counts. One seen only
    once counts only when ``F_GETLK`` proves the lock is held right now
    and a third ``lsof`` still lists it. macOS reports no holder pid for
    a ``flock`` (``l_pid`` is -1), so the proof is that the lock is held
    and this pid still has it open, never a pid match.
    """

    after = set(ports.host.lock_holders(lock_path))
    roots = before & after
    once = (before | after) - roots
    if once and ports.host.lock_held(lock_path):
        roots |= once & set(ports.host.lock_holders(lock_path))
    return sorted(roots)


# -- stop, terminate, verify, start ------------------------------------------------


def _wait_gone(
    ports: RestartPorts, procs: Sequence[Proc], seconds: float
) -> list[Proc]:
    deadline = ports.clock.monotonic() + seconds
    while True:
        alive = [proc for proc in procs if ports.host.alive(proc)]
        if not alive or ports.clock.monotonic() >= deadline:
            return alive
        ports.clock.sleep(POLL_SECONDS)


def _holders(ports: RestartPorts, lock_path: Path, port: int) -> list[str]:
    table = {proc.pid: proc for proc in ports.host.processes()}

    def name(pid: int) -> str:
        proc = table.get(pid)
        return f"pid {pid} ({proc.command if proc else 'not in the process table'})"

    found: list[str] = []
    # An opener with no lock held is a probe, not a holder.
    if ports.host.lock_held(lock_path):
        openers = ports.host.lock_holders(lock_path)
        found += [f"{lock_path} held by {name(pid)}" for pid in openers] or [
            f"{lock_path} held by a process lsof does not list"
        ]
    found += [
        f"port {port} held by {name(pid)}" for pid in ports.host.port_listeners(port)
    ]
    return found


def _loaded(ports: RestartPorts, label: str) -> bool:
    try:
        return ports.launchd.inspect(label).loaded
    except RestartBlocked:
        return False


def _start_jobs(
    ports: RestartPorts, jobs: Sequence[JobState], *, skip_loaded: bool
) -> list[str]:
    """Bootstrap each job, retrying with backoff; one blocker per job
    still not loaded, naming the exact command that starts it."""

    failures: list[str] = []
    for job in jobs:
        assert job.plist is not None  # resolve() proved it exists
        if skip_loaded and _loaded(ports, job.label):
            continue
        delay = BOOTSTRAP_BACKOFF_SECONDS
        error: str | None = None
        for attempt in range(1, BOOTSTRAP_ATTEMPTS + 1):
            try:
                ports.launchd.bootstrap(job.label, job.plist)
                error = None
                break
            except Exception as failure:  # the restore must never be skipped
                error = getattr(failure, "blocker", None) or str(failure)
            # A failed bootstrap can still have loaded the job.
            if _loaded(ports, job.label):
                error = None
                break
            if attempt < BOOTSTRAP_ATTEMPTS:
                ports.clock.sleep(delay)
                delay *= 2
        if error is not None:
            failures.append(
                f"{job.label} is not loaded after {BOOTSTRAP_ATTEMPTS} "
                f"bootstrap attempts ({error}); start it with: "
                f"{bootstrap_command(job.plist)}"
            )
    return failures


@dataclass(slots=True)
class StopReport:
    jobs: list[dict[str, Any]]
    signalled: list[dict[str, Any]]
    spared: list[dict[str, Any]]
    started_at: str


def stop_and_start(
    ports: RestartPorts,
    *,
    labels: Sequence[str],
    lock_path: Path,
    port: int,
    term_grace: float = TERM_GRACE_SECONDS,
    kill_grace: float = KILL_GRACE_SECONDS,
    progress: list[dict[str, Any]] | None = None,
) -> StopReport:
    """Steps 1-5. Raises :class:`RestartBlocked` naming the exact blocker.

    The caller holds :func:`restart_lock`. ``progress`` collects each
    signal as it is sent, so a blocker still reports what was done.
    ``started_at`` is taken immediately before the bootstrap, so a start
    event proves the new job, never one from before or during the stop.
    """

    signalled: list[dict[str, Any]] = [] if progress is None else progress
    plan = resolve(ports, labels=labels, lock_path=lock_path, port=port)
    booted_out: list[JobState] = []
    spared: list[Proc] = []
    targets: dict[int, Proc] = {}
    try:
        # Stop: unload each job so launchd cannot relaunch it mid-cleanup.
        for job in plan.jobs:
            if job.loaded:
                booted_out.append(job)
                ports.launchd.bootout(job.label)
                after = ports.launchd.inspect(job.label)
                if after.loaded:
                    raise RestartBlocked(
                        "stop",
                        f"launchctl bootout left {job.label} loaded (pid {after.pid})",
                    )
        targets, spared = _terminate(
            ports,
            plan,
            lock_path=lock_path,
            port=port,
            term_grace=term_grace,
            kill_grace=kill_grace,
            signalled=signalled,
        )
        holders = _holders(ports, lock_path, port)
        if holders:
            raise RestartBlocked(
                "verify",
                "after stopping every target, " + "; ".join(holders),
            )
    except BaseException as error:
        # Never leave a booted-out job unloaded: its KeepAlive is the
        # daemon's only way back.
        failures = _start_jobs(ports, booted_out, skip_loaded=True)
        if failures:
            note = "; ".join(failures)
            if isinstance(error, RestartBlocked):
                raise RestartBlocked(error.phase, f"{error.blocker}; {note}") from error
            error.add_note(note)
        raise

    started_at = ports.clock.now().isoformat()
    failures = _start_jobs(ports, plan.jobs, skip_loaded=False)
    if failures:
        raise RestartBlocked("start", "; ".join(failures))

    spared_all = {p.pid: p for p in [*plan.spared, *spared] if p.pid not in targets}
    return StopReport(
        jobs=[
            {"label": job.label, "was_loaded": job.loaded, "pid": job.pid}
            for job in plan.jobs
        ],
        signalled=signalled,
        spared=[proc.describe() for proc in spared_all.values()],
        started_at=started_at,
    )


def _terminate(
    ports: RestartPorts,
    plan: Plan,
    *,
    lock_path: Path,
    port: int,
    term_grace: float,
    kill_grace: float,
    signalled: list[dict[str, Any]],
) -> tuple[dict[int, Proc], list[Proc]]:
    """SIGTERM, grace, re-resolve, SIGKILL, grace. Returns every target
    and every spared process."""

    # Re-resolve after the stop: orphans the bootout left behind are now
    # reparented, and a lock or port may have changed hands. ``alive``
    # checks the exact (pid, create_time), so a pid reused since the plan
    # is never a root here.
    # Carried roots first, so a target keeps its plan reason
    # (``launchd:<label>`` before ``lock``), as in :func:`resolve`.
    roots = [
        (proc.pid, plan.reasons[proc.pid])
        for proc in plan.targets.values()
        if plan.origins[proc.pid].startswith(_CARRIED_ROOTS) and ports.host.alive(proc)
    ]
    roots += [(pid, "lock") for pid in _lock_roots(ports, lock_path, plan.lock_openers)]
    roots += [(pid, "port") for pid in ports.host.port_listeners(port)]
    first = _tree(roots, ports.host.processes(), ports.host.own_pid())
    reasons = dict(first.reasons)

    def record(proc: Proc, sig: signal.Signals, delivered: bool) -> None:
        signalled.append(
            {
                **proc.describe(),
                "reason": reasons.get(proc.pid, plan.reasons.get(proc.pid)),
                "signal": sig.name,
                "delivered": delivered,
            }
        )

    alive = [proc for proc in first.targets.values() if ports.host.alive(proc)]
    for proc in alive:
        record(proc, signal.SIGTERM, ports.host.send(proc, signal.SIGTERM))
    survivors = _wait_gone(ports, alive, term_grace)

    # Re-resolve after the grace: a survivor may have respawned a child
    # (a console) meanwhile, and a new port listener is a target too.
    roots = [(proc.pid, reasons[proc.pid]) for proc in survivors]
    roots += [(pid, "port") for pid in ports.host.port_listeners(port)]
    second = _tree(roots, ports.host.processes(), ports.host.own_pid())
    for pid, reason in second.reasons.items():
        reasons.setdefault(pid, reason)
    to_kill = [proc for proc in second.targets.values() if ports.host.alive(proc)]
    for proc in to_kill:
        record(proc, signal.SIGKILL, ports.host.send(proc, signal.SIGKILL))
    unkillable = _wait_gone(ports, to_kill, kill_grace)
    if unkillable:
        raise RestartBlocked(
            "terminate",
            "still alive after SIGKILL and "
            f"{kill_grace:g}s: "
            + "; ".join(f"pid {p.pid} ({p.command})" for p in unkillable),
        )
    targets = {**first.targets, **second.targets}
    return targets, [*first.spared, *second.spared]


# -- health ------------------------------------------------------------------------


def await_health(
    ports: RestartPorts,
    *,
    activator: Any,
    database: Any,
    since: str,
    timeout: float,
    launchd_detail: Callable[[], str] = lambda: "",
) -> dict[str, dict[str, Any]]:
    """Wait for each :data:`HEALTH_SERVICES` start newer than ``since``.

    With an active runtime the proof is the event carrying its exact
    generation (``RuntimeActivator.find_service_start``); with none, the
    newest start that matched (``matches_active``) after bootstrapping.
    On timeout the blocker names, per service, what came back
    (``describe_service_probe``), the newest startup milestone, and
    launchd's view of the job.
    """

    current = activator.current()
    deadline = ports.clock.monotonic() + timeout
    waited_from = ports.clock.monotonic()
    while True:
        proofs: dict[str, dict[str, Any]] = {}
        for service in HEALTH_SERVICES:
            proof = _service_proof(activator, database, service, current, since)
            if proof is not None:
                proofs[service] = proof
        if len(proofs) == len(HEALTH_SERVICES):
            return proofs
        if ports.clock.monotonic() >= deadline:
            generation = None if current is None else current.generation
            seen = "; ".join(
                activator.describe_service_probe(
                    service, generation=generation, since=since
                )
                for service in HEALTH_SERVICES
            )
            milestone = activator.startup_milestone(since=since)
            detail = launchd_detail()
            raise RestartBlocked(
                "health",
                f"waited {ports.clock.monotonic() - waited_from:g}s of "
                f"{timeout:g}s since {since} for "
                + ", ".join(f"{s}.started" for s in HEALTH_SERVICES)
                + f" (activation_generation={generation}); saw {seen}; "
                f"newest startup milestone: {milestone or 'none'}"
                + (f"; {detail}" if detail else ""),
            )
        ports.clock.sleep(POLL_SECONDS)


def _service_proof(
    activator: Any, database: Any, service: str, current: Any, since: str
) -> dict[str, Any] | None:
    if current is not None:
        return activator.find_service_start(
            service, generation=current.generation, since=since
        )
    import json

    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND occurred_at >= ? ORDER BY sequence DESC LIMIT 20",
        (f"{service}.started", since),
    ).fetchall()
    for row in rows:
        payload = json.loads(str(row["payload_json"]))
        if payload.get("matches_active"):
            return payload
    return None


def labels_to_restart(
    launchd: LaunchdControl, orchestrator: str, operations: str
) -> list[str]:
    """The orchestrator job, plus the legacy operations console job unless
    launchd proves it is not loaded (INFRA-559 made the console a daemon
    child). An operations job launchd cannot describe stays in the list,
    so :func:`resolve` names the exact blocker before any effect."""

    try:
        loaded = launchd.inspect(operations).loaded
    except RestartBlocked:
        loaded = True
    return [orchestrator, operations] if loaded else [orchestrator]
