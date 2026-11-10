"""Core validation (M4 Task 5): run a candidate's validation commands in a
sandbox and record receipts Core measured itself.

Two phases per command: `preflight` proves the sandbox works (its failure,
or a launch that cannot start, or a refusal before anything runs, is the only
`infra_error`, which stops at once and never consumes a correction cycle);
`run` runs the command, whose exit code (64 included) is the candidate's.
Every command runs even after a required failure, so one correction set
lists every failure.

Sandboxes (there is no unsandboxed mode):
- server (`delivery.check_worker_cli`): the sudo hop deploy/check-worker-cli
  runs deploy/check-worker as the worker user inside bubblewrap;
- Linux laptop: bubblewrap started by the daemon with the wrapper's
  arguments, plus masks over the operator's credential locations;
- macOS laptop: `sandbox-exec` with the profile deploy/check-worker.sb
  (MACOS_PROFILE below; a test keeps the two equal). Best effort, see
  deploy/README.md: `(allow default)` with denials for the network, writes
  outside the checkout and per-user temp, reads of the account dirs, the gh
  dir, the state dir and every M3c credential location, every mach service
  but an allowlist (LaunchServices, AppleEvents and the security daemon
  explicitly), AppleEvents, the launcher binaries and other processes' info
  (M4 final security review, C1).
M4S Task 9: every mode is offline. A `network: true` command is refused at
admission (`workflow/intake.py`) and, for a delivery admitted before the
upgrade, recorded `refused` here and never launched; `macos_network` and
`linux_network` are read but UNUSED.
A server (worker_user) without the hop never falls back to a laptop sandbox
started as the daemon user: `sandbox_problem` names the fix and the
validation ends as `infra_error`.

Receipts are built only from facts Core measured (exit status, timing,
output hash and size, the runner's own description); nothing a command
prints is ever parsed into one. Database work stays on the event loop; the
sandboxed processes are asyncio subprocesses.
"""

import asyncio
import contextlib
import hashlib
import json
import os
import platform as platform_mod

# Pair Task 18
import re

# end Pair Task 18
import secrets
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from switchboard.activity import REDACT_CAP, redact
from switchboard.config import (  # fullaccess: repo_full_access, SECRET_ENVS
    SECRET_ENVS,
    Config,
    ValidationCommand,
    ValidationConfig,
    repo_full_access,
)
from switchboard.core.service import Core
from switchboard.core.store import new_id
from switchboard.core.workspace_env import (  # P1 Task 1
    WorkspaceIdentity,
    identity_argv_prefix,
    identity_env,
)

OUTPUT_LOG_CAP = 5 * 1024 * 1024
TAIL_LINES = 200
TAIL_BUFFER = 64 * 1024
KILL_GRACE = 10.0
PREFLIGHT_TIMEOUT = 60
REASON_MAX = 2000

CHECK_WORKER = "/usr/local/libexec/switchboard/check-worker"
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
DELIVERY_DOC = "deploy/README.md"
SERVER_PATH = "/usr/bin:/bin"  # the sudo hop; sudo's env_reset drops the rest
LINUX_PATH = "/usr/local/bin:/usr/bin:/bin"
MACOS_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
# Creates HOME and TMPDIR from inside the sandbox, so a committed
# `.switchboard` symlink is followed with the sandbox's rights, never the
# daemon's.
SCRATCH_SH = 'mkdir -p -- "$HOME" "$TMPDIR" && exec "$@"'

# deploy/check-worker.sb, packaged (test_deploy keeps the two equal).
# M4 final security review (C1): `(allow default)` let a command ask
# LaunchServices (`open X.app`, LSOpenCFURLRef, AppleEvents) to start a
# bundle from the checkout; launchd starts it OUTSIDE the sandbox. Every
# mach service is now denied except an allowlist (user/group lookups,
# notifications, logging; DNS and certificates only with the network
# opt-in, @NETWORK@): launchd offers hundreds of services and any of them
# may act outside the sandbox, so a denylist cannot be complete, while
# python, git, make, cc, swift, node and npm were measured to need none of
# the others (macOS 27). The explicit denies after the allows (SBPL: last
# match wins) keep LaunchServices, AppleEvents, the pasteboard and the
# security daemons out even if an allow is widened later. Launchers are
# refused by path, AppleEvents are refused, and other processes' info too.
# Still best effort (`(allow default)`): see deploy/README.md.
MACOS_PROFILE = """\
(version 1)
(allow default)
(deny network*)
(deny mach-lookup)
(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo")
       (global-name "com.apple.system.notification_center")
       (global-name "com.apple.system.logger")
       (global-name "com.apple.logd")
       (global-name "com.apple.diagnosticd"))
@NETWORK@
(deny mach-lookup (global-name "com.apple.SecurityServer")
       (global-name "com.apple.securityd")
       (global-name "com.apple.coreservices.launchservicesd")
       (global-name-prefix "com.apple.lsd.")
       (global-name "com.apple.coreservices.quarantine-resolver")
       (global-name "com.apple.coreservices.appleevents")
       (global-name "com.apple.CoreServices.coreservicesd")
       (global-name "com.apple.pasteboard.1"))
(deny appleevent-send)
(deny process-exec (literal "/usr/bin/open") (literal "/bin/launchctl")
       (literal "/usr/bin/osascript") (literal "/usr/bin/automator")
       (literal "/usr/bin/shortcuts"))
(deny process-info* (target others))
(deny file-write*)
(allow file-write* (subpath "@CHECKOUT@") (literal "/dev/null") (literal "/dev/tty")
       (regex #"^/private/var/folders/"))
@DENY_READ_RULE@
(allow file-read* (subpath "@CHECKOUT@"))
"""
# What `@NETWORK@` becomes with the repo's opt-in: the network, DNS and
# certificate checks (TLS), nothing else. M4S Task 9: UNUSED by the runner
# (it always renders with network=False); kept, never deleted.
MACOS_NETWORK_RULE = """\
(allow network*)
(allow mach-lookup (global-name "com.apple.mDNSResponder")
       (global-name "com.apple.dnssd.service")
       (global-name "com.apple.trustd")
       (global-name "com.apple.trustd.agent")
       (global-name "com.apple.SystemConfiguration.configd")
       (global-name "com.apple.SystemConfiguration.DNSConfiguration"))"""
