"""M4R Task 5: the process probe (spec §3.3, R2): is the agent's process
alive, and how much CPU has its process tree used.

Failure modes, written before the code (AGENTS.md):
1. the Linux reader sums only the pid itself, not its descendants (a test
   suite's workers are grandchildren of the CLI), or counts processes
   outside the tree;
2. it drops the CPU of children that already exited (`make` reaping one
   `cc` after another: their time moves to the parent's cutime/cstime), so
   a busy build looks flat;
3. a command name with spaces or parentheses (`(sd-pam)`, `a) b (c`)
   shifts the fields and reads the wrong numbers;
4. a /proc entry that vanished or cannot be read mid-scan, or a garbage
   line, raises instead of being skipped; a missing root pid is a number
   instead of None ("not measurable");
5. a corrupt or reused ppid chain (a cycle) loops forever;
6. `alive` trusts /proc: with `hidepid=2` another user's pid (the server's
   sbworker CLI) is invisible, and a missing directory would read as a
   dead session. Liveness must come from kill(pid, 0) (EPERM means it
   exists); /proc only adds "a zombie is not alive";
7. a pid of 0, a negative pid or a bool reaches kill() (0 and -1 address
   process groups and every process);
8. the macOS `ps` time column is misparsed: minutes past 59 (`95:47.26`),
   `hh:mm:ss`, `dd-hh:mm:ss`; or a failing, missing or hanging `ps` raises
   instead of "not measurable";
9. `probe_for_host` picks /proc on macOS or ps on Linux; an unknown host
   gets a probe that claims to measure CPU;
10. on this host, a busy child's tree CPU does not advance, or an idle
    (`sleep`) child's does (the real readers, not the parsers);
11. doctor's self check (Task 14) passes when the probe cannot read even
    its own process tree.
"""

import contextlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from switchboard.core.procprobe import (
    LinuxProcProbe,
    MacPsProbe,
    NullProbe,
    parse_ps,
    parse_ps_time,
    probe_for_host,
    self_check,
)


def stat_line(pid: int, comm: str, state: str, ppid: int, ut, st, cut=0, cst=0):
    """A /proc/<pid>/stat line (fields 1-22)."""
    after = [state, ppid, pid, pid, 0, -1, 4194304, 0, 0, 0, 0, ut, st, cut, cst]
    after += [20, 0, 1, 0, 12345]
    return f"{pid} ({comm}) " + " ".join(str(x) for x in after) + "\n"


def fake_proc(tmp_path: Path, procs: list[tuple]) -> Path:
    root = tmp_path / "proc"
    root.mkdir()
    for pid, comm, state, ppid, ut, st, *rest in procs:
        (root / str(pid)).mkdir()
        (root / str(pid) / "stat").write_text(
            stat_line(pid, comm, state, ppid, ut, st, *rest)
        )
    (root / "self").mkdir()  # not a pid: skipped
    (root / "meminfo").write_text("MemTotal: 1 kB\n")
    return root


def kills(gone=(), foreign=()):
    """A fake kill(pid, 0): ESRCH for `gone`, EPERM for `foreign`."""
    seen: list[int] = []

    def kill(pid: int, sig: int) -> None:
        assert sig == 0
        seen.append(pid)
        if pid in gone:
            raise ProcessLookupError(pid)
        if pid in foreign:
            raise PermissionError(pid)

    kill.seen = seen  # type: ignore[attr-defined]
    return kill


# --- Linux (/proc) ------------------------------------------------------------


def test_linux_sums_the_whole_tree_with_reaped_children(tmp_path):  # (1, 2)
    root = fake_proc(
        tmp_path,
        [
            (1, "systemd", "S", 0, 900, 900),
            (100, "claude", "S", 1, 200, 100),  # the CLI
            (200, "bash", "S", 100, 10, 10, 300, 100),  # reaped children: 400
            (300, "pytest", "R", 200, 500, 50),
            (301, "python3", "R", 300, 70, 30),  # a grandchild's child
            (400, "other", "R", 1, 5000, 5000),  # outside the tree
        ],
    )
    probe = LinuxProcProbe(proc_root=root, clk_tck=100, kill=kills())
    # (200 + 100) + (10 + 10 + 300 + 100) + (500 + 50) + (70 + 30) = 1370 ticks
    assert probe.tree_cpu_seconds(100) == pytest.approx(13.70)
    assert probe.tree_cpu_seconds(300) == pytest.approx(6.50)


