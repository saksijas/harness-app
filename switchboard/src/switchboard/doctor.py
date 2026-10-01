"""`switchboard doctor`: check on the host that workers cannot reach the daemon.

Run as root. Checks that need the worker's view run `sudo -n -u <user> -- ...`
through an injectable runner; only an explicit DENIED from a probe that ran
passes, and only after the same probe run as root (a control) reached the
target, so a stopped daemon or a missing database never reads as "isolated".
"""

import os
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from switchboard.config import TELEGRAM_TOKEN_ENV, Config
from switchboard.orchestrator import claude_brain
from switchboard.runtimes.sandbox import sandbox_settings

LOOPBACK = ("127.0.0.1", "::1", "localhost")
PROBE_RESULTS = ("DENIED", "OPEN", "MISSING", "UNREACHABLE")
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "fish", "ksh"})

# Runs as the worker user; prints exactly one word, or exits non-zero with a
# traceback for anything unexpected. A dropped TCP connection (the nftables
# fallback uses `drop`) times out, which counts as DENIED; a Unix socket that
# accepted the connect permission check but timed out is reachable (OPEN).
PROBE = """
import os, socket, sys
kind, target = sys.argv[1], sys.argv[2]
try:
    if kind == "read":
        open(target, "rb").close()
    elif kind == "list":
        os.listdir(target)
    elif kind == "unix":
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(3)
        try:
            s.connect(target)
        except TimeoutError:
            pass
        finally:
            s.close()
    elif kind == "tcp":
        host, port = target.rsplit(":", 1)
        socket.create_connection((host, int(port)), timeout=3).close()
    else:
        raise SystemExit("unknown probe kind: " + kind)
except (PermissionError, TimeoutError):
    print("DENIED")
except FileNotFoundError:
    print("MISSING")
except ConnectionRefusedError:
    print("UNREACHABLE")
else:
    print("OPEN")
"""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[list[str]], CommandResult]


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


def run_command(argv: list[str]) -> CommandResult:
    """Run argv with a 20 s timeout; never raises."""
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return CommandResult(127, "", str(exc))
    return CommandResult(proc.returncode, proc.stdout, proc.stderr)


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines of a systemd EnvironmentFile (comments and blanks skipped)."""
    env: dict[str, str] = {}
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")) or "=" not in line:
            continue
        key, _, value = line.partition("=")
        env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def _reason(result: CommandResult) -> str:
    reason = (result.stderr or result.stdout).strip()[:200]
    return reason or f"exit {result.returncode}"


def _outcome(result: CommandResult) -> str:
    """The probe's marker, or `ERROR <reason>` if the probe did not clearly run."""
    out = result.stdout.strip()
    if result.returncode == 0 and out in PROBE_RESULTS:
        return out
    return f"ERROR {_reason(result)}"


def _probe_argv(python: str, kind: str, target: str) -> list[str]:
    return [python, "-c", PROBE, kind, target]


def _isolation(name: str, control: str, outcome: str, what: str) -> Check:
    if control != "OPEN":
        if control in ("MISSING", "UNREACHABLE"):
            hint = "start the daemon, re-run"
        else:
            hint = "run doctor as root"
        return Check(
            name,
            False,
            f"cannot {what} even as root ({control.removeprefix('ERROR ')}); "
            f"nothing to test: {hint}",
        )
    if outcome == "DENIED":
        return Check(name, True, f"worker cannot {what}")
    if outcome == "OPEN":
        return Check(name, False, f"worker CAN {what}")
    if outcome == "MISSING":
        return Check(name, False, "target does not exist; start the daemon, re-run")
    if outcome == "UNREACHABLE":
        return Check(name, False, "nothing is listening; start the daemon, re-run")
    return Check(
        name,
        False,
        "could not run the probe as the worker user "
        f"({outcome.removeprefix('ERROR ')}); run doctor as root",
    )


def _telegram(config: Config, environ: Mapping[str, str]) -> Check:
    if config.settings.telegram_chat_id is None:
        return Check("telegram", True, "disabled (no telegram_chat_id)")
    if environ.get(TELEGRAM_TOKEN_ENV):
        return Check("telegram", True, f"{TELEGRAM_TOKEN_ENV} is set")
    missing = (
        f"telegram_chat_id is set but {TELEGRAM_TOKEN_ENV} is missing "
        "(pass the systemd EnvironmentFile with --env-file)"
    )
    return Check("telegram", False, missing)