# M4 final security review (M10): set in every macOS launch; the executor
# kills whatever still carries it after the command (a `setsid` child left
# the killed process group). See _kill_marked.
CHECK_ID_ENV = "SB_CHECK_ID"

# M4S Task 9: UNUSED (no opt-in opens the network any more); kept.
LINUX_NETWORK_REFUSAL = (
    "network: true needs `validation.linux_network: true` on a Linux laptop "
    "(the command runs as you; with the network open it can reach anything "
    "you can) (M4 final security review)"
)
# M4 final security review (I3): what a Linux laptop's bubblewrap masks
# besides credentials: the operator's session runtime dir (user D-Bus,
# ssh/gpg agents, podman, systemd --user, which can start a unit outside the
# sandbox) and container daemon sockets (root-equivalent). Constants so the
# argv-level tests can point them at temp paths.
RUN_USER_DIR = "/run/user/{uid}"
CONTAINER_SOCKETS = (
    "/run/docker.sock",
    "/var/run/docker.sock",
    "/run/containerd/containerd.sock",
    "/run/podman/podman.sock",
)
# M4S final fix B (C2): `--unshare-net` does not isolate Unix sockets that
# have a filesystem path. The system D-Bus (/run/dbus) and systemd-resolved
# (/run/systemd/resolve) resolve any name through the host, so a validation
# command could leak data as `<data>.attacker.tld`. Every real directory
# here (a symlink is skipped: /var/run usually links to /run) gets an empty
# tmpfs; /tmp (X11, ICE) is already private. deploy/check-worker's
# SOCKET_DIRS is the same list (tests/test_deploy.py pins the two).
SOCKET_DIRS = (
    "/run",
    "/var/run",
    "/var/lib/lxd",
    "/var/snap/lxd/common/lxd",
    "/var/lib/incus",
)
# Docker sockets a VM manager keeps under the operator's home on Linux
# (Colima, Lima, Rancher Desktop); ~/.docker is in CREDENTIAL_PATHS.
HOME_SOCKET_DIRS = (".colima", ".lima", ".rd")
# end M4S final fix B

# M4S Task 9: UNUSED (no opt-in opens the network any more); kept.
MACOS_NETWORK_REFUSAL = (
    "network: true needs `validation.macos_network: true` on a macOS laptop "
    "(sandbox-exec cannot confine an open network the way bubblewrap's "
    "namespace does)"
)

# M4S Task 9: validation is always offline (spec §5.7, E4/S6). The fix
# line for every refusal of a `network: true` command: admission, the
# validation step and the runners.
NETWORK_REFUSED = (
    "validation commands run offline (M4S); remove `network: true` and make "
    "the check work without the network: commit a lockfile and a vendored or "
    "cached dependency set"
)


def network_commands(validation: ValidationConfig) -> list[str]:
    """The names of `validation`'s `network: true` commands, in order."""
    return [c.name for c in validation.commands if c.network]


# end M4S Task 9


# --- digests -----------------------------------------------------------------


def canonical(obj: Any) -> bytes:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def config_digest(validation: ValidationConfig) -> str:
    return "sha256:" + sha256_hex(canonical(validation.model_dump(mode="json")))


def receipt_sha256(receipt: dict) -> str:
    return sha256_hex(canonical(receipt))


def evidence_digest(receipt_shas: list[str]) -> str:
    return "sha256:" + sha256_hex(canonical(list(receipt_shas)))


# --- commands and runners ----------------------------------------------------


@dataclass(frozen=True)
class CommandSpec:
    name: str
    argv: tuple[str, ...]
    cwd: str
    timeout: int
    required: bool
    network: bool  # M4S Task 9: read, never honoured (a True one is refused)
    macos_network: bool = False  # UNUSED since M4S Task 9 (was: plan review I3)
    linux_network: bool = False  # UNUSED since M4S Task 9 (was: final review I3)
    # M4R Task 7: "hook" is an operator workspace hook in the task's BUILD
    # worktree (server: `check-worker hook`, its preflight that mode running
    # /bin/true); "check" is a validation command, or a `before_publish`
    # hook, in a check checkout (`check-worker preflight` / `run`). The
    # laptop runners treat both alike: the given directory is the writable
    # root, offline, with the same profile and masks.
    mode: Literal["check", "hook"] = "check"
    # end M4R Task 7
    # P1 Task 1: the run identity prefix (core/workspace_env). Kept apart
    # from `argv` so receipts and the PR table record the configured command,
    # not a per-attempt checkout path; runners launch `launch_argv`.
    env_prefix: tuple[str, ...] = ()

    @property
    def launch_argv(self) -> tuple[str, ...]:
        return (*self.env_prefix, *self.argv)

    # end P1 Task 1

    @classmethod
    def from_config(
        cls,
        cmd: ValidationCommand,
        validation: ValidationConfig,
        identity: "WorkspaceIdentity | None" = None,  # P1 Task 1
    ) -> "CommandSpec":
        """P1 Task 1: with an `identity`, the command gets the run identity
        variables; its SB_WORKTREE is the CHECK CHECKOUT the command runs in
        (not the task's build worktree)."""
        # P1 Task 1
        prefix = (
            tuple(identity_argv_prefix(identity_env(identity)))
            if identity is not None
            else ()
        )
        # end P1 Task 1
        return cls(
            cmd.name,
            tuple(cmd.run),
            cmd.cwd,
            cmd.timeout_seconds,
            cmd.required,
            cmd.network,
            validation.macos_network,
            validation.linux_network,
            env_prefix=prefix,  # P1 Task 1
        )


@dataclass(frozen=True)
class Launch:
    argv: list[str]
    env: dict[str, str]
    cwd: Path


class SandboxRefusal(Exception):
    """The runner refuses this command before anything runs (infra_error)."""


class CheckRunner(Protocol):
    def describe(self) -> dict: ...

    def preflight(self, checkout: Path, cmd: CommandSpec) -> Launch: ...

    def launch(self, checkout: Path, cmd: CommandSpec) -> Launch: ...


def _deny_forms(paths: list[Path]) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        p = Path(os.path.abspath(p))
        real = Path(os.path.realpath(p))
        out += [p] if real == p else [p, real]
    return list(dict.fromkeys(out))


