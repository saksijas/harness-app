"""The platform repo's `scripts/crew/crew.py` as a subprocess (088 T5).
Switchboard never reimplements the protocol: it runs crew.py, and (088 R1)
the protocol bridge (crew_bridge/bridge.py), which imports crew in its own
process and prints JSON. The child env is exactly PATH, HOME, CREW_STATE_DIR
and the keys `crew_platform_keys.resolve` finds; nothing else is inherited."""

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from switchboard.core import crew_platform_keys

OUTPUT_MAX = 2 * 1024 * 1024
# 088 R1: the protocol bridge, run as its own process (never imported here)
BRIDGE = Path(__file__).resolve().parent.parent / "crew_bridge" / "bridge.py"
# end 088 R1
RESOLVED_KEYS = ("LINEAR_API_KEY", "SLACK_USER_TOKEN", "CIRCLE_TOKEN")


class CrewPlatformError(Exception):
    def __init__(self, reason: str, code: int = 2) -> None:
        super().__init__(reason)
        self.reason = reason
        self.code = code


class Rec(BaseModel):
    """A loop's recommendation on an ask: the `· rec <loop>: <answer>` tail."""

    loop: str
    answer: str


class NeedItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    person: str
    issue: str | None = None
    kind: str
    question: str
    default: str | None = None
    by_date: str | None = Field(None, alias="byDate")
    age_hours: float | None = Field(None, alias="ageHours")
    pr: Any = None
    subject: str | None = None
    ask_id: str | None = Field(None, alias="askId")
    title: str | None = None
    url: str | None = None
    rec: Rec | None = None


class NeedsDoc(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    as_of: str = Field(alias="asOf")
    since: str
    next_sitting: str = Field(alias="nextSitting")
    items: list[NeedItem] = Field(default_factory=list)
    unread: list[str] = Field(default_factory=list)


# 088 R1
class WhoAmI(BaseModel):
    """The Slack token's user and crew's name for them (HANDLES)."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    user_id: str | None = Field(None, alias="userId")
    person: str | None = None
    reason: str | None = None


def _obj(out: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(out)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


# end 088 R1


class RuleResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    linear: str | None = None
    slack: str | None = None
    ruling: str | None = None
    line: str | None = None
    reason: str | None = None


class CrewPlatform:
    def __init__(self, settings: Any, repo_path: Path, state_dir: Path) -> None:
        self.settings = settings
        self.repo_path = repo_path
        self.state_dir = state_dir
        self.timeout_s: float = settings.timeout_s

    def _env(self) -> dict[str, str]:
        env = {k: os.environ[k] for k in ("PATH", "HOME") if k in os.environ}
        env.setdefault("PATH", os.defpath)
        env["CREW_STATE_DIR"] = str(self.state_dir / "crew")
        keys = crew_platform_keys.resolve(self.settings)
        for name in RESOLVED_KEYS:
            if name in keys.values:
                env[name] = keys.values[name]
        return env

    async def run(self, *args: str) -> tuple[int, str]:
        """crew.py itself, for the commands it has (`post`, `lint`, ...)."""
        return await self._exec(
            ["scripts/crew/crew.py", *args], f"crew {' '.join(args[:1])}"
        )

    # 088 R1
    def _bridge_argv(self, *args: str) -> list[str]:
        return [str(BRIDGE), "--repo", str(self.repo_path), *args]

    async def bridge(self, *args: str) -> tuple[int, str]:
        """The protocol bridge: crew's functions, imported in its own process."""
        return await self._exec(
            self._bridge_argv(*args), f"bridge {' '.join(args[:1])}"
        )

    def check_sync(self) -> list[str]:
        """The crew names the bridge needs that are gone ([] when none), for
        doctor. Raises CrewPlatformError when the check itself cannot run."""
        py = str(self.settings.python)
        try:
            proc = subprocess.run(
                [py, "-I", *self._bridge_argv("check")],
                stdin=subprocess.DEVNULL, capture_output=True,
                cwd=self.repo_path, env=self._env(),
                timeout=self.timeout_s, check=False,
            )  # fmt: skip
        except OSError as exc:
            raise CrewPlatformError(
                f"cannot run {py}: {exc.strerror or exc}", 127
            ) from exc
        except subprocess.TimeoutExpired:
            raise CrewPlatformError(
                f"bridge check timed out after {self.timeout_s:g}s", 124
            ) from None
        out = proc.stdout[:OUTPUT_MAX].decode(errors="replace")
        if proc.returncode == 4:
            return [str(n) for n in (_obj(out) or {}).get("missing") or ["?"]]
        self._json(proc.returncode, out, "check")
        return []

    # end 088 R1

    async def _exec(self, argv: list[str], label: str) -> tuple[int, str]:
        py = str(self.settings.python)
        try:
            proc = await asyncio.create_subprocess_exec(
                py, "-I", *argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=self.repo_path, env=self._env(),
            )  # fmt: skip
        except OSError as exc:
            raise CrewPlatformError(
                f"cannot run {py}: {exc.strerror or exc}", 127
            ) from exc
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=self.timeout_s)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise CrewPlatformError(
                f"{label} timed out after {self.timeout_s:g}s",
                124,
            ) from None
        return proc.returncode or 0, out[:OUTPUT_MAX].decode(errors="replace")

    @staticmethod
    def _json(code: int, out: str, what: str) -> dict[str, Any]:
        if code not in (0, 1):
            reason = (out.strip().splitlines() or [f"crew {what} failed"])[0]
            try:
                obj = json.loads(out)
            except ValueError:
                obj = None
            if isinstance(obj, dict) and obj.get("reason"):
                reason = str(obj["reason"])
            raise CrewPlatformError(reason, code)
        try:
            obj = json.loads(out)
        except ValueError:
            obj = None
        if not isinstance(obj, dict):
            raise CrewPlatformError(f"crew {what}: output is not JSON", code)
        return obj

    async def needs(self, person: str | None) -> NeedsDoc:
        # 088 R1: crew's needs pipeline through the bridge (exit 4: protocol
        # changed, raised with its reason like any other failure)
        args = ["needs"] + (["--person", person] if person else [])
        code, out = await self.bridge(*args)
        return NeedsDoc.model_validate(self._json(code, out, "needs"))

    # 088 R1
    async def whoami(self) -> WhoAmI:
        code, out = await self.bridge("whoami")
        return WhoAmI.model_validate(self._json(code, out, "whoami"))

    async def lint(self, line: str) -> tuple[bool, str | None]:
        code, out = await self.bridge("lint", line)
        obj = self._json(code, out, "lint")
        return bool(obj.get("ok")), obj.get("reason")

    # end 088 R1

    async def rule(
        self,
        ask_id: str,
        answer: str,
        how: str,
        rec_loop: str | None = None,
        supersedes: str | None = None,
        forward: str | None = None,
    ) -> RuleResult:
        args = ["rule", ask_id, "--answer", answer, "--how", how]
        if rec_loop:
            args += ["--rec-loop", rec_loop]
        if supersedes:
            args += ["--supersedes", supersedes]
        if forward:
            args += ["--forward", forward]
        args.append("--json")
        code, out = await self.run(*args)
        return RuleResult.model_validate(self._json(code, out, "rule"))
