"""DirectCheckRunner: the E2E stand-in for the validation sandbox (M4 Task 5).

It runs a command's argv directly in the check checkout with a fixed
environment and no sandbox. Tests only: the daemon never builds one
(`validation.runner_for` returns a sandbox or a refusing runner).
"""

import sys
from pathlib import Path

from switchboard.workflow.validation import CommandSpec, Launch

PATH = "/usr/local/bin:/usr/bin:/bin"


class DirectCheckRunner:
    def __init__(self, refuse_preflight: str | None = None) -> None:
        self.refuse_preflight = refuse_preflight

    def describe(self) -> dict:
        return {"sandbox": "none (test)", "wrapper_sha256": "0" * 64, "host": "test"}

    def _env(self, checkout: Path) -> dict[str, str]:
        scratch = checkout / ".switchboard"
        for sub in ("home", "tmp"):
            (scratch / sub).mkdir(parents=True, exist_ok=True)
        return {
            "PATH": PATH,
            "LANG": "C.UTF-8",
            "CI": "1",
            "HOME": str(scratch / "home"),
            "TMPDIR": str(scratch / "tmp"),
        }

    def preflight(self, checkout: Path, cmd: CommandSpec) -> Launch:
        if self.refuse_preflight is None:
            code = "raise SystemExit(0)"
        else:
            code = f"import sys; print({self.refuse_preflight!r}); sys.exit(1)"
        return Launch([sys.executable, "-c", code], self._env(checkout), checkout)

    def launch(self, checkout: Path, cmd: CommandSpec) -> Launch:
        # P1 Task 1: launch_argv carries the run identity prefix
        return Launch(
            list(cmd.launch_argv), self._env(checkout), checkout / cmd.cwd
        )
