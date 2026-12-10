"""The platform repo's `scripts/crew/crew.py` as a subprocess (088 T5).
Switchboard never reimplements the protocol: it runs crew.py, and (088 R1)
the protocol bridge (crew_bridge/bridge.py), which imports crew in its own
process and prints JSON. The child env is exactly PATH, HOME, CREW_STATE_DIR
and the keys `crew_platform_keys.resolve` finds; nothing else is inherited.
(088 R2) A failure's reason ends with the child's last stderr lines, any key
value replaced by `[key]` (the keys are only ever in the env)."""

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
RESOLVED_KEYS = crew_platform_keys.KEYS  # crew door keys: all of them


def _secret_names(env: dict[str, str]) -> list[str]:
    """Every crew key name in `env`, loop bearers included (crew door keys)."""
    prefix = crew_platform_keys.LOOP_BEARER_PREFIX
    return [*RESOLVED_KEYS, *(n for n in env if n.startswith(prefix))]


STDERR_LINES = 20  # 088 R2: the stderr tail kept in a failure's reason


class CrewPlatformError(Exception):
    def __init__(self, reason: str, code: int = 2) -> None:
        super().__init__(reason)
        self.reason = reason
        self.code = code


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


# 088 R2
def _tail(err: bytes | None, env: dict[str, str]) -> str:
    """The child's last stderr lines, each key value it was given replaced."""
    text = (err or b"")[-64 * 1024 :].decode(errors="replace")
    for name in _secret_names(env):  # crew door keys
        value = env.get(name)
        if value and len(value) >= 4:
            text = text.replace(value, "[key]")
    lines = [ln.rstrip()[:300] for ln in text.splitlines() if ln.strip()]
    return "\n".join(lines[-STDERR_LINES:])


# end 088 R2
# end 088 R1


