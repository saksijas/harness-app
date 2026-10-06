"""M4R Task 5: is the agent's process alive, and how much CPU has its process
tree used (spec §3.3, R2).

The heartbeat tells a long quiet command (a test suite, CPU advancing) from
a hung one (CPU flat) by the user+system CPU of the session's pid and every
descendant: the CLI's tools are its children or grandchildren. CPU of
children that already exited and were reaped counts too (Linux cutime and
cstime, `ps -S` on macOS), so `make` reaping one compiler after another is
not flat.

- Linux: `/proc/*/stat`, read once per call.
- macOS: `ps -A -S -o pid=,ppid=,time=` (5 s timeout).
- Anything else: `NullProbe` (liveness only; CPU is never measurable).

Liveness comes from kill(pid, 0), never from /proc alone: with `hidepid=2`
another user's process has no /proc entry, and on a server the session pid
is the root-owned sudo hop (EPERM means it exists). /proc only adds "a
zombie is not alive".

Every method is blocking (a /proc scan, a `ps` run): the heartbeat calls
them from a thread, never on the event loop. None of them raises for a
vanished, unreadable or garbled process; "not measurable" is None.
"""

import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Protocol

PS_ARGV = ("/bin/ps", "-A", "-S", "-o", "pid=,ppid=,time=")
PS_TIMEOUT_SECONDS = 5.0
PS_ENV = {"PATH": "/bin:/usr/bin", "LC_ALL": "C"}

Kill = Callable[[int, int], None]


class ProcessProbe(Protocol):
    def alive(self, pid: int) -> bool:
        """The process exists and is not a zombie. Never raises."""
        ...

    def tree_cpu_seconds(self, pid: int) -> float | None:
        """User+system CPU of `pid` and its descendants (exited, reaped
        children included); None when it cannot be measured."""
        ...


def _valid(pid: object) -> bool:
    """A pid kill() may be given: 0 and negatives address process groups
    (-1: every process), and a bool is not a pid."""
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0


def _exists(kill: Kill, pid: int) -> bool:
    """kill(pid, 0): ESRCH is gone; EPERM (another user's, the root-owned
    sudo hop) exists; any other error is not proof of a death."""
    if not _valid(pid):
        return False
    try:
        kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def tree_sum(rows: Iterable[tuple[int, int, float]], root: int) -> float | None:
    """Sum the CPU of `root` and its descendants in (pid, ppid, cpu) rows;
    None when `root` is not among them. A ppid cycle (a corrupt or reused
    chain) is visited once."""
    cpu: dict[int, float] = {}
    children: dict[int, list[int]] = {}
    for pid, ppid, seconds in rows:
        cpu[pid] = seconds
        children.setdefault(ppid, []).append(pid)
    if root not in cpu:
        return None
    total, seen, todo = 0.0, set(), [root]
    while todo:
        pid = todo.pop()
        if pid in seen:
            continue
        seen.add(pid)
        total += cpu.get(pid, 0.0)
        todo.extend(children.get(pid, ()))
    return total


# --- Linux ------------------------------------------------------------------------


def parse_stat(text: str) -> tuple[str, int, int] | None:
    """(state, ppid, utime+stime+cutime+cstime in clock ticks) from a
    /proc/<pid>/stat line, or None. The command name is in parentheses and
    may hold spaces and parentheses itself: the fields start after the
    last ')'."""
    end = text.rfind(")")
    if end < 0:
        return None
    fields = text[end + 1 :].split()
    # fields[0] is field 3 (state); utime..cstime are fields 14..17.
    if len(fields) < 15:
        return None
    try:
        ppid = int(fields[1])
        ticks = sum(int(fields[i]) for i in range(11, 15))
    except ValueError:
        return None
    return fields[0], ppid, ticks


