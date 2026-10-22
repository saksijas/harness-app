"""The orchestrator's `host_command` (full-access mode, t_89d034dd7471):
one shell command on the host, as the daemon user, on the operator's own
message only (orchestrator/tools.py checks the wake and writes the
`operator_ask.acted` audit row before anything runs).

- The command runs through `/bin/zsh -lc` (the operator's PATH tools
  resolve), in `cwd` (absolute, an existing directory; default $HOME), with
  the daemon's environment minus Core's own secrets (config.SECRET_ENVS),
  in its own process group: the whole group is killed when the command ends,
  on timeout (SIGTERM, then SIGKILL) and when the daemon stops.
- Publishing is Core's: `git push` and `gh pr create|ready|merge`
  (runtimes/policy.publishes) are refused; push_branch and open_pr exist.
- At most one at a time (`Busy`).
- The whole output goes to `<state dir>/host-commands/<id>.log` (0600, the
  first 5 MB, redacted: the operator's session reads that dir); the tool
  gets the last 16 KB, redacted and fenced as data.

Execution is workflow/validation.execute (the same process-group handling,
hashing and log as a validation command).
"""

import asyncio
import contextlib
import os
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from switchboard.config import SECRET_ENVS
from switchboard.core.store import new_id
from switchboard.runtimes.policy import publishes
from switchboard.workflow import validation
from switchboard.workflow.prompting import fence

MAX_COMMAND = 4000
DEFAULT_TIMEOUT = 300
# fullaccess fixes: the command runs inside the orchestrator's turn
# (agent.WAKE_TIMEOUT_SECONDS, 600): at most 540 s leaves the turn room to
# read the result and reply before it times out.
MAX_TIMEOUT = 540
# end fullaccess fixes
TAIL_BYTES = 16 * 1024
LABEL = "host_command_output"
SHELL = "/bin/zsh"
PUBLISH_REFUSED = (
    "host_command does not publish: pushes and PRs go through push_branch / "
    "open_pr (Core scans and pushes the committed work); nothing ran"
)


class Refused(ValueError):
    """The command is not run: the reason, as the orchestrator reads it."""


class Busy(Refused):
    pass


@dataclass(frozen=True)
class Result:
    id: str
    exit_code: int | None
    duration_s: float
    timed_out: bool
    output_tail: str  # fenced
    bytes: int
    sha256: str

    def reply(self) -> dict[str, object]:
        return {
            "id": self.id,
            "exit_code": self.exit_code,
            "duration_s": self.duration_s,
            "timed_out": self.timed_out,
            "output_tail": self.output_tail,
        }


def _shell() -> str:
    return SHELL if os.access(SHELL, os.X_OK) else (shutil.which("sh") or "/bin/sh")


def host_env() -> dict[str, str]:
    """The daemon's environment without Core's own secrets."""
    return {k: v for k, v in os.environ.items() if k not in SECRET_ENVS}


def _tail(text: str) -> str:
    data = text.encode()
    if len(data) > TAIL_BYTES:
        data = data[-TAIL_BYTES:]
        text = data.decode(errors="ignore")
        text = text.split("\n", 1)[1] if "\n" in text else text
    return text


class HostCommands:
    """The daemon's host commands: one at a time, logs under the state dir."""

    def __init__(self, state_dir: Path) -> None:
        self.log_dir = state_dir / "host-commands"
        self.running: str | None = None  # the running command's id
        self._task: asyncio.Task[object] | None = None

    def check(
        self, command: object, cwd: object, timeout: object
    ) -> tuple[str, Path, int]:
        """The command, its cwd and timeout, or Refused (nothing ran)."""
        if not isinstance(command, str) or not command.strip():
            raise Refused("command must be a non-empty string")
        if len(command) > MAX_COMMAND or "\0" in command:
            raise Refused(f"command must be at most {MAX_COMMAND} characters, no NUL")
        if cwd is None:
            cwd = str(Path.home())
        if not isinstance(cwd, str) or not cwd.startswith("/"):
            raise Refused("cwd must be an absolute path")
        where = Path(cwd)
        if not where.is_dir():
            raise Refused(f"cwd {cwd} is not an existing directory")
        if timeout is None:
            timeout = DEFAULT_TIMEOUT
        if (
            not isinstance(timeout, int)
            or isinstance(timeout, bool)
            or not 1 <= timeout <= MAX_TIMEOUT
        ):
            raise Refused(f"timeout_seconds must be 1 to {MAX_TIMEOUT}")
        if publishes(command, where):
            raise Refused(PUBLISH_REFUSED)
        if self.running is not None:
            raise Busy(f"one is running ({self.running}); wait for it to finish")
        return command, where, timeout

    def claim(self) -> str:
        """The id of the command about to run (checked: none running)."""
        if self.running is not None:
            raise Busy(f"one is running ({self.running}); wait for it to finish")
        self.running = new_id("hc")
        return self.running

    async def run(
        self,
        cmd_id: str,
        command: str,
        cwd: Path,
        timeout: int,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> Result:
        """Run the claimed command; the claim ends with it (even on error).
        A cancellation (the daemon stopping: `stop`) kills its group."""
        self._task = asyncio.current_task()
        try:
            launch = validation.Launch([_shell(), "-lc", command], host_env(), cwd)
            log_path = self.log_dir / f"{cmd_id}.log"
            ran = await validation.execute(
                launch, timeout, log_path, monotonic=monotonic
            )
            return Result(
                id=cmd_id,
                exit_code=ran.exit_code,
                duration_s=round(ran.duration_ms / 1000, 3),
                timed_out=ran.timed_out,
                output_tail=fence(LABEL, _tail(ran.tail)),
                bytes=ran.output_bytes,
                sha256=ran.output_sha256,
            )
        finally:
            self.running = None
            self._task = None

    async def stop(self) -> None:
        """The daemon stops: the running command's group is killed (its
        task is cancelled; validation.execute kills the group). Never raises."""
        task = self._task
        if task is None or task.done():
            return
        task.cancel()
        with contextlib.suppress(BaseException):
            await asyncio.wait({task}, timeout=15)