def macos_deny_read(config: Config) -> list[Path]:
    """What a sandboxed check may never read: every account dir and the gh
    dir (`Config.sandbox_deny_read`), the state dir, and every M3c credential
    location under the operator's home; each followed by its real path when
    that differs (`/var` -> `/private/var`), duplicates dropped, order kept.
    Also the Linux laptop's mask list."""
    from switchboard.runtimes.home_confine import CREDENTIAL_PATHS

    home = Path.home()
    paths = [
        *config.sandbox_deny_read(),
        config.settings.db_path.parent,
        *(home / rel for rel in CREDENTIAL_PATHS),
    ]
    # M4 final security review (I4): the bot token file, wherever it is.
    if config.settings.telegram_token_file is not None:
        paths.append(config.settings.telegram_token_file)
    return _deny_forms(paths)


def _profile_str(path: Path | str) -> str:
    text = str(path)
    if "\0" in text or "\n" in text or "\r" in text:
        raise ValueError(f"path cannot go into a sandbox profile: {text!r}")
    return text.replace("\\", "\\\\").replace('"', '\\"')


def render_macos_profile(checkout: Path, deny_read: list[Path], network: bool) -> str:
    real = _profile_str(os.path.realpath(checkout))
    if deny_read:
        subpaths = " ".join(f'(subpath "{_profile_str(p)}")' for p in deny_read)
        rule = f"(deny file-read* {subpaths})"
    else:
        rule = ""  # a bare (deny file-read*) would deny every read
    return (
        MACOS_PROFILE.replace("@CHECKOUT@", real)
        .replace("@NETWORK@", MACOS_NETWORK_RULE if network else "")
        .replace("@DENY_READ_RULE@", rule)
    )


def _host() -> str:
    return f"{platform_mod.system().lower()} {platform_mod.machine()}"


def _file_sha(path: str) -> str:
    try:
        return sha256_hex(Path(path).read_bytes())
    except OSError:
        return "unknown"


def _bwrap_version() -> str:
    try:
        res = subprocess.run(
            ["bwrap", "--version"], capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.TimeoutExpired):
        return "bwrap (version unknown)"
    out = res.stdout.strip().splitlines()
    return out[0][:80] if res.returncode == 0 and out else "bwrap (version unknown)"


class SandboxCheckRunner:
    """The daemon's check runner. The mode is explicit so every mode's Launch
    can be built (and asserted on) on any host; `for_config` picks it."""

    def __init__(
        self, config: Config, mode: Literal["server", "linux", "macos"]
    ) -> None:
        s = config.settings
        if mode == "server":
            if s.delivery.check_worker_cli is None:
                raise ValueError("server mode needs delivery.check_worker_cli")
        elif mode in ("linux", "macos"):
            if s.worker_user:
                raise ValueError(
                    "worker_user is set: validation runs only through "
                    "delivery.check_worker_cli, never a laptop sandbox started "
                    "as the daemon user"
                )
        else:
            raise ValueError(f"unknown sandbox mode {mode!r}")
        self.config = config
        self.mode = mode
        if mode == "server":
            sandbox, wrapper = "check-worker (bwrap)", _file_sha(CHECK_WORKER)
        elif mode == "linux":
            sandbox, wrapper = _bwrap_version(), "unknown"
        else:
            sandbox, wrapper = "sandbox-exec", sha256_hex(MACOS_PROFILE.encode())
        self._describe = {
            "sandbox": sandbox,
            "wrapper_sha256": wrapper,
            "host": _host(),
        }

    @classmethod
    def for_config(
        cls, config: Config, *, platform: str = sys.platform
    ) -> "SandboxCheckRunner | None":
        """The runner for this host, or None (`sandbox_problem` says why)."""
        if sandbox_problem(config, platform=platform) is not None:
            return None
        if config.settings.delivery.check_worker_cli is not None:
            return cls(config, "server")
        return cls(config, "linux" if platform.startswith("linux") else "macos")

    def describe(self) -> dict:
        return dict(self._describe)

    def preflight(self, checkout: Path, cmd: CommandSpec) -> Launch:
        return self._build(checkout, cmd, preflight=True)

    def launch(self, checkout: Path, cmd: CommandSpec) -> Launch:
        return self._build(checkout, cmd, preflight=False)

    # -- building --------------------------------------------------------------

    def _build(self, checkout: Path, cmd: CommandSpec, *, preflight: bool) -> Launch:
        # M4S Task 9: offline in every mode, whatever the repo's old opt-ins
        # say. run_validation never hands a runner a network command; this is
        # the backstop.
        if cmd.network:
            raise SandboxRefusal(NETWORK_REFUSED)
        # end M4S Task 9
        if self.mode == "server":
            hop = self.config.settings.delivery.check_worker_cli
            # M4R Task 7: a workspace hook goes through `check-worker hook`
            # for both its preflight (/bin/true) and its run.
            word = "hook" if cmd.mode == "hook" else "preflight" if preflight else "run"
            # end M4R Task 7
            argv = [
                str(hop),
                word,  # M4R Task 7 (was: "preflight" if preflight else "run")
                str(checkout),
                cmd.cwd,
                str(cmd.timeout),
                "0",  # M4S Task 9: always offline (was: 1 for network: true)
                "--",
                *(("/bin/true",) if preflight else cmd.launch_argv),  # P1 Task 1
            ]
            return Launch(argv, {"PATH": SERVER_PATH, "LANG": "C.UTF-8"}, checkout)
        real, workdir = _checkout_paths(checkout, cmd.cwd)
        env = {
            "PATH": LINUX_PATH if self.mode == "linux" else MACOS_PATH,
            "LANG": "C.UTF-8",
            "CI": "1",
            "HOME": str(real / ".switchboard" / "home"),
            "TMPDIR": str(real / ".switchboard" / "tmp"),
        }
        true = "/bin/true" if self.mode == "linux" else "/usr/bin/true"  # macOS
        inner = (  # P1 Task 1: launch_argv (was: cmd.argv)
            [true]
            if preflight
            else ["/bin/sh", "-c", SCRATCH_SH, "sh", *cmd.launch_argv]
        )
        deny = macos_deny_read(self.config)
        if self.mode == "linux":
            return Launch(
                # M4S Task 9: network=False always (was: cmd.network)
                _bwrap_argv(real, workdir, deny, False, env, inner),
                env,
                real,
            )
        try:
            # M4S Task 9: network=False always (was: cmd.network)
            profile = render_macos_profile(real, deny, network=False)
        except ValueError as exc:
            raise SandboxRefusal(str(exc)) from exc
        env[CHECK_ID_ENV] = secrets.token_hex(16)  # M10
        return Launch([SANDBOX_EXEC, "-p", profile, "--", *inner], env, workdir)


