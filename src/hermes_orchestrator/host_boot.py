"""The current host's boot time (INFRA-297).

Originally written for post-reboot channel re-association
(``ChannelReconnect``'s reboot/dead-seat ladder, retired by INFRA-504):
whether the HOST itself rebooted since a channel registration closed,
as opposed to merely the harness-control hub process restarting while
the seat and its sidecar stayed alive the whole time. A host boot time
strictly AFTER a closed registration's own ``connected_at`` is exactly
that boundary -- proof that whatever process the registration named is
gone for good, so any live process reusing its recorded pid is
necessarily a different process wearing the same pid number.

:func:`read_host_boot_time` is now injected by
:mod:`hermes_orchestrator.codex_queue` (always fully injectable for
tests). It never raises: any failure to read or parse the platform's
own boot-time source -- an unsupported platform, a subprocess/file
error, or unparsable output -- is reported as ``None``.
"""

from __future__ import annotations

import platform
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path

#: macOS ``sysctl -n kern.boottime`` prints a struct-literal-shaped
#: line, e.g. ``{ sec = 1690000000, usec = 123456 } Wed Jul 26
#: 12:26:40 2023`` -- only the ``sec`` field is evidence; everything
#: else (the human-readable trailer, ``usec``) is ignored.
_MACOS_BOOTTIME_RE = re.compile(r"sec\s*=\s*(-?\d+)")

#: Linux's ``/proc/stat`` carries one ``btime <seconds>`` line among
#: many unrelated counters.
_LINUX_BTIME_RE = re.compile(r"^btime\s+(\d+)\s*$", re.MULTILINE)

_PROC_STAT_PATH = Path("/proc/stat")

#: A short, fixed timeout on the ``sysctl`` subprocess call -- reading
#: the boot time must never itself hang a recovery attempt.
_SYSCTL_TIMEOUT_SECONDS = 2.0


def parse_macos_kern_boottime(output: str) -> datetime | None:
    """Parse macOS ``sysctl -n kern.boottime`` output into a
    timezone-aware UTC ``datetime`` -- ``None`` when no ``sec = <int>``
    token is present or it fails to parse as an integer."""

    match = _MACOS_BOOTTIME_RE.search(output)
    if match is None:
        return None
    try:
        seconds = int(match.group(1))
    except ValueError:
        return None
    if seconds < 0:
        return None
    return datetime.fromtimestamp(seconds, tz=UTC)


def parse_linux_proc_stat_btime(content: str) -> datetime | None:
    """Parse a Linux ``/proc/stat`` file's ``btime <seconds>`` line
    into a timezone-aware UTC ``datetime`` -- ``None`` when no such
    line is present."""

    match = _LINUX_BTIME_RE.search(content)
    if match is None:
        return None
    try:
        seconds = int(match.group(1))
    except ValueError:
        return None
    return datetime.fromtimestamp(seconds, tz=UTC)


def read_host_boot_time() -> datetime | None:
    """The current host's boot time, timezone-aware UTC, or ``None`` on
    any failure -- never raises.

    macOS reads ``sysctl -n kern.boottime`` (a short-timeout subprocess
    call); Linux reads ``/proc/stat``'s ``btime`` line. Any other
    platform, and any I/O or parse failure on the platform's own path,
    is ``None``.
    """

    system = platform.system()
    try:
        if system == "Darwin":
            completed = subprocess.run(
                ["sysctl", "-n", "kern.boottime"],
                capture_output=True,
                text=True,
                timeout=_SYSCTL_TIMEOUT_SECONDS,
                check=False,
            )
            if completed.returncode != 0:
                return None
            return parse_macos_kern_boottime(completed.stdout)
        if system == "Linux":
            return parse_linux_proc_stat_btime(_PROC_STAT_PATH.read_text())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return None