def _sandbox(config: Config) -> Check:
    settings = sandbox_settings(config.settings.sandbox)
    if settings is None:
        return Check("sandbox", False, "sandbox.enabled is false")
    safe = (
        settings.get("autoAllowBashIfSandboxed") is False
        and settings.get("allowUnsandboxedCommands") is False
        and settings.get("failIfUnavailable") is True
    )
    if safe:
        return Check("sandbox", True, "enabled; Bash still goes through can_use_tool")
    return Check("sandbox", False, f"unsafe sandbox settings: {settings}")


def _program(command: str) -> str:
    """The program a command pattern starts with: `/bin/bash -c` -> `bash`."""
    words = command.split()
    if not words:
        return ""
    return Path(words[0].removesuffix(":*").rstrip("*")).name


def _exclusions(config: Config) -> Check:
    """Excluded commands run outside the sandbox: no shells, nothing auto-allowed."""
    problems = []
    excluded = config.settings.sandbox.excluded_commands
    for command in excluded:
        if _program(command) in SHELLS:
            problems.append(f"{command!r} is a shell")
    for repo in config.repos:
        for command in repo.auto_allow_commands:
            if _program(command) in {_program(e) for e in excluded} - {""}:
                problems.append(
                    f"{command!r} is auto-allowed in {repo.alias} and excluded "
                    "from the sandbox"
                )
    if problems:
        return Check("sandbox exclusions", False, "; ".join(problems))
    return Check("sandbox exclusions", True, f"{len(excluded)} excluded command(s)")


def _sdk_process() -> Check:
    problem = claude_brain.sdk_process_canary()
    if problem is None:
        path = ".".join(claude_brain.CLI_PROCESS_PATH)
        return Check("sdk process", True, f"client.{path} reachable")
    return Check(
        "sdk process",
        False,
        f"{problem}; the orchestrator can no longer kill a stuck CLI",
    )


def _worker_cli(cli: Path, runner: Runner, daemon_user: str) -> Check:
    if not cli.is_file() or not os.access(cli, os.X_OK):
        return Check("worker cli", False, f"{cli} is missing or not executable")
    result = runner(["sudo", "-n", "-u", daemon_user, "--", str(cli), "--version"])
    if result.returncode == 0 and re.search(r"\d+\.\d+\.\d+", result.stdout):
        return Check("worker cli", True, result.stdout.strip())
    return Check(
        "worker cli",
        False,
        f"{cli} --version as {daemon_user} failed: {_reason(result)}",
    )


def run_checks(
    config: Config,
    environ: Mapping[str, str],
    runner: Runner,
    *,
    daemon_user: str = "switchboard",
    python: str = "/usr/bin/python3",
) -> list[Check]:
    s = config.settings
    checks = [
        _telegram(config, environ),
        _sandbox(config),
        _exclusions(config),
        _sdk_process(),
    ]
    if not s.worker_user or s.worker_cli is None:
        reason = "worker_user is not set: agents run as the daemon user"
        return [*checks, Check("worker user", False, reason)]
    user = s.worker_user
    checks.append(Check("worker user", True, user))
    checks.append(_worker_cli(s.worker_cli, runner, daemon_user))

    def probe(name: str, kind: str, target: str, what: str) -> None:
        # Control first (as root, i.e. the doctor's own user), then the worker.
        control = _outcome(runner(_probe_argv(python, kind, target)))
        sudo = ["sudo", "-n", "-u", user, "--"]
        outcome = _outcome(runner([*sudo, *_probe_argv(python, kind, target)]))
        checks.append(_isolation(name, control, outcome, what))

    db, state = str(s.db_path), str(s.db_path.parent)
    probe("database", "read", db, f"read {db}")
    probe("state dir", "list", state, f"list {state}")
    if s.bind_socket is not None:
        sock = str(s.bind_socket)
        probe("api socket", "unix", sock, f"connect to {sock}")
    else:
        if s.bind_host not in LOOPBACK:
            detail = f"bind_host {s.bind_host} is not loopback"
            checks.append(Check("api bind", False, detail))
        target = f"{s.bind_host}:{s.bind_port}"
        probe("api port", "tcp", target, f"connect to {target}")
    return checks


def format_report(checks: list[Check]) -> str:
    return "\n".join(
        f"{'PASS' if c.ok else 'FAIL'} {c.name}: {c.detail}" for c in checks
    )
