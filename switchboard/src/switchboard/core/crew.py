"""052 Task 1: the `crew` CLI, run as a subprocess (spec 2026-11-03-052).

No shell: `bin` (absolute) with argv, cwd `/`, stdin closed, killed after
`timeout_s`. crew sees only PATH, HOME, GH_CONFIG_DIR, CREW_HOME (from
`crew.home`) and CREW_SESSION (per call), never the daemon's other
variables. What each caller does with the errors (gated actions fail
closed, reads fail open) is core/crew_link.py's.

052 v1.1: every call passes `--json` (crew v1.1, crew#6, README "Client
API v1.1"): exactly one JSON object on stdout with `ok`. Exit 2 with
`{ok: false, code, reason}` is a refusal (`CrewRefusal`, `.code` is crew's
stable refusal code); exit 3 (crew cannot decide), any other failure, a
timeout or stdout that is not crew's JSON is `CrewUnavailable`. The parsers
below are the one place that knows the shapes.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from switchboard.config import CrewSettings

OUTPUT_MAX = 64_000  # bytes kept of crew's stdout or stderr
MIN_VERSION = (0, 1, 2)  # crew v1.2 (crew#7): v1.1's --json API, plus 054's
# pins, trial state, `rules register`, the `crew:proposal` label, `--batch`


class CrewUnavailable(Exception):
    """crew could not be run, failed, timed out, or printed what we cannot read."""


class CrewRefusal(Exception):
    """crew refused (exit 2); str is crew's reason, `code` its refusal code
    (`stop_all`, `drain`, `wip_cap`, `not_joined`, `claimed`, ...)."""

    def __init__(self, reason: str, code: str = "refused") -> None:
        super().__init__(reason)
        self.code = code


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
    lane: str = ""


@dataclass(frozen=True)
class Lane:
    lane: str
    role: str
    account: str
    wip: int
    cap: int


@dataclass(frozen=True)
class CaptainItem:
    position: int
    number: int
    repo: str
    reason: str
    migration: bool = False


@dataclass(frozen=True)
class Status:
    drain: Flag | None
    stop_all: Flag | None
    sessions: list[Session] = field(default_factory=list)
    captain: list[CaptainItem] = field(default_factory=list)
    lanes: list[Lane] = field(default_factory=list)
    wip_scope: str = "session"
    stop_all_file: str | None = None


@dataclass(frozen=True)
class Check:
    """`crew check`: allowed (a refusal is CrewRefusal)."""

    scope: str
    lane: str | None
    wip: int | None
    cap: int


@dataclass(frozen=True)
class CaptainCheck:
    number: int
    repo: str
    captain: bool
    migration: bool
    reasons: list[str]
    queued: bool
    enqueued: bool


def _unreadable(what: str, got: Any) -> CrewUnavailable:
    return CrewUnavailable(f"could not read crew's {what}: {str(got)[:120]!r}")


def _flag(d: Any, what: str) -> Flag | None:
    if d is None:
        return None
    try:
        return Flag(str(d["by"]), str(d["at"]), d.get("reason") or None)
    except (KeyError, TypeError) as exc:
        raise _unreadable(what, d) from exc


def parse_captain(items: Any) -> list[CaptainItem]:
    """`captain`'s `queue` (and `status`'s `captain`)."""
    try:
        return [
            CaptainItem(int(q["position"]), int(q["number"]), str(q["repo"]),
                        str(q["reason"]), bool(q.get("migration")))
            for q in items
        ]  # fmt: skip
    except (KeyError, TypeError, ValueError) as exc:
        raise _unreadable("captain queue", items) from exc


def parse_status(d: dict[str, Any]) -> Status:
    """`crew status --json`. The flags, the sessions, the lanes and the
    captain queue must all read; anything else is not ours."""
    try:
        if d.get("version") != 1:
            raise _unreadable("status version", d.get("version"))
        sessions = [
            Session(str(x["id"]), str(x["role"]), str(x.get("account") or "-"),
                    str(x.get("repo") or "-"), int(x["wip"]), int(x["cap"]),
                    str(x.get("lane") or ""))
            for x in d["sessions"]
        ]  # fmt: skip
        lanes = [
            Lane(str(x["lane"]), str(x["role"]), str(x.get("account") or "-"),
                 int(x["wip"]), int(x["cap"]))
            for x in d.get("lanes", [])
        ]  # fmt: skip
        return Status(
            _flag(d["drain"], "drain"), _flag(d["stop_all"], "stop-all"),
            sessions, parse_captain(d["captain"]), lanes,
            str(d.get("wip_scope") or "session"), d.get("stop_all_file") or None,
        )  # fmt: skip
    except (KeyError, TypeError, ValueError) as exc:
        raise _unreadable("status", d) from exc


def _metric_number(value: float) -> int | float:
    v = float(value)
    return int(v) if v.is_integer() else v


def _metric_text(value: float) -> str:
    v = _metric_number(value)
    return str(v) if isinstance(v, int) else repr(v)


TRIAL_KEYS = ("outcome", "old_value", "new_value", "signal", "started_at",
              "trial_until", "ended_at", "numbers", "reason")  # fmt: skip


def parse_knob(d: dict[str, Any]) -> dict[str, Any]:
    """One knob of `knob get`/`knob list` (crew v1.2): the v1.1 keys, the pin
    and the latest trial (None, or the TRIAL_KEYS crew sent)."""
    trial = d.get("trial")
    if trial is not None and not (isinstance(trial, dict) and "outcome" in trial):
        raise _unreadable("knob trial", trial)
    return {
        **{k: d.get(k) for k in ("name", "value", "min", "max", "choices")},
        "pinned": bool(d.get("pinned")),
        "trial": {k: trial.get(k) for k in TRIAL_KEYS} if trial else None,
    }


def parse_version(text: str) -> tuple[int, ...] | None:
    m = re.match(r"^crew (\d+)\.(\d+)\.(\d+)", text.strip())
    return tuple(int(x) for x in m.groups()) if m else None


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

    async def run(
        self, *args: str, session: str | None = None, stdin: bytes | None = None
    ) -> dict[str, Any]:
        """crew's JSON object (`--json` is added). CrewRefusal on exit 2,
        CrewUnavailable otherwise. `stdin` (054 v1.2, `metric put --batch`)
        is written to crew's stdin; without it stdin is closed."""
        what = " ".join(args[:1]) or "crew"
        try:
            proc = await asyncio.create_subprocess_exec(
                self.bin, *args, "--json",
                stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, cwd="/", env=self._env(session),
            )  # fmt: skip
        except OSError as exc:
            raise CrewUnavailable(
                f"cannot run {self.bin}: {exc.strerror or exc}"
            ) from exc
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(stdin), timeout=self.settings.timeout_s
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise CrewUnavailable(
                f"crew {what} timed out after {self.settings.timeout_s:g}s"
            ) from None
        stdout = out[:OUTPUT_MAX].decode(errors="replace")
        stderr = err[:OUTPUT_MAX].decode(errors="replace").strip()
        last = stderr.splitlines()[-1] if stderr else ""
        try:
            obj = json.loads(stdout)
        except ValueError:
            obj = None
        if not isinstance(obj, dict) or not isinstance(obj.get("ok"), bool):
            obj = None
        if proc.returncode == 0 and obj is not None and obj["ok"]:
            return obj
        if proc.returncode == 2 and obj is not None and not obj["ok"]:
            raise CrewRefusal(
                str(obj.get("reason", "")), str(obj.get("code") or "refused")
            )
        if proc.returncode == 0:
            raise _unreadable(what, stdout.strip())
        why = (obj or {}).get("reason") or last
        raise CrewUnavailable(
            f"crew {what} failed (exit {proc.returncode}): {str(why)[:200]}"
        )

    async def status(self) -> Status:
        return parse_status(await self.run("status"))

    async def check(
        self,
        role: str | None = None,
        account: str | None = None,
        session: str | None = None,
    ) -> Check:
        """`crew check`: stop-all, drain and the lane's WIP, claiming nothing.
        CrewRefusal (code `stop_all`, `drain`, `wip_cap`, ...) when not allowed."""
        args = ["check"]
        if role and account:
            args += ["--role", role, "--account", account]
        d = await self.run(*args, session=session)
        try:
            return Check(str(d["scope"]), d.get("lane"), d.get("wip"), int(d["cap"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise _unreadable("check", d) from exc

    async def join(self, role: str, account: str, repo: str | None) -> str:
        args = ["join", "--role", role, "--account", account, "--no-install"]
        if repo:
            args += ["--repo", repo]
        d = await self.run(*args)
        sid = d.get("session")
        if not isinstance(sid, str) or not sid:
            raise _unreadable("join", d)
        return sid

    async def claim(
        self, session: str, issue: int, repo: str, branch: str | None
    ) -> dict[str, Any]:
        args = ["claim", str(issue), "--repo", repo]
        if branch:
            args += ["--branch", branch]
        return await self.run(*args, session=session)

    async def stop(
        self, session: str, code: str, note: str | None = None
    ) -> dict[str, Any]:
        args = ["stop", "--reason", code]
        if note:
            args += ["--note", note[:500]]
        return await self.run(*args, session=session)

    async def ready(self, session: str | None, pr: int, repo: str) -> dict[str, Any]:
        return await self.run("ready", str(pr), "--repo", repo, session=session)

    async def captain(self) -> list[CaptainItem]:
        return parse_captain((await self.run("captain")).get("queue"))

    async def captain_check(
        self, pr: int, repo: str, *, enqueue: bool = False
    ) -> CaptainCheck:
        """`crew captain check`: would the PR go to the captain, and why;
        `enqueue` puts it on crew's captain queue (crew never merges it)."""
        args = ["captain", "check", str(pr), "--repo", repo]
        if enqueue:
            args.append("--enqueue")
        d = await self.run(*args)
        try:
            return CaptainCheck(
                int(d["number"]), str(d["repo"]), bool(d["captain"]),
                bool(d["migration"]), [str(r) for r in d["reasons"]],
                bool(d["queued"]), bool(d["enqueued"]),
            )  # fmt: skip
        except (KeyError, TypeError, ValueError) as exc:
            raise _unreadable("captain check", d) from exc

    @staticmethod
    def _line(d: dict[str, Any]) -> str:
        lines = d.get("lines") or []
        return str(lines[-1]) if lines else ""

    async def drain(self, reason: str | None = None) -> str:
        args = ["drain"] + (["--reason", reason] if reason else [])
        return self._line(await self.run(*args))

    async def undrain(self) -> str:
        return self._line(await self.run("undrain"))

    async def stop_all(self, off: bool = False) -> str:
        return self._line(await self.run("stop-all", *(["--off"] if off else [])))

    # 054 Task 2: client knobs and metrics (crew README "Client API")
    async def knob_register(
        self,
        name: str,
        value: Any,
        *,
        min: float | None = None,
        max: float | None = None,
        choices: list[str] | None = None,
        signal: str | None = None,
        threshold: float | None = None,
        direction: str | None = None,
    ) -> None:
        """`crew knob register`: replaces the knob's row (crew's lock still
        overlays its value). CrewRefusal `bad_knob` for bounds crew refuses."""
        args = ["knob", "register", name, "--value", str(value)]
        if choices:
            args += ["--choices", ",".join(choices)]
        else:
            args += ["--min", f"{min:g}", "--max", f"{max:g}"]
        if signal:
            args += ["--signal", signal, "--threshold", f"{threshold:g}",
                     "--direction", str(direction)]  # fmt: skip
        await self.run(*args)

    async def knob_get(self, name: str) -> dict[str, Any]:
        """`crew knob get`: `{name, value, min, max, choices, pinned, trial}`,
        the lock applied (crew v1.2: `pinned` and `trial`, the knob's latest
        trial or None). CrewRefusal `unknown_knob`."""
        d = await self.run("knob", "get", name)
        if d.get("name") != name or "value" not in d:
            raise _unreadable("knob get", d)
        return parse_knob(d)

    async def knob_list(self) -> dict[str, dict[str, Any]]:
        """054 v1.2: `crew knob list --json`, every knob (crew's and every
        client's) by name, each as `knob_get`."""
        d = await self.run("knob", "list")
        rows = d.get("knobs")
        if not isinstance(rows, list):
            raise _unreadable("knob list", d)
        out = {}
        for r in rows:
            if (
                not isinstance(r, dict)
                or not isinstance(r.get("name"), str)
                or "value" not in r
            ):
                raise _unreadable("knob list", r)
            out[r["name"]] = parse_knob(r)
        return out

    async def knob_pin(self, name: str, reason: str | None = None) -> None:
        """054 v1.2: crew's learner never tries a pinned knob (a trial running
        on it ends and reverts). CrewRefusal `unknown_knob`."""
        await self.run("knob", "pin", name, *(["--reason", reason] if reason else []))

    async def knob_unpin(self, name: str) -> None:
        await self.run("knob", "unpin", name)

    async def metric_put(self, name: str, value: float, day: str | None = None) -> None:
        args = ["metric", "put", name, _metric_text(value)]
        if day:
            args += ["--day", day]
        await self.run(*args)

    async def metric_put_batch(
        self, values: dict[str, float], day: str | None = None
    ) -> int:
        """054 v1.2: every metric in one `crew metric put --batch` (JSON lines
        on stdin). crew checks every line first: one bad line refuses the
        whole batch (CrewRefusal `bad_metric`) and nothing is stored."""
        lines = []
        for name, value in values.items():
            row: dict[str, Any] = {"name": name, "value": _metric_number(value)}
            if day:
                row["day"] = day
            lines.append(json.dumps(row))
        d = await self.run(
            "metric", "put", "--batch", stdin=("\n".join(lines) + "\n").encode()
        )
        try:
            return int(d["put"])
        except (KeyError, TypeError, ValueError) as exc:
            raise _unreadable("metric put --batch", d) from exc

    async def rules_register(self, client: str, repo: str, manifest: str) -> bool:
        """054 v1.2: `crew rules register`, so crew's learner may propose
        edits to the rule files the manifest lists, as PRs in `repo` (labelled
        `crew:proposal`; it never merges). False when nothing changed."""
        d = await self.run(
            "rules", "register", client, "--repo", repo, "--manifest", manifest
        )
        return bool(d.get("changed"))

    # end 054 Task 2

    def stop_all_file(self) -> Path:
        """crew v1.1's stop-all signal: `$CREW_HOME/stop-all` exists while
        stop-all is on (crew.home, else crew's default `~/.crew`)."""
        home = self.settings.home
        if home is None:
            home = Path(os.environ.get("HOME") or os.path.expanduser("~")) / ".crew"
        return Path(home) / "stop-all"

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
        got = parse_version(proc.stdout)
        if got is None or got < MIN_VERSION:
            raise CrewUnavailable(
                f"{proc.stdout.strip()} at {self.bin} is too old: Switchboard needs "
                "crew v1.2 (0.1.2 or later) for --json, knob pins and rule proposals"
            )
        return proc.stdout.strip()

    def wip_scope_sync(self) -> str:
        """The pack's `wip_scope` from `crew status --json` (for doctor).
        CrewUnavailable on failure."""
        try:
            proc = subprocess.run(
                [self.bin, "status", "--json"], capture_output=True, text=True,
                cwd="/", stdin=subprocess.DEVNULL, env=self._env(None),
                timeout=self.settings.timeout_s,
            )  # fmt: skip
        except (OSError, subprocess.SubprocessError) as exc:
            raise CrewUnavailable(f"cannot run {self.bin}: {exc}") from exc
        try:
            d = json.loads(proc.stdout)
        except ValueError:
            d = None
        if proc.returncode != 0 or not isinstance(d, dict) or not d.get("ok"):
            raise CrewUnavailable(f"crew status failed (exit {proc.returncode})")
        return parse_status(d).wip_scope