def _checkout_paths(checkout: Path, cwd: str) -> tuple[Path, Path]:
    """(real checkout, real working dir), refusing a missing checkout and a
    cwd that resolves outside it (a committed symlink)."""
    real = Path(os.path.realpath(checkout))
    if not real.is_dir():
        raise SandboxRefusal(f"check checkout {checkout} is not a directory")
    workdir = Path(os.path.realpath(real / cwd))
    if workdir != real and real not in workdir.parents:
        raise SandboxRefusal(f"cwd {cwd!r} resolves outside the check checkout")
    if not workdir.is_dir():
        raise SandboxRefusal(f"cwd {cwd!r} is not a directory in the checkout")
    return real, workdir


def _bwrap_argv(
    real: Path,
    workdir: Path,
    deny: list[Path],
    network: bool,
    env: dict[str, str],
    inner: list[str],
) -> list[str]:
    """deploy/check-worker's bubblewrap arguments, plus masks over the
    operator's credential locations (a laptop runs as the operator). Masks
    come before the checkout bind, so a checkout under a masked dir stays
    visible and nothing masked is re-exposed."""
    args = [
        "bwrap",
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-ipc",  # M4 final security review (I3)
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
    ]
    for p in deny:
        if p.is_symlink():
            continue  # its real path is in the list too
        if p.is_dir():
            args += ["--tmpfs", str(p)]
        elif p.exists():
            args += ["--ro-bind", "/dev/null", str(p)]
    args += _session_masks()  # M4 final security review (I3)
    args += _socket_dir_masks()  # M4S final fix B (C2)
    args += ["--bind", str(real), str(real)]
    if not network:
        args.append("--unshare-net")
    args += ["--chdir", str(workdir), "--clearenv"]
    for key, value in env.items():
        args += ["--setenv", key, value]
    return [*args, "--", *inner]


def _session_masks() -> list[str]:
    """M4 final security review (I3): an empty tmpfs over the operator's
    /run/user/<uid> and /dev/null over each container daemon socket that
    exists (by real path, once: /var/run is usually a link to /run)."""
    args: list[str] = []
    run_user = RUN_USER_DIR.format(uid=os.getuid())
    if os.path.isdir(run_user) and not os.path.islink(run_user):
        args += ["--tmpfs", run_user]
    seen: set[str] = set()
    for sock in CONTAINER_SOCKETS:
        real = os.path.realpath(sock)
        if real in seen or not os.path.exists(real):
            continue
        seen.add(real)
        args += ["--ro-bind", "/dev/null", real]
    return args


# M4S final fix B (C2)
def _socket_dir_masks() -> list[str]:
    """An empty tmpfs over each daemon socket dir (SOCKET_DIRS) and each of
    the operator's VM-manager dirs (HOME_SOCKET_DIRS) that is a real
    directory; after the I3 masks (which it may cover), before the checkout
    bind."""
    home = Path.home()
    args: list[str] = []
    for d in (*SOCKET_DIRS, *(str(home / rel) for rel in HOME_SOCKET_DIRS)):
        if os.path.isdir(d) and not os.path.islink(d):
            args += ["--tmpfs", d]
    return args


# end M4S final fix B


class RefusingCheckRunner:
    """No sandbox on this host: every command is refused before it runs, so
    the validation ends as `infra_error` with the fix line."""

    def __init__(self, reason: str) -> None:
        self.reason = reason

    def describe(self) -> dict:
        return {
            "sandbox": "none (refused)",
            "wrapper_sha256": "unknown",
            "host": _host(),
        }

    def preflight(self, checkout: Path, cmd: CommandSpec) -> Launch:
        raise SandboxRefusal(self.reason)

    def launch(self, checkout: Path, cmd: CommandSpec) -> Launch:
        raise SandboxRefusal(self.reason)


# fullaccess
FULL_ACCESS_SANDBOX = "none (full access)"


class FullAccessCheckRunner:
    """A full-access repo's validation (config.repo_full_access): the
    command runs as the operator would run it, with nothing confining it.
    argv runs directly in the command's cwd inside the checkout (its own
    process group: `execute` kills it), with the operator's environment
    (only the daemon's secrets taken out), the real HOME (pnpm's default
    store, docker's config), CI=1 and the network open; `network: true` is
    honoured. Receipts say so (`describe`). Never on a server: there
    repo_full_access is always False."""

    network_ok = True  # run_validation runs a `network: true` command

    def __init__(self, config: Config) -> None:
        self.config = config

    def describe(self) -> dict:
        return {"sandbox": FULL_ACCESS_SANDBOX, "wrapper": "none", "host": _host()}

    @staticmethod
    def _env() -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in SECRET_ENVS}
        env["CI"] = "1"
        env.setdefault("HOME", str(Path.home()))
        return env

    def preflight(self, checkout: Path, cmd: CommandSpec) -> Launch:
        """The checkout exists, the cwd is inside it, and argv[0] resolves
        on PATH or as a path in the checkout; SandboxRefusal otherwise."""
        _, workdir = _checkout_paths(checkout, cmd.cwd)
        env = self._env()
        program = cmd.argv[0] if cmd.argv else ""
        if not program:
            raise SandboxRefusal(f"command {cmd.name!r} has no argv")
        if "/" in program:
            path = Path(program) if program.startswith("/") else workdir / program
            ok = os.access(path, os.X_OK) and path.is_file()
        else:
            ok = shutil.which(program, path=env.get("PATH")) is not None
        if not ok:
            raise SandboxRefusal(
                f"{program!r} ({cmd.name}) is not on PATH or in the checkout; fix: "
                "install it, or name it by its path in repos.yaml"
            )
        return Launch(["/bin/sh", "-c", "exit 0"], env, workdir)

    def launch(self, checkout: Path, cmd: CommandSpec) -> Launch:
        _, workdir = _checkout_paths(checkout, cmd.cwd)
        return Launch(list(cmd.launch_argv), self._env(), workdir)


# end fullaccess


