"""The platform repo's `scripts/crew/crew.py` as a subprocess (088 T5).
Switchboard never reimplements the protocol: it runs crew.py and reads its
JSON. The child env is exactly PATH, HOME, CREW_STATE_DIR and the keys
`crew_platform_keys.resolve` finds; nothing else is inherited."""

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from switchboard.core import crew_platform_keys

OUTPUT_MAX = 2 * 1024 * 1024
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

    async def run(
        self,
        *args: str,
        env: dict[str, str] | None = None,  # 088 R3: the tick's PATH and view
        timeout: float | None = None,  # 088 R3: the tick's own
    ) -> tuple[int, str]:
        py = str(self.settings.python)
        timeout_s = timeout or self.timeout_s
        try:
            proc = await asyncio.create_subprocess_exec(
                py, "-I", "scripts/crew/crew.py", *args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=self.repo_path, env={**self._env(), **(env or {})},
            )  # fmt: skip
        except OSError as exc:
            raise CrewPlatformError(
                f"cannot run {py}: {exc.strerror or exc}", 127
            ) from exc
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise CrewPlatformError(
                f"crew {' '.join(args[:1])} timed out after {timeout_s:g}s",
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

    async def needs(self, person: str | None, open_: bool = True) -> NeedsDoc:
        args = ["needs"]
        if person:
            args += ["--person", person]
        args.append("--json")
        if open_:
            args.append("--open")
        code, out = await self.run(*args)
        return NeedsDoc.model_validate(self._json(code, out, "needs"))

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