class LinuxProcProbe:
    def __init__(
        self,
        proc_root: Path = Path("/proc"),
        clk_tck: int | None = None,
        kill: Kill = os.kill,
    ) -> None:
        self.proc_root = proc_root
        self._clk_tck = clk_tck
        self._kill = kill

    @property
    def clk_tck(self) -> int:
        if self._clk_tck is None:
            self._clk_tck = int(os.sysconf("SC_CLK_TCK"))
        return self._clk_tck

    def alive(self, pid: int) -> bool:
        if not _exists(self._kill, pid):
            return False
        try:
            parsed = parse_stat((self.proc_root / str(pid) / "stat").read_text())
        except (OSError, UnicodeDecodeError):
            return True  # hidden (hidepid) or gone between the two reads
        return parsed is None or parsed[0] not in ("Z", "X", "x")

    def tree_cpu_seconds(self, pid: int) -> float | None:
        if not _valid(pid):
            return None
        rows: list[tuple[int, int, float]] = []
        try:
            entries = list(os.scandir(self.proc_root))
        except OSError:
            return None
        tck = self.clk_tck
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                parsed = parse_stat(Path(entry.path, "stat").read_text())
            except (OSError, UnicodeDecodeError):
                continue  # exited mid-scan, or not ours to read
            if parsed is not None:
                rows.append((int(entry.name), parsed[1], parsed[2] / tck))
        return tree_sum(rows, pid)


# --- macOS --------------------------------------------------------------------------


_PS_TIME = re.compile(r"(?:(\d+)-)?(?:(?:(\d+):)?(\d+):)?(\d+(?:\.\d+)?)")


def parse_ps_time(text: str) -> float | None:
    """Seconds from ps's time column: `[dd-][[hh:]mm:]ss[.cc]`; macOS lets
    minutes run past 59 (`95:47.26`). None for anything else."""
    m = _PS_TIME.fullmatch(text.strip())
    if m is None:
        return None
    days, hours, minutes, seconds = m.groups()
    return (
        int(days or 0) * 86400
        + int(hours or 0) * 3600
        + int(minutes or 0) * 60
        + float(seconds)
    )


def parse_ps(text: str) -> list[tuple[int, int, float]]:
    """(pid, ppid, cpu seconds) per well-formed `ps` line; others skipped."""
    rows = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 3 or not (parts[0].isdigit() and parts[1].isdigit()):
            continue
        if (seconds := parse_ps_time(parts[2])) is not None:
            rows.append((int(parts[0]), int(parts[1]), seconds))
    return rows


def _run_ps(argv: Sequence[str]) -> str:
    return subprocess.run(
        list(argv),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        env=dict(PS_ENV),
        timeout=PS_TIMEOUT_SECONDS,
        check=True,
    ).stdout


class MacPsProbe:
    def __init__(
        self,
        run: Callable[[Sequence[str]], str] = _run_ps,
        kill: Kill = os.kill,
    ) -> None:
        self._run = run
        self._kill = kill

    def alive(self, pid: int) -> bool:
        return _exists(self._kill, pid)

    def tree_cpu_seconds(self, pid: int) -> float | None:
        if not _valid(pid):
            return None
        try:
            out = self._run(PS_ARGV)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        return tree_sum(parse_ps(out), pid)


# --- anything else ----------------------------------------------------------------


class NullProbe:
    """Liveness only: CPU is never measurable, so an open tool can only
    overrun (spec §3.3)."""

    def __init__(self, kill: Kill = os.kill) -> None:
        self._kill = kill

    def alive(self, pid: int) -> bool:
        return _exists(self._kill, pid)

    def tree_cpu_seconds(self, pid: int) -> float | None:
        return None


def probe_for_host(platform: str | None = None) -> ProcessProbe:
    platform = sys.platform if platform is None else platform
    if platform.startswith("linux"):
        return LinuxProcProbe()
    if platform == "darwin":
        return MacPsProbe()
    return NullProbe()


def self_check(probe: ProcessProbe) -> str | None:
    """For doctor (Task 14): None when `probe` reads this process's own tree
    CPU, else why not. Blocking."""
    try:
        cpu = probe.tree_cpu_seconds(os.getpid())
    except Exception as exc:  # a probe must not raise; report it if it does
        return f"the process probe failed: {exc}"[:300]
    if cpu is None:
        return (
            "the process probe cannot read process CPU on this host, so hang "
            "detection for running tools is off (tool_overrun only)"
        )
    return None