def runner_for(
    config: Config,
    *,
    repo: str | None = None,  # fullaccess: the repo whose checks run
    platform: str = sys.platform,
) -> CheckRunner:
    """The runner the daemon uses: a sandbox, or one that refuses with
    `sandbox_problem`'s reason. fullaccess: a full-access `repo`'s runs
    unsandboxed (FullAccessCheckRunner); no `repo` (evals: their scores must
    stay comparable) always gets the sandbox."""
    if repo is not None and repo_full_access(config, repo):  # fullaccess
        return FullAccessCheckRunner(config)
    runner = SandboxCheckRunner.for_config(config, platform=platform)
    if runner is not None:
        return runner
    reason = sandbox_problem(config, platform=platform) or "no validation sandbox"
    return RefusingCheckRunner(reason)


def sandbox_problem(
    config: Config,
    platform: str = sys.platform,
    repo: str | None = None,  # fullaccess
) -> str | None:
    """Why this host cannot sandbox validation commands (with a fix), or
    None. Doctor and admission use it. fullaccess: None for a full-access
    `repo` (nothing is sandboxed there)."""
    if repo is not None and repo_full_access(config, repo):  # fullaccess
        return None
    s = config.settings
    hop = s.delivery.check_worker_cli
    if s.worker_user and hop is None:
        return (
            "worker_user is set but delivery.check_worker_cli is not: validation "
            "never runs as the daemon user; fix: install deploy/check-worker and "
            "deploy/check-worker-cli and set delivery.check_worker_cli in "
            f"switchboard.yaml ({DELIVERY_DOC}, step 4), then restart"
        )
    if hop is not None:
        if not (os.path.isfile(hop) and os.access(hop, os.X_OK)):
            return (
                f"{hop} (delivery.check_worker_cli) is missing or not executable; "
                "fix: install deploy/check-worker and deploy/check-worker-cli "
                f"({DELIVERY_DOC} step 4)"
            )
        return None
    if platform.startswith("linux"):
        if shutil.which("bwrap") is None:
            return (
                "bubblewrap (bwrap) is not installed, so validation commands "
                "cannot be sandboxed; fix: install bubblewrap (apt install "
                "bubblewrap)"
            )
        return None
    if platform == "darwin":
        if not os.access(SANDBOX_EXEC, os.X_OK):
            return (
                f"sandbox-exec is missing ({SANDBOX_EXEC}), so validation "
                "commands cannot be sandboxed on this Mac; fix: run Switchboard "
                "on a Mac with sandbox-exec or on Linux with bubblewrap"
            )
        return None
    return (
        f"no sandbox for validation on {platform}; fix: run Switchboard on "
        "Linux (bubblewrap) or macOS (sandbox-exec)"
    )


# --- execution ---------------------------------------------------------------


@dataclass(frozen=True)
class Ran:
    exit_code: int | None
    timed_out: bool
    duration_ms: int
    output_sha256: str
    output_bytes: int
    tail: str


def _killpg(pid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


# M4 final security review (M10)
PS = "/bin/ps"


def _marked_pids(marker: str) -> list[int]:
    """Processes of this user whose launch environment carries
    `SB_CHECK_ID=<marker>` (`ps -E` shows it). Best effort: a process that
    started a child with a scrubbed environment hides that child."""
    try:
        res = subprocess.run(
            [PS, "-E", "-ww", "-x", "-o", "pid=,command="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    needle = f"{CHECK_ID_ENV}={marker}"
    pids = []
    for line in res.stdout.splitlines():
        pid, _, rest = line.strip().partition(" ")
        if pid.isdigit() and needle in rest.split() and int(pid) != os.getpid():
            pids.append(int(pid))
    return pids


def _kill_marked(marker: str) -> None:
    """SIGKILL every process a macOS check left behind: `setsid` children
    are outside the process group the executor kills. Linux needs none of
    this (bubblewrap's PID namespace ends with the command; the server's
    check-worker runs under `timeout --kill-after` in one, too)."""
    for pid in _marked_pids(marker):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)


# end M4 final security review (M10)


def _open_log(log_path: Path) -> int:
    log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
    return os.open(log_path, flags, 0o600)


def _tail_text(tail: bytes, truncated: bool) -> str:
    if truncated:
        # The buffer starts mid-line: drop that partial line, so a token cut
        # at the boundary never escapes redaction as a fragment.
        cut = tail.find(b"\n")
        tail = tail[cut + 1 :] if cut >= 0 else b""
    lines = tail.decode("utf-8", errors="replace").splitlines()[-TAIL_LINES:]
    return redact("\n".join(lines))


# fullaccess fixes: the log is redacted as it is written (the operator's
# session reads these dirs: orchestrator/policy.operator_read_roots).
_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
# a line longer than this is redacted in pieces; never more than redact()
# keeps (main green: #126 drops what is past REDACT_CAP)
REDACT_HOLD = REDACT_CAP


class _RedactingLog:
    """Whole lines, redacted (activity.redact), to `log`; a private key
    block spanning chunks is dropped up to its END line."""

    def __init__(self, log: Any) -> None:
        self.log = log
        self.pending = b""
        self.in_key = False

    def feed(self, data: bytes) -> None:
        self.pending += data
        cut = self.pending.rfind(b"\n")
        if cut < 0 and len(self.pending) <= REDACT_HOLD:
            return
        if cut < 0:
            cut = len(self.pending) - 1
        done, self.pending = self.pending[: cut + 1], self.pending[cut + 1 :]
        self._write_pieces(done)

    def close(self) -> None:
        if self.pending:
            self._write_pieces(self.pending)
            self.pending = b""

    # main green: redact() keeps at most REDACT_CAP bytes of what it is given
    def _write_pieces(self, data: bytes) -> None:
        """`data` written in pieces of at most REDACT_HOLD bytes: whole lines
        when one fits, else cut on a UTF-8 character boundary."""
        while data:
            piece = data[:REDACT_HOLD]
            if len(data) > REDACT_HOLD:
                if (nl := piece.rfind(b"\n")) >= 0:
                    piece = piece[: nl + 1]
                else:
                    end = len(piece)
                    while end > 1 and data[end] & 0xC0 == 0x80:
                        end -= 1
                    piece = piece[:end]
            data = data[len(piece) :]
            self._write(piece.decode("utf-8", errors="replace"))

    # end main green

    def _write(self, text: str) -> None:
        if self.in_key:
            end = _KEY_END.search(text)
            if end is None:
                return
            self.in_key = False
            text = text[end.end() :]
        begins = list(_KEY_BEGIN.finditer(text))
        if begins and _KEY_END.search(text, begins[-1].end()) is None:
            self.in_key = True  # redact() hides it to the end of this text
        self.log.write(redact(text).encode())


# end fullaccess fixes


async def execute(
    launch: Launch,
    timeout: int,
    log_path: Path,
    *,
    monotonic: Callable[[], float] = time.monotonic,
) -> Ran:
    """Run one launch in its own process group; stdout and stderr merged,
    the whole stream hashed and counted, the first 5 MB logged (redacted
    line by line: fullaccess fixes), the last
    200 lines (64 KB at most) kept redacted. On timeout the group gets
    SIGTERM, then SIGKILL after KILL_GRACE; when the command ends the group
    is killed too (no background child outlives its check). Raises OSError
    when the process cannot start."""
    fd = _open_log(log_path)
    started = monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *launch.argv,
            cwd=launch.cwd,
            env=launch.env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    except BaseException:
        os.close(fd)
        raise
    digest, total, tail = hashlib.sha256(), 0, bytearray()
    timed_out = False

    async def pump() -> None:
        nonlocal total
        with os.fdopen(fd, "wb") as log:
            out = _RedactingLog(log)  # fullaccess fixes: never raw
            assert proc.stdout is not None
            try:
                while chunk := await proc.stdout.read(65536):
                    digest.update(chunk)
                    if total < OUTPUT_LOG_CAP:
                        out.feed(chunk[: OUTPUT_LOG_CAP - total])
                    total += len(chunk)
                    tail.extend(chunk)
                    del tail[:-TAIL_BUFFER]
            finally:
                out.close()

    reader = asyncio.create_task(pump())
    try:
        try:
            await asyncio.wait_for(proc.wait(), timeout)
        except TimeoutError:
            timed_out = True
            _killpg(proc.pid, signal.SIGTERM)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), KILL_GRACE)
        _killpg(proc.pid, signal.SIGKILL)  # children outlive SIGTERM and exit
        await proc.wait()
    except BaseException:
        _killpg(proc.pid, signal.SIGKILL)
        raise
    finally:
        if marker := launch.env.get(CHECK_ID_ENV):  # M10
            await asyncio.to_thread(_kill_marked, marker)
        await asyncio.wait({reader}, timeout=5)
        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await reader
    duration = round((monotonic() - started) * 1000)
    return Ran(
        None if timed_out else proc.returncode,
        timed_out,
        duration,
        digest.hexdigest(),
        total,
        _tail_text(bytes(tail), total > len(tail)),
    )


