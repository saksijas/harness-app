"""052 Task 1: the `crew` CLI, run as a subprocess (spec 2026-11-03-052).

No shell: `bin` (absolute) with argv, cwd `/`, stdin closed, killed after
`timeout_s`. crew sees only PATH, HOME, GH_CONFIG_DIR, CREW_HOME (from
`crew.home`) and CREW_SESSION (per call), never the daemon's other
variables. Exit 2 with `crew: <reason>` is a refusal (`CrewRefusal`); any
other failure, a timeout or output this module cannot read is
`CrewUnavailable`. What each caller does with them (gated actions fail
closed, reads fail open) is core/crew_link.py's.

crew v1 prints text only; the parsers below are the one place that knows
its format (crew `cli.py`, `cli_work.py`, tag `v1/s4-learn`).
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
from dataclasses import dataclass, field

from switchboard.config import CrewSettings

OUTPUT_MAX = 64_000  # bytes kept of crew's stdout or stderr


class CrewUnavailable(Exception):
    """crew could not be run, failed, timed out, or printed what we cannot read."""


class CrewRefusal(Exception):
    """crew refused (exit 2); str is crew's reason without the `crew: ` prefix."""


@dataclass(frozen=True)
class Flag:
    by: str
    at: str
    reason: str | None


@dataclass(frozen=True)
class Session:
    id: str
    role: str
    account: str
    repo: str
    wip: int
    cap: int


@dataclass(frozen=True)
class CaptainItem:
    position: int
    number: int
    repo: str
    reason: str


@dataclass(frozen=True)
class Status:
    drain: Flag | None
    stop_all: Flag | None
    sessions: list[Session] = field(default_factory=list)
    captain: list[CaptainItem] = field(default_factory=list)


_FLAG = re.compile(r"^(drain|stop-all): (?:off|ON \(by (.+?) at (\S+)\)(?:: (.*))?)$")
_SESSION = re.compile(
    r"^\s+(\S+)\s+(builder|reviewer|captain)\s+(\S+)\s+(\S+)\s+WIP (\d+)/(\d+)(?:\s|$)"
)
_CAPTAIN = re.compile(r"^\s*(\d+)\. #(\d+) (\S+)  (.*)$")
_JOINED = re.compile(r"^export CREW_SESSION=(\S+)$", re.MULTILINE)


def _unreadable(what: str, line: str) -> CrewUnavailable:
    return CrewUnavailable(f"could not read crew's {what}: {line[:120]!r}")


def parse_captain_lines(lines: list[str]) -> list[CaptainItem]:
    out = []
    for line in lines:
        m = _CAPTAIN.match(line)
        if m is None:
            raise _unreadable("captain queue", line)
        out.append(CaptainItem(int(m[1]), int(m[2]), m[3], m[4]))
    return out