def test_linux_comm_with_spaces_and_parens(tmp_path):  # (3)
    root = fake_proc(
        tmp_path,
        [
            (10, "a) b (c", "S", 1, 100, 0),
            (11, "(sd-pam)", "S", 10, 0, 50),
            (12, "x y", "R", 11, 25, 25),
        ],
    )
    probe = LinuxProcProbe(proc_root=root, clk_tck=100, kill=kills())
    assert probe.tree_cpu_seconds(10) == pytest.approx(2.0)


def test_linux_skips_bad_entries_and_missing_root_is_none(tmp_path):  # (4)
    root = fake_proc(
        tmp_path,
        [(10, "cli", "S", 1, 100, 0), (11, "child", "S", 10, 100, 0)],
    )
    (root / "12").mkdir()  # vanished between listdir and read: no stat
    (root / "13").mkdir()
    (root / "13" / "stat").write_text("garbage without parens\n")
    (root / "14").mkdir()
    (root / "14" / "stat").write_text("14 (short) S 10\n")  # too few fields
    probe = LinuxProcProbe(proc_root=root, clk_tck=100, kill=kills())
    assert probe.tree_cpu_seconds(10) == pytest.approx(2.0)
    assert probe.tree_cpu_seconds(999) is None
    assert (
        LinuxProcProbe(proc_root=tmp_path / "nope", clk_tck=100).tree_cpu_seconds(10)
        is None
    )


def test_linux_ppid_cycle_terminates(tmp_path):  # (5)
    root = fake_proc(
        tmp_path,
        [(10, "a", "S", 11, 100, 0), (11, "b", "S", 10, 100, 0)],
    )
    probe = LinuxProcProbe(proc_root=root, clk_tck=100, kill=kills())
    assert probe.tree_cpu_seconds(10) == pytest.approx(2.0)


def test_linux_alive_comes_from_kill_and_zombies_are_dead(tmp_path):  # (6)
    root = fake_proc(
        tmp_path,
        [(10, "cli", "S", 1, 1, 1), (11, "dead", "Z", 1, 1, 1)],
    )
    kill = kills(gone={12}, foreign={20})
    probe = LinuxProcProbe(proc_root=root, clk_tck=100, kill=kill)
    assert probe.alive(10) is True
    assert probe.alive(11) is False  # a zombie: exited, not reaped yet
    assert probe.alive(12) is False  # ESRCH
    # hidepid=2: another user's pid has no /proc entry, kill says EPERM.
    assert not (root / "20").exists()
    assert probe.alive(20) is True


@pytest.mark.parametrize("pid", [0, -1, -100, True, False])
def test_bad_pids_never_reach_kill(tmp_path, pid):  # (7)
    kill = kills()
    for probe in (
        LinuxProcProbe(proc_root=tmp_path, clk_tck=100, kill=kill),
        MacPsProbe(run=lambda argv: "", kill=kill),
        NullProbe(kill=kill),
    ):
        assert probe.alive(pid) is False
        assert probe.tree_cpu_seconds(pid) is None
    assert kill.seen == []


# --- macOS (ps) -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("0:00.03", 0.03),
        ("0:31.94", 31.94),
        ("95:47.26", 95 * 60 + 47.26),
        ("1:02:03.45", 3600 + 2 * 60 + 3.45),
        ("2-01:02:03", 2 * 86400 + 3600 + 2 * 60 + 3),
        ("12", 12.0),
    ],
)
def test_ps_time_formats(text, seconds):  # (8)
    assert parse_ps_time(text) == pytest.approx(seconds)


@pytest.mark.parametrize("text", ["", "x:00", "1:2:3:4", "1-", "-1:00", "1:ab.0"])
def test_ps_time_garbage_is_none(text):  # (8)
    assert parse_ps_time(text) is None