# --- run_validation ----------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    validation_id: str
    status: Literal["passed", "failed", "infra_error", "interrupted"]
    evidence_digest: str | None
    failed: tuple[str, ...]
    advisory_failed: tuple[str, ...]
    infra_reason: str | None


def _reason(text: str) -> str:
    text = text.strip()
    return text if len(text) <= REASON_MAX else "…" + text[-(REASON_MAX - 1) :]


async def run_validation(
    core: Core,
    *,
    wf_id: str,
    candidate_id: str,
    candidate_sha: str,
    tree_sha: str,
    checkout: Path,
    workspace_id: str | None,
    validation: ValidationConfig,
    runner: CheckRunner,
    attempt: int,
    log_dir: Path,
    monotonic: Callable[[], float] = time.monotonic,
    identity: WorkspaceIdentity | None = None,  # P1 Task 1
) -> Outcome:
    """Run every command of `validation` against the checkout and record the
    validation, its receipts and their events. Logs go to
    `<log_dir>/<validation id>/<seq>.log`. P1 Task 1: an `identity` (its
    worktree the `checkout`) gives every command the run identity env."""
    cfg_digest = config_digest(validation)
    specs = [  # P1 Task 1: identity
        CommandSpec.from_config(c, validation, identity) for c in validation.commands
    ]
    described = runner.describe()
    va_id = new_id("va")
    with core.tx():
        core.conn.execute(
            "INSERT INTO validations (id, candidate_id, attempt, workspace_id,"
            " status, config_digest, started_at) VALUES (?, ?, ?, ?, 'running', ?, ?)",
            (va_id, candidate_id, attempt, workspace_id, cfg_digest, core.now()),
        )
        core._event(
            "workflow",
            wf_id,
            "validation.started",
            validation_id=va_id,
            candidate_id=candidate_id,
            attempt=attempt,
            config_digest=cfg_digest,
            commands=len(specs),
        )
    shas: list[str] = []
    failed: list[str] = []
    advisory: list[str] = []
    # M4S Task 9: a `network: true` command (a delivery admitted before the
    # upgrade, or repos.yaml edited since) is recorded `refused` and never
    # launched. A required one ends the validation as `infra_error` before
    # anything runs: only the operator can fix repos.yaml, so no correction
    # cycle goes to the builder, and `retry_validation` reruns it once fixed.
    # An optional one is advisory, and the other commands run.
    net = [c.name for c in specs if c.network]
    # fullaccess: a full-access repo's runner runs them (the network is open)
    online = getattr(runner, "network_ok", False) is True
    if not online and any(c.network and c.required for c in specs):
        for seq, cmd in enumerate(specs, start=1):
            if cmd.network:
                _refuse_network(core, wf_id, va_id, seq, cmd, described)
        reason = (
            f"validation commands {', '.join(net)} ask for the network; "
            f"fix: {NETWORK_REFUSED}"
        )
        return _infra_finish(core, wf_id, va_id, reason)
    # end M4S Task 9
    for seq, cmd in enumerate(specs, start=1):
        # M4S Task 9: an optional network command (required ones ended above)
        if cmd.network and not online:  # fullaccess: online runs it
            _refuse_network(core, wf_id, va_id, seq, cmd, described)
            advisory.append(cmd.name)
            continue
        # end M4S Task 9
        rid = new_id("vr")
        started_at = core.now()
        with core.tx():
            core.conn.execute(
                "INSERT INTO validation_receipts (id, validation_id, seq, name,"
                " argv_json, cwd, required, network, status, runner_json,"
                " started_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)",
                (
                    rid,
                    va_id,
                    seq,
                    cmd.name,
                    json.dumps(list(cmd.argv)),
                    cmd.cwd,
                    int(cmd.required),
                    int(cmd.network),
                    json.dumps(described, sort_keys=True),
                    started_at,
                ),
            )
        reason = await preflight(runner, checkout, cmd, log_dir / va_id, seq)
        ran: Ran | None = None
        if reason is None:
            try:
                launch = runner.launch(checkout, cmd)
                ran = await execute(
                    launch,
                    cmd.timeout,
                    log_dir / va_id / f"{seq}.log",
                    monotonic=monotonic,
                )
            except SandboxRefusal as exc:
                reason = _reason(str(exc))
            except OSError as exc:
                reason = _reason(f"the sandbox could not start: {exc}")
        if ran is None:
            return _infra(core, wf_id, va_id, rid, seq, cmd, reason or "infra error")
        status = "passed" if ran.exit_code == 0 else "failed"
        finished_at = core.now()
        receipt = {
            "candidate_sha": candidate_sha,
            "tree_sha": tree_sha,
            "name": cmd.name,
            "argv": list(cmd.argv),
            "cwd": cmd.cwd,
            "required": cmd.required,
            "network": cmd.network,
            "config_digest": cfg_digest,
            "exit_code": ran.exit_code,
            "timed_out": ran.timed_out,
            "duration_ms": ran.duration_ms,
            "output_sha256": "sha256:" + ran.output_sha256,
            "output_bytes": ran.output_bytes,
            "runner": described,
            "started_at": started_at,
            "finished_at": finished_at,
        }
        rsha = receipt_sha256(receipt)
        with core.tx():
            core.conn.execute(
                "UPDATE validation_receipts SET status = ?, exit_code = ?,"
                " timed_out = ?, duration_ms = ?, output_sha256 = ?, output_bytes = ?,"
                " output_tail = ?, receipt_sha256 = ?, finished_at = ?"
                " WHERE id = ? AND status = 'running'",
                (
                    status,
                    ran.exit_code,
                    int(ran.timed_out),
                    ran.duration_ms,
                    receipt["output_sha256"],
                    ran.output_bytes,
                    ran.tail,
                    rsha,
                    finished_at,
                    rid,
                ),
            )
            core._event(
                "workflow",
                wf_id,
                "validation.receipt",
                validation_id=va_id,
                seq=seq,
                name=cmd.name,
                status=status,
                required=cmd.required,
            )
        shas.append(rsha)
        if status == "failed":
            (failed if cmd.required else advisory).append(cmd.name)
    digest = evidence_digest(shas)
    final = "failed" if failed else "passed"
    with core.tx():
        core.conn.execute(
            "UPDATE validations SET status = ?, evidence_digest = ?, finished_at = ?"
            " WHERE id = ? AND status = 'running'",
            (final, digest, core.now(), va_id),
        )
        core._event(
            "workflow",
            wf_id,
            "validation.finished",
            validation_id=va_id,
            status=final,
            evidence_digest=digest,
            failed=failed,
            advisory_failed=advisory,
        )
    return Outcome(va_id, final, digest, tuple(failed), tuple(advisory), None)