def parse_captain(text: str) -> list[CaptainItem]:
    """`crew captain`: numbered rows, or `captain queue is empty`."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if lines == ["captain queue is empty"]:
        return []
    return parse_captain_lines(lines)


def parse_status(text: str) -> Status:
    """`crew status`. The flags, the sessions and the captain queue must all
    read; the later sections (sizing, knobs, metrics) are not ours."""
    flags: dict[str, Flag | None] = {}
    sessions: list[Session] = []
    captain_lines: list[str] = []
    section = None
    seen = set()
    for line in text.splitlines():
        if not line.strip():
            section = None
            continue
        if section is None:
            if m := _FLAG.match(line):
                flags[m[1]] = Flag(m[2], m[3], m[4] or None) if m[2] else None
                continue
            if line == "sessions:":
                section, _ = "sessions", seen.add("sessions")
                continue
            if line.startswith("captain queue ("):
                section, _ = "captain", seen.add("captain")
                continue
            section = "other"
            continue
        if section == "sessions":
            if line.strip() == "(none live)":
                continue
            m = _SESSION.match(line)
            if m is None:
                raise _unreadable("sessions", line)
            sessions.append(Session(m[1], m[2], m[3], m[4], int(m[5]), int(m[6])))
        elif section == "captain":
            captain_lines.append(line)
    if set(flags) != {"drain", "stop-all"} or seen != {"sessions", "captain"}:
        raise _unreadable(
            "status", text.strip().splitlines()[0] if text.strip() else ""
        )
    return Status(
        flags["drain"], flags["stop-all"], sessions, parse_captain_lines(captain_lines)
    )


class Crew:
    def __init__(self, settings: CrewSettings) -> None:
        if settings.bin is None:
            raise ValueError("crew.bin is not set")
        self.settings = settings
        self.bin = str(settings.bin)

    def _env(self, session: str | None) -> dict[str, str]:
        env = {
            k: os.environ[k]
            for k in ("PATH", "HOME", "GH_CONFIG_DIR")
            if k in os.environ
        }
        env.setdefault("PATH", os.defpath)
        if self.settings.home is not None:
            env["CREW_HOME"] = str(self.settings.home)
        if session is not None:
            env["CREW_SESSION"] = session
        return env

    async def run(self, *args: str, session: str | None = None) -> str:
        """crew's stdout. CrewRefusal on exit 2, CrewUnavailable otherwise."""
        what = " ".join(args[:1]) or "crew"
        try:
            proc = await asyncio.create_subprocess_exec(
                self.bin, *args,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, cwd="/", env=self._env(session),
            )  # fmt: skip
        except OSError as exc:
            raise CrewUnavailable(
                f"cannot run {self.bin}: {exc.strerror or exc}"
            ) from exc
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(), timeout=self.settings.timeout_s
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise CrewUnavailable(
                f"crew {what} timed out after {self.settings.timeout_s:g}s"
            ) from None
        stdout = out[:OUTPUT_MAX].decode(errors="replace")
        stderr = err[:OUTPUT_MAX].decode(errors="replace").strip()
        if proc.returncode == 0:
            return stdout
        last = stderr.splitlines()[-1] if stderr else ""
        if proc.returncode == 2 and last.startswith("crew: "):
            raise CrewRefusal(last[len("crew: ") :])
        raise CrewUnavailable(
            f"crew {what} failed (exit {proc.returncode}): {last[:200]}"
        )

    async def status(self) -> Status:
        return parse_status(await self.run("status"))

    async def join(self, role: str, account: str, repo: str | None) -> str:
        args = ["join", "--role", role, "--account", account, "--no-install"]
        if repo:
            args += ["--repo", repo]
        out = await self.run(*args)
        m = _JOINED.search(out)
        if m is None:
            raise _unreadable("join", out.strip())
        return m[1]

    async def claim(
        self, session: str, issue: int, repo: str, branch: str | None
    ) -> str:
        args = ["claim", str(issue), "--repo", repo]
        if branch:
            args += ["--branch", branch]
        return (await self.run(*args, session=session)).strip()

    async def stop(self, session: str, code: str, note: str | None = None) -> str:
        args = ["stop", "--reason", code]
        if note:
            args += ["--note", note[:500]]
        return (await self.run(*args, session=session)).strip()

    async def ready(self, session: str | None, pr: int, repo: str) -> str:
        return (
            await self.run("ready", str(pr), "--repo", repo, session=session)
        ).strip()

    async def captain(self) -> list[CaptainItem]:
        return parse_captain(await self.run("captain"))

    async def drain(self, reason: str | None = None) -> str:
        args = ["drain"] + (["--reason", reason] if reason else [])
        return (await self.run(*args)).strip()

    async def undrain(self) -> str:
        return (await self.run("undrain")).strip()

    async def stop_all(self, off: bool = False) -> str:
        return (await self.run("stop-all", *(["--off"] if off else []))).strip()

    def version_sync(self) -> str:
        """`crew --version` for doctor (synchronous). CrewUnavailable on failure."""
        try:
            proc = subprocess.run(
                [self.bin, "--version"], capture_output=True, text=True, cwd="/",
                stdin=subprocess.DEVNULL, env=self._env(None),
                timeout=self.settings.timeout_s,
            )  # fmt: skip
        except (OSError, subprocess.SubprocessError) as exc:
            raise CrewUnavailable(f"cannot run {self.bin}: {exc}") from exc
        if proc.returncode != 0 or not proc.stdout.startswith("crew "):
            raise CrewUnavailable(
                f"{self.bin} --version failed (exit {proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()[:200]}"
            )
        return proc.stdout.strip()
