"""Host memory pressure: new workers wait while memory is low (016 salvage,
from Harness 477 `resources` and `admission`).

The daemon tick samples available memory (`read_free_bytes`: MemAvailable
on Linux, free plus inactive pages from `vm_stat` on macOS, as psutil reads
it) and `observe` classifies it against `settings.host_pressure`:

- green: above the yellow floor (or no floor set: the gate is off);
- yellow: at or below `yellow_free_gib`: background work (the Research
  Scout, studies, the spare-quota backlog) does not start;
- red: at or below `red_free_gib`: no new run starts at all
  (`capacity.has_global_slot`, the one slot rule every starter shares).

A running worker is never stopped. The level worsens at once and relaxes
one step after `calm_samples` calmer samples in a row, so it never flaps;
an unreadable sample keeps the last level. Each change is one
`host.pressure` event. The level is in memory, per Core: a restarted
daemon starts green and turns at its first sample.
"""

import os
import re
import shutil
import subprocess
import sys
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from switchboard.config import HostPressureSettings
from switchboard.core.service import Core

GREEN, YELLOW, RED = "green", "yellow", "red"
LEVELS = (GREEN, YELLOW, RED)
GIB = 1024**3
EVENT = "host.pressure"


@dataclass
class _State:
    level: str = GREEN
    calm: int = 0
    free: int | None = None
    cause: str = ""
    disk: int | None = None
    load: float | None = None
    # 016s-a: set on the transition into red, taken by request_checkpoints
    checkpoint_due: bool = False


_STATES: "weakref.WeakKeyDictionary[Core, _State]" = weakref.WeakKeyDictionary()


def _state(core: Core) -> _State:
    return _STATES.setdefault(core, _State())


def read_free_bytes() -> int | None:
    """Available memory in bytes, or None when it cannot be read."""
    try:
        if sys.platform == "darwin":
            out = subprocess.run(
                ["vm_stat"], capture_output=True, text=True, timeout=5, check=True
            ).stdout
            page = re.search(r"page size of (\d+) bytes", out)
            pages = dict(re.findall(r"^Pages (free|inactive):\s+(\d+)\.", out, re.M))
            if page is None or len(pages) != 2:
                return None
            return int(page.group(1)) * (int(pages["free"]) + int(pages["inactive"]))
        text = Path("/proc/meminfo").read_text()
        found = re.search(r"^MemAvailable:\s+(\d+) kB", text, re.M)
        return int(found.group(1)) * 1024 if found else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def read_free_disk(*paths: Path) -> int | None:
    """Free bytes: the lowest across `paths` (the state dir and the worktrees
    root), or None when none can be read."""
    sizes = []
    for path in paths:
        try:
            sizes.append(shutil.disk_usage(path).free)
        except OSError:
            continue
    return min(sizes) if sizes else None


def read_load_ratio() -> float | None:
    """The one-minute load average per core, or None when unavailable."""
    try:
        return os.getloadavg()[0] / (os.cpu_count() or 1)
    except (OSError, AttributeError):
        return None


def _floor(value: float, yellow: float | None, red: float | None) -> str:
    if red is not None and value <= red:
        return RED
    if yellow is not None and value <= yellow:
        return YELLOW
    return GREEN


def _ceiling(value: float, yellow: float | None, red: float | None) -> str:
    if red is not None and value >= red:
        return RED
    if yellow is not None and value >= yellow:
        return YELLOW
    return GREEN


def assess(
    settings: HostPressureSettings,
    free: int | None,
    disk: int | None = None,
    load: float | None = None,
) -> tuple[str, str]:
    """One sample's worst level across memory, disk and load, with the cause
    (the first signal at that level), and no hysteresis."""
    found = []
    if free is not None:
        found.append(
            (
                _floor(free / GIB, settings.yellow_free_gib, settings.red_free_gib),
                f"memory: {free / GIB:.1f} GiB free",
            )
        )
    if disk is not None:
        found.append(
            (
                _floor(
                    disk / GIB,
                    settings.yellow_free_disk_gib,
                    settings.red_free_disk_gib,
                ),
                f"disk: {disk / GIB:.1f} GiB free",
            )
        )
    if load is not None:
        found.append(
            (
                _ceiling(load, settings.yellow_load_ratio, settings.red_load_ratio),
                f"load: {load:.2f} per core",
            )
        )
    worst, cause = GREEN, ""
    for lvl, text in found:
        if LEVELS.index(lvl) > LEVELS.index(worst):
            worst, cause = lvl, text
    return worst, cause


def classify(settings: HostPressureSettings, free: int) -> str:
    """One memory sample's level, with no hysteresis."""
    return assess(settings, free)[0]


def observe(
    core: Core,
    settings: HostPressureSettings,
    free: int | None,
    disk: int | None = None,
    load: float | None = None,
) -> str:
    """Take one sample; the held level after it."""
    st = _state(core)
    if free is None and disk is None and load is None:
        return st.level
    if free is not None:
        st.free = free
    if disk is not None:
        st.disk = disk
    if load is not None:
        st.load = load
    raw, cause = assess(settings, free, disk, load)
    held, now = LEVELS.index(st.level), LEVELS.index(raw)
    if cause:
        st.cause = cause
    if now > held:
        st.level, st.calm = raw, 0
        st.checkpoint_due = raw == RED
    elif now < held:
        st.calm += 1
        if st.calm < settings.calm_samples:
            return st.level
        st.level, st.calm = LEVELS[held - 1], 0
    else:
        st.calm = 0
        return st.level
    fields: dict[str, object] = {"level": st.level}
    if st.free is not None:
        fields["free_gib"] = round(st.free / GIB, 1)
    if st.cause:
        fields["cause"] = st.cause
    core.record_event("host", "host", EVENT, **fields)
    return st.level


CHECKPOINT_TEXT = (
    "The host is under pressure ({cause}). Commit your work now and stop at "
    "a clean point; you'll be resumed."
)


async def request_checkpoints(core: Core, manager: Any) -> list[str]:
    """After a transition into red: every running builder gets ONE message,
    through the manager's send path. Nothing is killed or interrupted. The
    request is taken once per red entry, so later samples send nothing."""
    st = _state(core)
    if not st.checkpoint_due:
        return []
    st.checkpoint_due = False
    text = CHECKPOINT_TEXT.format(cause=st.cause)
    sent = []
    for run in core.list_runs(statuses=("running",)):
        if run.role != "build":
            continue
        try:
            await manager.send(run.id, text, "queue", source="core")
        except Exception:  # a run that closed meanwhile; the rest still get it
            continue
        sent.append(run.id)
    return sent


def level(core: Core) -> str:
    return _state(core).level


def holds(core: Core, *, background: bool = False) -> str | None:
    """Why a new run may not start now, or None: red holds every start,
    yellow background work only."""
    st = _state(core)
    if st.level == RED or (st.level == YELLOW and background):
        cause = st.cause or "memory"
        return f"host is under pressure ({st.level}: {cause}, host_pressure)"
    return None