async def preflight(
    runner: CheckRunner, checkout: Path, cmd: CommandSpec, log_dir: Path, seq: int
) -> str | None:
    """None when the sandbox works for this command, else the reason."""
    try:
        launch = runner.preflight(checkout, cmd)
        pre = await execute(launch, PREFLIGHT_TIMEOUT, log_dir / f"{seq}.preflight")
    except SandboxRefusal as exc:
        return _reason(str(exc))
    except OSError as exc:
        return _reason(f"the sandbox could not start: {exc}")
    if pre.timed_out:
        return f"sandbox preflight timed out after {PREFLIGHT_TIMEOUT} s"
    if pre.exit_code != 0:
        return _reason(pre.tail) or f"sandbox preflight exited {pre.exit_code}"
    return None


_preflight = preflight  # the old name, kept for parallel tasks


def _infra(
    core: Core,
    wf_id: str,
    va_id: str,
    rid: str,
    seq: int,
    cmd: CommandSpec,
    reason: str,
) -> Outcome:
    now = core.now()
    with core.tx():
        core.conn.execute(
            "UPDATE validation_receipts SET status = 'infra_error', output_tail = ?,"
            " finished_at = ? WHERE id = ? AND status = 'running'",
            (reason, now, rid),
        )
        core.conn.execute(
            "UPDATE validations SET status = 'infra_error', finished_at = ?"
            " WHERE id = ? AND status = 'running'",
            (now, va_id),
        )
        core._event(
            "workflow",
            wf_id,
            "validation.receipt",
            validation_id=va_id,
            seq=seq,
            name=cmd.name,
            status="infra_error",
            required=cmd.required,
        )
        core._event(
            "workflow",
            wf_id,
            "validation.finished",
            validation_id=va_id,
            status="infra_error",
            evidence_digest=None,
            reason=reason,
        )
    return Outcome(va_id, "infra_error", None, (), (), reason)


# M4S Task 9
def _refuse_network(
    core: Core, wf_id: str, va_id: str, seq: int, cmd: CommandSpec, described: dict
) -> None:
    """One `refused` receipt row for a `network: true` command: nothing was
    launched, so nothing was measured (no exit code, no receipt hash); the
    tail is the fix line."""
    now = core.now()
    with core.tx():
        core.conn.execute(
            "INSERT INTO validation_receipts (id, validation_id, seq, name,"
            " argv_json, cwd, required, network, status, output_tail, runner_json,"
            " started_at, finished_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'refused', ?, ?, ?, ?)",
            (
                new_id("vr"),
                va_id,
                seq,
                cmd.name,
                json.dumps(list(cmd.argv)),
                cmd.cwd,
                int(cmd.required),
                NETWORK_REFUSED,
                json.dumps(described, sort_keys=True),
                now,
                now,
            ),
        )
        core._event(
            "workflow",
            wf_id,
            "validation.receipt",
            validation_id=va_id,
            seq=seq,
            name=cmd.name,
            status="refused",
            required=cmd.required,
        )


def _infra_finish(core: Core, wf_id: str, va_id: str, reason: str) -> Outcome:
    """End the validation as `infra_error` (no receipt is left running)."""
    with core.tx():
        core.conn.execute(
            "UPDATE validations SET status = 'infra_error', finished_at = ?"
            " WHERE id = ? AND status = 'running'",
            (core.now(), va_id),
        )
        core._event(
            "workflow",
            wf_id,
            "validation.finished",
            validation_id=va_id,
            status="infra_error",
            evidence_digest=None,
            reason=reason,
        )
    return Outcome(va_id, "infra_error", None, (), (), reason)


# end M4S Task 9