# 088 T17: the crew view's reads (bridge `status-fleet` and `loops`)
class FleetLoop(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    name: str
    role: str
    state: str
    since: str | None = None
    host: str | None = None
    work: str | None = None
    last: str | None = None
    last_at: str | None = Field(None, alias="lastAt")


class FleetPerson(BaseModel):
    person: str
    loops: list[FleetLoop] = Field(default_factory=list)


class FleetDoc(BaseModel):
    """crew's `status --fleet`, read through the bridge."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    as_of: str = Field(alias="asOf")
    people: list[FleetPerson] = Field(default_factory=list)
    lines: list[str] = Field(default_factory=list)


class LoopRecord(BaseModel):
    """crew's record of a loop on this host (`<person>@<HOST>-<loop>.json`)."""

    model_config = ConfigDict(extra="ignore")

    code: str | None = None
    started_at: str | None = None
    stopped_at: str | None = None
    reset_at: str | None = None
    by: str | None = None


class LoopInfo(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str
    role: str
    ceiling: int
    record: LoopRecord | None = None


class LoopsDoc(BaseModel):
    model_config = ConfigDict(extra="ignore")

    host: str
    loops: dict[str, LoopInfo] = Field(default_factory=dict)  # by policy key
    unread: list[str] = Field(default_factory=list)


# end 088 T17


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
        # crew door keys: every key resolve finds (the door bearers too)
        env.update(crew_platform_keys.resolve(self.settings).values)
        return env

    async def run(
        self,
        *args: str,
        env: dict[str, str] | None = None,  # 088 R3: the tick's PATH and view
        timeout: float | None = None,  # 088 R3: the tick's own
    ) -> tuple[int, str, str]:
        """crew.py itself, for the commands it has (`post`, `lint`, ...):
        (exit code, stdout, stderr tail)."""
        return await self._exec(
            ["scripts/crew/crew.py", *args], f"crew {' '.join(args[:1])}",
            env=env, timeout=timeout,
        )  # fmt: skip

    # 088 R1
    def _bridge_argv(self, *args: str) -> list[str]:
        return [str(BRIDGE), "--repo", str(self.repo_path), *args]

    async def bridge(self, *args: str) -> tuple[int, str, str]:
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
        self._json(proc.returncode, out, "check", _tail(proc.stderr, self._env()))
        return []

    # end 088 R1

    async def _exec(
        self,
        argv: list[str],
        label: str,
        env: dict[str, str] | None = None,  # 088 R3: added to the base env
        timeout: float | None = None,  # 088 R3
    ) -> tuple[int, str, str]:
        py = str(self.settings.python)
        env = {**self._env(), **(env or {})}
        timeout_s = timeout or self.timeout_s
        try:
            proc = await asyncio.create_subprocess_exec(
                py, "-I", *argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,  # 088 R2: its tail, for a failure
                cwd=self.repo_path, env=env,
            )  # fmt: skip
        except OSError as exc:
            raise CrewPlatformError(
                f"cannot run {py}: {exc.strerror or exc}", 127
            ) from exc
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise CrewPlatformError(
                f"{label} timed out after {timeout_s:g}s",
                124,
            ) from None
        code = proc.returncode or 0
        return code, out[:OUTPUT_MAX].decode(errors="replace"), _tail(err, env)

    @staticmethod
    def _json(code: int, out: str, what: str, tail: str = "") -> dict[str, Any]:
        # 088 R2: a failure's reason carries the stderr tail
        def failed(reason: str) -> CrewPlatformError:
            return CrewPlatformError(f"{reason}\n{tail}" if tail else reason, code)

        if code not in (0, 1):
            reason = (out.strip().splitlines() or [f"crew {what} failed"])[0]
            try:
                obj = json.loads(out)
            except ValueError:
                obj = None
            if isinstance(obj, dict) and obj.get("reason"):
                reason = str(obj["reason"])
            raise failed(reason)
        try:
            obj = json.loads(out)
        except ValueError:
            obj = None
        if not isinstance(obj, dict):
            raise failed(f"crew {what}: output is not JSON")
        return obj

    async def needs(self, person: str | None) -> NeedsDoc:
        # 088 R1: crew's needs pipeline through the bridge (exit 4: protocol
        # changed, raised with its reason like any other failure)
        args = ["needs"] + (["--person", person] if person else [])
        code, out, tail = await self.bridge(*args)
        return NeedsDoc.model_validate(self._json(code, out, "needs", tail))

    # 088 R1
    async def whoami(self) -> WhoAmI:
        code, out, tail = await self.bridge("whoami")
        return WhoAmI.model_validate(self._json(code, out, "whoami", tail))

    async def lint(self, line: str) -> tuple[bool, str | None]:
        code, out, tail = await self.bridge("lint", line)
        obj = self._json(code, out, "lint", tail)
        return bool(obj.get("ok")), obj.get("reason")

    # end 088 R1

    # 088 R2: a ruling written through crew (the bridge's `rule` verb)
    async def rule(
        self,
        ask_id: str,
        answer: str,
        default: bool = False,
        subject: str | None = None,
    ) -> RuleResult:
        """Exit 0 or 1 is a result (1: refused, or half done, with `reason`);
        2 and 4 raise CrewPlatformError."""
        # `--x=value`: an answer that starts with `-` stays a value
        args = ["rule", ask_id, f"--answer={answer}"]
        if default:
            args.append("--default")
        if subject:
            args.append(f"--subject={subject}")
        code, out, tail = await self.bridge(*args)
        return RuleResult.model_validate(self._json(code, out, "rule", tail))

    # end 088 R2

    # 088 T17: the crew view, through crew's own readers
    async def fleet(self) -> FleetDoc:
        code, out, tail = await self.bridge("status-fleet")
        return FleetDoc.model_validate(self._json(code, out, "status-fleet", tail))

    async def loops(self, person: str, loops: dict[str, str]) -> LoopsDoc:
        """`loops`: policy key -> skill path."""
        args = ["loops", f"--person={person}"]
        args += [f"--loop={k}={v}" for k, v in loops.items()]
        code, out, tail = await self.bridge(*args)
        return LoopsDoc.model_validate(self._json(code, out, "loops", tail))

    async def launch_prompt(self, key: str, person: str, skill: str) -> str:
        """crew's own `launch_prompt` for a policy loop on this host."""
        code, out, tail = await self.bridge(
            "launch-prompt", key, f"--person={person}", f"--skill={skill}"
        )
        obj = self._json(code, out, "launch-prompt", tail)
        if code != 0 or not isinstance(obj.get("prompt"), str):
            raise CrewPlatformError(str(obj.get("reason") or "no prompt"), code or 2)
        return obj["prompt"]

    # end 088 T17
