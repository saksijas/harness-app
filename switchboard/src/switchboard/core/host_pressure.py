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

import re
import subprocess
import sys
import weakref
from dataclasses import dataclass
from pathlib import Path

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


def classify(settings: HostPressureSettings, free: int) -> str:
    """One sample's level, with no hysteresis."""
    gib = free / GIB
    if settings.red_free_gib is not None and gib <= settings.red_free_gib:
        return RED
    if settings.yellow_free_gib is not None and gib <= settings.yellow_free_gib:
        return YELLOW
    return GREEN


def observe(core: Core, settings: HostPressureSettings, free: int | None) -> str:
    """Take one sample; the held level after it."""
    st = _state(core)
    if free is None:
        return st.level
    st.free = free
    raw = classify(settings, free)
    held, now = LEVELS.index(st.level), LEVELS.index(raw)
    if now > held:
        st.level, st.calm = raw, 0
    elif now < held:
        st.calm += 1
        if st.calm < settings.calm_samples:
            return st.level
        st.level, st.calm = LEVELS[held - 1], 0
    else:
        st.calm = 0
        return st.level
    core.record_event(
        "host", "host", EVENT, level=st.level, free_gib=round(free / GIB, 1)
    )
    return st.level


def level(core: Core) -> str:
    return _state(core).level


def holds(core: Core, *, background: bool = False) -> str | None:
    """Why a new run may not start now, or None: red holds every start,
    yellow background work only."""
    st = _state(core)
    if st.level == RED or (st.level == YELLOW and background):
        gib = "?" if st.free is None else f"{st.free / GIB:.1f}"
        return f"host memory is low ({st.level}: {gib} GiB free, host_pressure)"
    return None