def mark_interrupted(core: Core, wf_id: str) -> list[str]:
    """Recovery: every `running` validation of the workflow (and its open
    receipts) becomes `interrupted`, with no digest. Returns their ids."""
    with core.tx():
        ids = [
            r[0]
            for r in core.conn.execute(
                "SELECT v.id FROM validations v JOIN candidates c"
                " ON c.id = v.candidate_id WHERE c.workflow_id = ?"
                " AND v.status = 'running' ORDER BY v.started_at, v.id",
                (wf_id,),
            )
        ]
        now = core.now()
        for va_id in ids:
            core.conn.execute(
                "UPDATE validation_receipts SET status = 'interrupted',"
                " finished_at = ? WHERE validation_id = ? AND status = 'running'",
                (now, va_id),
            )
            core.conn.execute(
                "UPDATE validations SET status = 'interrupted', evidence_digest = NULL,"
                " finished_at = ? WHERE id = ? AND status = 'running'",
                (now, va_id),
            )
            core._event(
                "workflow", wf_id, "validation.interrupted", validation_id=va_id
            )
    return ids


# Pair Task 18: a required check that could not run as configured (the
# operator's validator, not the candidate) is a config error: it reaches the
# operator once, as one plain sentence, and never goes to the builder (who
# cannot fix it). Read from the receipt's exit code and output tail only to
# choose that path; nothing here is written into a receipt.


@dataclass(frozen=True)
class CommandResult:
    """What `environment_failure` reads of one finished command."""

    exit_code: int | None
    output: str  # stdout and stderr, merged (the receipt's tail)
    timed_out: bool = False

    @classmethod
    def of_receipt(cls, r: Any) -> "CommandResult":
        return cls(r.exit_code, r.output_tail or "", bool(r.timed_out))


CONFIG_ERROR_TEXT = (
    "The {repo} check `{name}` can't run as configured: {reason}. "
    "Fix it in the validator, then Retry."
)
# Fix round 1: EPERM / EACCES counts only on a command-level line (`fatal:`,
# `error:`, a lowercase command name such as `cp:` or `git:`, npm's `ERR!`),
# or a sandbox's deny line; never a test's own exception or assertion text
# (`PermissionError: … Permission denied` is the candidate's bug).
_DENIED = r"(?i:\bEPERM\b|\bEACCES\b|operation not permitted|permission denied)"
_PERMISSION = re.compile(
    rf"^\s*(?:(?:fatal|error|[a-z][\w.\-]*):.*{_DENIED}"
    rf"|npm (?:ERR!|error) .*{_DENIED})"
    r"|^\s*bwrap: |sandbox-exec: |\bdeny\(\d+\)",
    re.MULTILINE,
)
# A test runner reported failing tests: the command ran, its tests failed.
_TEST_FAILURE = re.compile(
    r"^\s*FAILED |AssertionError|^Traceback \(most recent call last\)"
    r"|\b\d+ failed\b|^\s*Tests:.*\bfailed\b",
    re.MULTILINE,
)
_MISSING = re.compile(r"not found|no such file", re.IGNORECASE)
_CAUSE_WORDS = {
    "permission": "permission denied",
    "missing_tool": "a tool it runs is missing (exit {code})",
    "usage": "it was called the wrong way (exit {code})",
}
_ABS_PATH = re.compile(r"(?<![\w.~])(?:~|/)[^\s:'\"]*/([^\s/:'\"]+)")
# Fix round 1: a SHA goes with the word that introduced it ("at <sha>").
_HEX_SHA = re.compile(
    r"(?:\b(?:at|@|commit|in|of)\s+)?\b(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{7,64}\b"
)
_SPACES = re.compile(r"\s+")
REASON_LINE_MAX = 200


def environment_failure(result: CommandResult) -> str | None:
    """One of "permission" (EPERM/EACCES in the output, or a sandbox-exec/bwrap
    deny), "missing_tool" (exit 126/127), "usage" (exit 64): the command
    could not run as configured. None for an ordinary failure (a test that
    failed, a timeout, a pass). Fix round 1: None whenever a test runner
    reported failures (`FAILED `, `AssertionError`, a traceback, `N
    failed`, `Tests: … failed`), and a permission error counts only on a
    command-level line."""
    if result.timed_out or result.exit_code in (None, 0):
        return None
    if _TEST_FAILURE.search(result.output):
        return None
    if result.exit_code in (126, 127):
        return "missing_tool"
    if result.exit_code == 64:
        return "usage"
    if _PERMISSION.search(result.output):
        return "permission"
    return None


def _cause_line(result: CommandResult, cause: str) -> str:
    """The output line that shows the cause: the first one matching it,
    else the first non-empty line ("" when there is none)."""
    lines = [ln.strip() for ln in result.output.splitlines() if ln.strip()]
    pattern = _PERMISSION if cause == "permission" else _MISSING
    for ln in lines:
        if pattern.search(ln):
            return ln
    return lines[0] if lines else ""


def plain_line(line: str) -> str:
    """One output line for the operator: an absolute or home path is cut to
    its last part (`…/exclude`), a SHA is dropped, spaces collapsed."""
    line = _ABS_PATH.sub(lambda m: f"…/{m.group(1)}", line)
    line = _HEX_SHA.sub("", line)
    line = _SPACES.sub(" ", line).strip().rstrip(".")
    line = re.sub(r"\s+([:,;])", r"\1", line)
    if len(line) > REASON_LINE_MAX:
        line = line[: REASON_LINE_MAX - 1].rstrip() + "…"
    return line


@dataclass(frozen=True)
class ConfigError:
    repo: str
    name: str
    cause: str  # environment_failure's word
    line: str  # plain_line of the cause line ("" when the output was empty)
    key: str  # the attention key: config_error:{repo}:{name}:{normalised line}
    text: str  # CONFIG_ERROR_TEXT


def config_error(repo: str, name: str, result: CommandResult) -> ConfigError | None:
    """The config error of one failed required command, or None."""
    from switchboard.workflow.blockers import normalise

    cause = environment_failure(result)
    if cause is None:
        return None
    line = plain_line(_cause_line(result, cause))
    reason = line or _CAUSE_WORDS[cause].format(code=result.exit_code)
    return ConfigError(
        repo=repo,
        name=name,
        cause=cause,
        line=line,
        key=f"config_error:{repo}:{name}:{normalise(line or cause)}",
        text=CONFIG_ERROR_TEXT.format(repo=repo, name=name, reason=reason),
    )


# end Pair Task 18