PS = """\
    1     0  20:23.69
  100     1   0:10.00
  200   100   1:00.50
  300   200   0:00.25
  400     1  99:00.00
garbage line
  500
"""


def test_ps_tree_and_garbage_lines():  # (1, 4, 8)
    assert parse_ps(PS)[:2] == [(1, 0, pytest.approx(1223.69)), (100, 1, 10.0)]
    calls: list[tuple[str, ...]] = []

    def run(argv):
        calls.append(tuple(argv))
        return PS

    probe = MacPsProbe(run=run, kill=kills())
    assert probe.tree_cpu_seconds(100) == pytest.approx(10.0 + 60.5 + 0.25)
    assert probe.tree_cpu_seconds(999) is None
    # -S: the time of exited children counts for their parent (as cutime).
    assert calls[0] == ("/bin/ps", "-A", "-S", "-o", "pid=,ppid=,time=")


@pytest.mark.parametrize(
    "exc",
    [
        subprocess.TimeoutExpired("ps", 5),
        subprocess.CalledProcessError(1, "ps"),
        FileNotFoundError("ps"),
    ],
)
def test_ps_failing_is_not_measurable(exc):  # (8)
    def run(argv):
        raise exc

    probe = MacPsProbe(run=run, kill=kills())
    assert probe.tree_cpu_seconds(100) is None
    assert probe.alive(100) is True  # liveness does not need ps


def test_null_probe_alive_only():  # (9)
    probe = NullProbe(kill=kills(gone={5}, foreign={6}))
    assert (probe.alive(4), probe.alive(5), probe.alive(6)) == (True, False, True)
    assert probe.tree_cpu_seconds(4) is None


def test_probe_for_host():  # (9)
    assert isinstance(probe_for_host("linux"), LinuxProcProbe)
    assert isinstance(probe_for_host("darwin"), MacPsProbe)
    assert type(probe_for_host("win32")) is NullProbe
    assert type(probe_for_host("freebsd14")) is NullProbe


# --- doctor's self check (Task 14) ---------------------------------------------


class _Fixed:
    def __init__(self, cpu):
        self.cpu = cpu

    def alive(self, pid):
        return True

    def tree_cpu_seconds(self, pid):
        return self.cpu


def test_self_check():  # (11)
    assert self_check(_Fixed(1.5)) is None
    problem = self_check(_Fixed(None))
    assert problem is not None and "tool_overrun" in problem

    class Raising(_Fixed):
        def tree_cpu_seconds(self, pid):
            raise OSError("boom")

    assert "boom" in (self_check(Raising(0)) or "")


# --- the real readers on this host ---------------------------------------------

host = pytest.mark.skipif(
    not (sys.platform.startswith("linux") or sys.platform == "darwin"),
    reason="the process probe reads /proc (Linux) or ps (macOS)",
)


def _spawn(*argv: str) -> subprocess.Popen:
    # Its own process group, so the cleanup reaches the busy grandchild too.
    return subprocess.Popen(argv, stdin=subprocess.DEVNULL, start_new_session=True)


@host
def test_real_busy_tree_advances_and_sleep_is_flat():  # (10)
    probe = probe_for_host()
    busy_parent = _spawn(
        "/bin/sh", "-c", f"'{sys.executable}' -c 'while True: pass' & wait"
    )
    idle = _spawn("/bin/sleep", "30")
    try:
        time.sleep(0.5)  # the busy grandchild starts
        assert probe.alive(busy_parent.pid) and probe.alive(idle.pid)
        b0, s0 = (
            probe.tree_cpu_seconds(busy_parent.pid),
            probe.tree_cpu_seconds(idle.pid),
        )
        time.sleep(1.5)
        b1, s1 = (
            probe.tree_cpu_seconds(busy_parent.pid),
            probe.tree_cpu_seconds(idle.pid),
        )
        assert None not in (b0, b1, s0, s1)
        assert b1 - b0 > 0.3  # the busy loop is a grandchild of the pid
        assert s1 - s0 < 0.05
    finally:
        for proc in (busy_parent, idle):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
    gone = _spawn("/bin/sh", "-c", "exit 0")
    gone.wait()
    assert probe.alive(gone.pid) is False
    assert self_check(probe) is None
