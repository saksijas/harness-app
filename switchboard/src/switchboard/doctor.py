"""`switchboard doctor`: check on the host that workers cannot reach the daemon.

Run as root. Checks that need the worker's view run `sudo -n -u <user> -- ...`
through an injectable runner; only an explicit DENIED from a probe that ran
passes, and only after the same probe run as root (a control) reached the
target, so a stopped daemon or a missing database never reads as "isolated".

The probe interpreter is isolated (`python -I`: no cwd on sys.path, no user
site-packages, no PYTHON* env) and runs with cwd "/", so modules a worker
plants in a worktree, /tmp or its home cannot run as root in the control probe
or fake a DENIED. The probe prints its euid, which must match the expected user.
"""

import asyncio
import contextlib
import hashlib
import os
import pwd
import re
import secrets
import shlex
import stat
import subprocess
import sys
import tomllib
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml  # M3c Task 9 fixes: repos_file_check
from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    PermissionResultDeny,
    ToolResultBlock,
    ToolUseBlock,
)

from switchboard.config import TELEGRAM_TOKEN_ENV, Config
from switchboard.core.agent_setup import (
    claude_env_problem,
    codex_trust_toml,
    describe_setup,
    detect_setup,
)
from switchboard.core.plugins import scan_plugins
from switchboard.core.worktrees import config_includes, worktree_config_enabled
from switchboard.orchestrator import claude_brain
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.home_confine import home_confinement

LOOPBACK = ("127.0.0.1", "::1", "localhost")
CODEX_VERSION_RE = re.compile(r"codex-cli \d+\.\d+\.\d+")
CODEX_BIN = "/opt/switchboard/codex/codex"
ACCOUNTS_ROOT = "/srv/switchboard/accounts"  # as in deploy/codex-worker
HOP_LINE = (
    "exec /usr/bin/sudo -n -u {user} -- "
    '/usr/local/libexec/switchboard/codex-worker "$@"'
)
LAPTOP_CODEX_RISK = (
    "laptop mode (no worker users): Codex sandboxed commands run as you and "
    "can read Claude credentials and every account home; accepted risk: M3c "
    "home read confinement covers Claude only (Codex's sandbox policy has no "
    "read paths); use server mode (sbcodex) for Codex"
)
PROBE_RESULTS = ("DENIED", "OPEN", "MISSING", "UNREACHABLE")
SUDO = "/usr/bin/sudo"
LSATTR = "/usr/bin/lsattr"
# Programs that run arbitrary commands: excluded from the sandbox, they would
# run anything unsandboxed. Matched on the basename of the first word;
# python3.13 and the like by prefix.
RUNS_ANYTHING = frozenset(
    {
        *("sh", "bash", "zsh", "dash", "fish", "ksh", "csh", "tcsh", "ash"),
        *("env", "xargs", "busybox", "perl", "node", "ruby", "sudo", "su"),
    }
)

# Runs as the worker user; prints `<marker> <euid>`, or exits non-zero with a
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
    result = "DENIED"
except FileNotFoundError:
    result = "MISSING"
except ConnectionRefusedError:
    result = "UNREACHABLE"
else:
    result = "OPEN"
print(result, os.geteuid())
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
    # M3c Task 11: ok, but the operator should read it (prints WARN; the
    # exit status only looks at ok).
    warn: bool = False


def stat_python(path: str) -> os.stat_result:
    """stat() of the probe interpreter (follows symlinks: the real binary)."""
    return os.stat(path)


def stat_path(path: str) -> os.stat_result:
    """stat() of an account home (the real mode and owner)."""
    return os.stat(path)


def lookup_uid(user: str) -> int:
    """The uid of a local user; KeyError if there is none."""
    return pwd.getpwnam(user).pw_uid


def run_command(argv: list[str], *, cwd: str = "/") -> CommandResult:
    """Run argv in cwd ("/": nothing a worker can write) with a 20 s timeout.

    Never raises.
    """
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=20,
            stdin=subprocess.DEVNULL,
            cwd=cwd,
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


def _outcome(result: CommandResult, user: str, uid: int) -> str:
    """The probe's marker, or `ERROR <reason>` unless it clearly ran as uid."""
    words = result.stdout.split()
    if result.returncode != 0 or not words or words[0] not in PROBE_RESULTS:
        return f"ERROR {_reason(result)}"
    if len(words) == 1:
        return f"ERROR probe did not run as {user} (no euid)"
    if len(words) != 2:
        return f"ERROR {_reason(result)}"
    if words[1] != str(uid):
        return f"ERROR probe did not run as {user} (euid {words[1][:20]})"
    return words[0]


def _probe_argv(python: str, kind: str, target: str) -> list[str]:
    return [python, "-I", "-c", PROBE, kind, target]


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
    # M4 final security review (I4): a token file keeps it out of the env.
    if (path := config.settings.telegram_token_file) is not None:
        from switchboard.config import read_secret_file

        try:
            read_secret_file(path, "telegram_token_file")
        except ValueError as exc:
            return Check("telegram", False, str(exc))
        return Check("telegram", True, f"telegram_token_file {path} is set")
    if environ.get(TELEGRAM_TOKEN_ENV):
        return Check("telegram", True, f"{TELEGRAM_TOKEN_ENV} is set")
    missing = (
        f"telegram_chat_id is set but {TELEGRAM_TOKEN_ENV} is missing "
        "(pass the systemd EnvironmentFile with --env-file)"
    )
    return Check("telegram", False, missing)


# What a finished `npm run build` leaves in web-ui/dist: the app shell and the
# service worker (written last; scripts/check-sw.mjs then verifies it).
DASHBOARD_FILES = ("index.html", "sw.js")


def _dashboard(config: Config) -> Check:
    """The built dashboard the daemon serves under /app/.

    Without it the daemon still starts, `/` stays the M1 pages and /app/ is
    404, so a deploy that skipped the build would otherwise go unnoticed.
    Access to it is Tailscale-only (no sign-in, no Web Push: user decision),
    so there is nothing about auth or push to check here.
    """
    dist = config.settings.dashboard_path
    missing = [n for n in DASHBOARD_FILES if not (dist / n).is_file()]
    if missing:
        return Check(
            "dashboard", False,
            f"{dist} has no {', '.join(missing)}: run `npm ci && npm run build` "
            "in web-ui (deploy/README.md, step 3)",
        )  # fmt: skip
    return Check("dashboard", True, f"built at {dist} (served under /app/)")


def _sandbox(config: Config) -> Check:
    """The effective worker sandbox, as ClaudeRuntime builds it for each account.

    Sandboxed commands must not read any account's CLAUDE_CONFIG_DIR (OAuth
    credentials, session transcripts including the orchestrator's).
    """
    runtime = ClaudeRuntime.for_config(config)
    git_dir = config.repos[0].path / ".git" if config.repos else None
    # M3c Task 8: every account config dir, then the gh config dir.
    config_dirs = [str(p) for p in config.sandbox_deny_read()]
    problems: list[str] = []
    for account in config.accounts:
        try:
            settings = runtime.isolation(account.config_dir, git_dir)["sandbox"]
        except ValueError as exc:
            # M3c security review: the laptop home policy refuses a setting
            # (home_read_allow, a repo path, worktree_root); report, not crash.
            return Check("sandbox", False, f"{exc} (fix it in the config)")
        if settings is None:
            return Check("sandbox", False, "sandbox.enabled is false")
        safe = (
            settings.get("autoAllowBashIfSandboxed") is False
            and settings.get("allowUnsandboxedCommands") is False
            and settings.get("failIfUnavailable") is True
        )
        if not safe:
            return Check("sandbox", False, f"unsafe sandbox settings: {settings}")
        denied = settings.get("filesystem", {}).get("denyRead", [])
        if missing := [d for d in config_dirs if d not in denied]:
            problems.append(
                f"runs on {account.alias} can read {', '.join(missing)} "
                "(not in filesystem.denyRead)"
            )
    if problems:
        return Check("sandbox", False, "; ".join(problems))
    return Check(
        "sandbox",
        True,
        "enabled; Bash still goes through can_use_tool; denyRead "
        + ", ".join(config_dirs),
    )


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
        program = _program(command)
        if program in RUNS_ANYTHING or program.startswith("python"):
            problems.append(f"{command!r} runs arbitrary commands")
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


def _not_writable(path: Path, problems: list[str]) -> bool:
    """False (with a problem noted) if path is missing or group/world-writable."""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError as exc:
        problems.append(f"{path}: {exc.strerror or exc}")
        return False
    if mode & 0o022:
        problems.append(f"{path} is group/world-writable ({mode:04o})")
        return False
    return True


def _immutable(path: Path, runner: Runner, problems: list[str]) -> None:
    result = runner([LSATTR, "-d", str(path)])
    words = result.stdout.split()
    if result.returncode != 0 or len(words) < 2:
        problems.append(f"could not verify immutability of {path}: {_reason(result)}")
    elif "i" not in words[0]:
        problems.append(f"{path} is not immutable (chattr +i)")


def _not_worker_owned(path: Path, worker_uid: int, problems: list[str]) -> None:
    """Its owner can chmod a path back to writable, whatever its mode now."""
    try:
        owner = path.stat().st_uid
    except OSError:
        return  # already reported by _not_writable
    if owner == worker_uid:
        problems.append(f"{path} is owned by the worker user (uid {worker_uid})")


def _repo_permissions(
    config: Config, runner: Runner, platform: str, worker_uid: int
) -> Check:
    """Workers must not be able to swap a clone's .git, config or hooks.

    A group-writable clone root (or its parent) lets sbworker rename .git (or
    the clone) away and drop in one whose config defines a filter driver; the
    daemon's `git worktree add` would run it; a clone root sbworker owns it can
    make writable again. .git itself stays group-writable for commits, so
    config and hooks must be immutable (checked on Linux).

    Also refused: `extensions.worktreeConfig` (git would read the
    worker-writable `.git/worktrees/<task>/config.worktree` in the daemon's
    task-worktree queries and in read-only runs, see
    core.worktrees.readonly_git_env), a planted main `.git/commondir`, and
    `include.path` / `includeIf.*` in `.git/config` (re-review A5).
    """
    linux = platform.startswith("linux")
    problems: list[str] = []
    paths = [p for repo in config.repos for p in (repo.path, repo.path.parent)]
    for path in dict.fromkeys(paths):
        _not_writable(path, problems)
        _not_worker_owned(path, worker_uid, problems)
    for repo in config.repos:
        for path in (repo.path / ".git" / "config", repo.path / ".git" / "hooks"):
            if _not_writable(path, problems) and linux:
                _immutable(path, runner, problems)
        git_dir = repo.path / ".git"
        if os.path.lexists(git_dir / "commondir"):
            problems.append(f"{git_dir}/commondir exists (planted): remove it")
        elif (git_dir / "config").is_file() and worktree_config_enabled(git_dir):
            problems.append(
                f"{git_dir}/config enables extensions.worktreeConfig (or it cannot "
                "be read): workers can write each task's config.worktree; turn it off"
            )
        if (git_dir / "config").is_file():
            includes = config_includes(git_dir)
            if includes is None:
                problems.append(f"{git_dir}/config could not be read for includes")
            elif includes:
                problems.append(
                    f"{git_dir}/config has include.path/includeIf entries "
                    f"({', '.join(sorted(set(includes))[:5])[:300]}): the included "
                    "file may be one workers can write; inline or remove them"
                )
    if problems:
        return Check("repo permissions", False, "; ".join(problems))
    detail = f"{len(config.repos)} repo(s): clone roots and .git config/hooks"
    if not linux:
        return Check("repo permissions", True, f"{detail}; immutability not checked")
    return Check("repo permissions", True, f"{detail} immutable")


# M3c Task 9 fixes
def repos_file_check(
    config: Config, owner_uid: int | None = None, owner: str = "<daemon user>"
) -> Check:
    """Which file holds the repo list (`repos_file`, else <config dir>/
    repos.yaml), that only its owner can write (whoever writes it registers
    any path as a repo), and that no entries are left in the config dir's
    repos.yaml when repos_file is set (they would be silently ignored).

    M3c final review: with `owner_uid` (the daemon user's uid), the file and,
    with `repos_file` set, its directory must belong to it or to root: any
    other owner (a worker user) can make it writable again and so register
    any path. (Root-owned is safe; `repo add` then refuses and says why.)"""
    path = config.repos_path
    if path is None:
        return Check("repos file", True, "repo list built in code")
    problems: list[str] = []
    if os.path.lexists(path):
        _not_writable(path, problems)
    _not_writable(path.parent, problems)
    if owner_uid is not None:
        owned = [path] if os.path.lexists(path) else []
        if config.settings.repos_file is not None:
            owned.append(path.parent)  # /etc/switchboard stays root's
        for target in owned:
            try:
                uid = target.lstat().st_uid
            except OSError:
                continue  # reported above
            if uid not in (owner_uid, 0):
                problems.append(
                    f"{target} is owned by uid {uid}, not the daemon user (uid "
                    f"{owner_uid}) or root; fix: chown {owner} {target}"
                )
    old = None if config.config_dir is None else config.config_dir / "repos.yaml"
    if config.settings.repos_file is not None and old is not None and old != path:
        try:
            data = yaml.safe_load(old.read_text()) if old.is_file() else None
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            data = None
        entries = data.get("repos") if isinstance(data, dict) else None
        if isinstance(entries, list) and entries:
            aliases = [str(e.get("alias")) for e in entries if isinstance(e, dict)]
            problems.append(
                f"{old} still lists {', '.join(aliases[:10])}, ignored because "
                f"repos_file is {path}; fix: move them into {path} and leave "
                f"`repos: []` in {old}"
            )
    if problems:
        return Check("repos file", False, "; ".join(problems))
    where = "" if path.exists() else " (not created yet: `repo add` creates it)"
    return Check("repos file", True, f"{path}{where}")


# end M3c Task 9 fixes


def _probe_python(python: str) -> Check:
    """Control probes run `python` as root: only root may be able to change it."""
    try:
        st = stat_python(python)
    except OSError as exc:
        return Check("probe python", False, f"{python}: {exc.strerror or exc}")
    mode = stat.S_IMODE(st.st_mode)
    if st.st_uid != 0:
        problem = f"is not owned by root (uid {st.st_uid})"
    elif mode & 0o022:
        problem = f"is group/world-writable ({mode:04o})"
    else:
        problem = None
    if problem is not None:
        detail = f"{python} {problem}; doctor runs it as root"
        return Check("probe python", False, detail)
    return Check("probe python", True, f"{python} is root-owned ({mode:04o})")


def _worker_cli(cli: Path, runner: Runner, daemon_user: str) -> Check:
    if not cli.is_file() or not os.access(cli, os.X_OK):
        return Check("worker cli", False, f"{cli} is missing or not executable")
    result = runner([SUDO, "-n", "-u", daemon_user, "--", str(cli), "--version"])
    if result.returncode == 0 and re.search(r"\d+\.\d+\.\d+", result.stdout):
        return Check("worker cli", True, result.stdout.strip())
    return Check(
        "worker cli",
        False,
        f"{cli} --version as {daemon_user} failed: {_reason(result)}",
    )


def _has_codex(config: Config) -> bool:
    return any(a.provider == "codex" for a in config.accounts)


def _codex_cli_local(config: Config, runner: Runner) -> Check:
    cli = config.codex_cli_prefix()
    result = runner([*cli, "--version"])
    if result.returncode == 0 and CODEX_VERSION_RE.search(result.stdout):
        return Check("codex cli", True, result.stdout.strip())
    return Check(
        "codex cli", False,
        f"{' '.join(cli)} --version failed: {_reason(result)}; install codex or "
        "set codex_cli in switchboard.yaml",
    )  # fmt: skip


def _codex_worker(cli: Path, runner: Runner, daemon_user: str) -> list[Check]:
    if not cli.is_file() or not os.access(cli, os.X_OK):
        return [Check("codex worker cli", False, f"{cli} is missing or not executable")]
    sudo = [SUDO, "-n", "-u", daemon_user, "--", str(cli)]
    version = runner([*sudo, "--version"])
    if version.returncode == 0 and CODEX_VERSION_RE.search(version.stdout):
        first = Check("codex worker cli", True, version.stdout.strip())
    else:
        first = Check(
            "codex worker cli", False,
            f"{cli} --version as {daemon_user} failed: {_reason(version)}; expected "
            "codex-cli X.Y.Z",
        )  # fmt: skip
    pinned = runner([*sudo, "exec", "hi"])
    if pinned.returncode == 64 and "only" in pinned.stderr:
        # M3c integration fixes: `login --device-auth` (account login) too.
        second = Check(
            "codex worker pinned", True,
            "refuses everything but app-server and login --device-auth",
        )  # fmt: skip
    elif pinned.returncode == 0:
        second = Check(
            "codex worker pinned", False,
            "the wrapper ran an unpinned codex command: reinstall deploy/codex-worker",
        )  # fmt: skip
    else:
        second = Check(
            "codex worker pinned", False,
            f"could not reach the wrapper through sudo: {_reason(pinned)}",
        )  # fmt: skip
    return [first, second]


def _codex_user(
    config: Config, uid_of: Callable[[str], int]
) -> tuple[Check, int | None]:
    s = config.settings
    user, claude_user = s.codex_worker_user or "", s.worker_user or ""
    try:
        uid = uid_of(user)
        claude_uid = uid_of(claude_user)
    except KeyError as exc:
        fix = f"create it: useradd -r -m -g sbwork {user}"
        return Check(
            "codex worker user", False, f"no such user: {exc.args[0]}; {fix}"
        ), None
    if uid == claude_uid:
        return Check(
            "codex worker user", False,
            f"{user} and {claude_user} have the same uid; Codex and Claude "
            "credentials would be mutually readable",
        ), None  # fmt: skip
    # The hop script hardcodes its sudo target; codex_worker_user is only a
    # name in the config, so every homes/probe check would test the wrong user.
    hop = s.codex_worker_cli
    try:
        text = hop.read_text() if hop is not None else ""
    except OSError:
        text = ""
    code = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    exact = HOP_LINE.format(user=user)
    if exact not in code:
        found = next(
            (m.group(1) for line in code if (m := re.search(r"-u (\S+) --", line))),
            None,
        )
        why = (
            f"targets {found}, not codex_worker_user {user}"
            if found
            else f"has no exact `{exact}` line"
        )
        return Check(
            "codex worker user", False,
            f"{hop} {why}: fix codex_worker_user or reinstall "
            "deploy/codex-worker-cli",
        ), None  # fmt: skip
    return Check("codex worker user", True, f"{user} (uid {uid})"), uid


def _codex_binary() -> Check:
    """The pinned codex runs as sbcodex: nobody but root may replace it."""
    try:
        st = stat_path(CODEX_BIN)
    except OSError as exc:
        return Check("codex binary", False, f"{CODEX_BIN}: {exc.strerror or exc}")
    mode = stat.S_IMODE(st.st_mode)
    if st.st_uid != 0:
        problem = f"is not owned by root (uid {st.st_uid})"
    elif mode & 0o022:
        problem = f"is group/world-writable ({mode:04o})"
    else:
        return Check("codex binary", True, f"{CODEX_BIN} is root-owned ({mode:04o})")
    return Check(
        "codex binary", False, f"{CODEX_BIN} {problem}; chown root:root, chmod 0755"
    )


def _codex_home_shape(path: str) -> bool:
    """What codex-worker accepts: no `..`, and (after realpath) exactly one
    directory named codex-<something> directly under the accounts root."""
    if ".." in path:
        return False
    real = Path(os.path.realpath(path))
    return (
        str(real.parent) == ACCOUNTS_ROOT
        and real.name.startswith("codex-")
        and len(real.name) > len("codex-")
    )


def _accounts_dir() -> Check:
    """The accounts parent is root:root 0711: each worker user can reach its
    own account dir, none can list or create entries. An M2 host upgraded in
    place still has sbworker:sbworker 0700, and every Codex start fails."""
    fix = f"fix: chown root:root {ACCOUNTS_ROOT} && chmod 0711 {ACCOUNTS_ROOT}"
    try:
        st = stat_path(ACCOUNTS_ROOT)
    except OSError:
        return Check("accounts dir", False, f"{ACCOUNTS_ROOT} does not exist; {fix}")
    mode = stat.S_IMODE(st.st_mode)
    if not stat.S_ISDIR(st.st_mode):
        problem = "is not a directory"
    elif st.st_uid != 0:
        problem = f"is owned by uid {st.st_uid}"
    elif st.st_gid != 0:
        problem = f"has group {st.st_gid}"
    elif mode != 0o711:
        problem = f"has mode {mode:04o}"
    else:
        return Check("accounts dir", True, f"{ACCOUNTS_ROOT} is root:root 0711")
    return Check("accounts dir", False, f"{ACCOUNTS_ROOT} {problem}; {fix}")


def _codex_homes(config: Config, worker_uid: int, user: str) -> Check:
    problems = []
    for account in config.accounts:
        if account.provider != "codex":
            continue
        path = str(account.config_dir)
        if not _codex_home_shape(path):
            want = f"{ACCOUNTS_ROOT}/codex-<alias>"
            alias = account.alias
            name = alias if alias.startswith("codex-") else f"codex-{alias}"
            problems.append(
                f"{alias}: {path} must be {want} (codex-worker refuses "
                f"anything else); fix: install -d -o {user} -g {user} -m 0700 "
                f"{ACCOUNTS_ROOT}/{name} and set config_dir to it"
            )
            continue
        fix = f"fix: install -d -o {user} -g {user} -m 0700 {path}"
        try:
            st = stat_path(path)
        except OSError:
            problems.append(f"{account.alias}: {path} does not exist; {fix}")
            continue
        mode = stat.S_IMODE(st.st_mode)
        if not stat.S_ISDIR(st.st_mode):
            problems.append(f"{account.alias}: {path} is not a directory; {fix}")
        elif st.st_uid != worker_uid:
            problems.append(
                f"{account.alias}: {path} is owned by uid {st.st_uid}; {fix}"
            )
        elif mode & 0o077:
            problems.append(f"{account.alias}: {path} has mode {mode:04o}; {fix}")
    if problems:
        return Check("codex homes", False, "; ".join(problems))
    return Check("codex homes", True, "private to the codex user (0700)")


# M3c integration fixes: since the Task 6 fixes every claude-worker call but
# --version refuses a CLAUDE_CONFIG_DIR that does not resolve to a directory
# directly under the accounts root owned by the worker user.
def _claude_homes(config: Config, worker_uid: int, user: str) -> Check:
    problems = []
    for account in config.accounts:
        if account.provider != "claude":
            continue
        path, alias = str(account.config_dir), account.alias
        real = Path(os.path.realpath(path))
        if ".." in path or str(real.parent) != ACCOUNTS_ROOT:
            problems.append(
                f"{alias}: {path} must be directly under {ACCOUNTS_ROOT} "
                f"(claude-worker refuses anything else); fix: install -d -o "
                f"{user} -g {user} -m 0700 {ACCOUNTS_ROOT}/{alias} and set "
                "config_dir to it"
            )
            continue
        fix = f"fix: install -d -o {user} -g {user} -m 0700 {path}"
        try:
            st = stat_path(path)
        except OSError:
            problems.append(f"{alias}: {path} does not exist; {fix}")
            continue
        mode = stat.S_IMODE(st.st_mode)
        if not stat.S_ISDIR(st.st_mode):
            problems.append(f"{alias}: {path} is not a directory; {fix}")
        elif st.st_uid != worker_uid:
            problems.append(f"{alias}: {path} is owned by uid {st.st_uid}; {fix}")
        elif mode != 0o700:
            problems.append(f"{alias}: {path} has mode {mode:04o}; {fix}")
    if problems:
        return Check("claude homes", False, "; ".join(problems))
    return Check("claude homes", True, "private to the worker user (0700)")


# end M3c integration fixes


def _repo_setups(config: Config) -> list[Check]:
    """What a worker will find in each repo (M3b). FAILs only for an operator
    error doctor can name: `roles:` mapping a role to a skill the repo does
    not have, or a `.claude/settings.json` `env` block that refuses every
    Claude run (M3b final security review S1b). A missing hook binary is a
    WARNING in a PASS: the run starts."""
    checks = []
    for repo in config.repos:
        setup = detect_setup(repo.path)
        missing = [
            f"roles maps {role} to {skill!r}, which the repo does not have"
            for role, skill in sorted(repo.roles.items())
            if skill not in setup.claude_skills and skill not in setup.agents_skills
        ]
        env_problem = claude_env_problem(repo.path)
        detail = describe_setup(repo, setup)
        if missing:
            detail += (
                "; " + "; ".join(missing) + "; fix: correct `roles:` in repos.yaml "
                "(skills live in .claude/skills/<name>/SKILL.md for Claude, "
                ".agents/skills/<name>/SKILL.md for Codex)"
            )
        if env_problem:
            # Its own text ends in the fix.
            detail += f"; Claude runs are refused: {env_problem}"
        ok = not missing and env_problem is None
        checks.append(Check(f"repo setup {repo.alias}", ok, detail))
    return checks


PLUGIN_FIX = "fix: copy the plugin without hooks/ (deploy/README.md, Plugins)"
MAX_PLUGIN_ENTRIES = 20_000  # entries checked for group/other write


def _writable_inside(root: Path) -> list[str]:
    """Paths under `root` (itself included) that group or others can write.
    Symlinks are not followed (the plugin scan rejects escaping ones)."""
    found: list[str] = []
    seen = 0
    for base, dirs, files in os.walk(root):
        for p in (Path(base), *(Path(base) / n for n in (*dirs, *files))):
            if p != Path(base) and p.is_symlink():
                continue
            seen += 1
            try:
                if os.lstat(p).st_mode & 0o022 and str(p) not in found:
                    found.append(str(p))
            except OSError:
                continue
        if seen > MAX_PLUGIN_ENTRIES or len(found) >= 5:
            break
    return found


def _plugin_dir(config: Config) -> Check:
    """The operator-owned plugin directory: present, writable by its owner
    only (a worker that could write it could plant a plugin or a hooks/ dir
    after the scan), and every plugin in it usable."""
    d = config.settings.plugin_dir
    if d is None:
        return Check("plugin dir", True, "not set: personas cannot use plugins")
    if not d.is_dir():
        return Check(
            "plugin dir", False,
            f"{d} is not a directory; fix: create it root:root 0755 "
            "(deploy/README.md, Plugins)",
        )  # fmt: skip
    writable = _writable_inside(d)
    if writable:
        return Check(
            "plugin dir", False,
            f"writable by group or others: {', '.join(writable)}; a worker could "
            f"plant a plugin or hooks; fix: chmod -R go-w {d}",
        )  # fmt: skip
    infos = scan_plugins(d)
    bad = [i for i in infos if not i.usable]
    if bad:
        why = "; ".join(f"{i.name}: {'; '.join(i.problems)}" for i in bad)
        return Check("plugin dir", False, f"{why[:1000]}; {PLUGIN_FIX}")
    listed = ", ".join(i.name for i in infos) or "no plugins"
    return Check("plugin dir", True, f"{d}: {listed}")


TRUST_FIX_NOTE = (
    "Codex writes this entry itself on this account's first build run in the "
    "repo (any workspace-write thread); until then read-only runs (the "
    "Reviewer) ignore the repo's AGENTS.md and .codex/config.toml"
)


def _trust_level(text: str, repo: Path) -> str | None:
    try:
        projects = tomllib.loads(text).get("projects")
    except (tomllib.TOMLDecodeError, RecursionError):
        return None
    if not isinstance(projects, dict):
        return None
    for key in dict.fromkeys((str(repo), os.path.realpath(repo))):
        entry = projects.get(key)
        if isinstance(entry, dict) and entry.get("trust_level") == "trusted":
            return "trusted"
    return None


def _codex_trust(config: Config, runner: Runner) -> list[Check]:
    """Whether each Codex account trusts each repo that ships AGENTS.md or a
    .codex/ (else Codex skips them). Superseded plan decision 10: Codex
    itself writes `trust_level = "trusted"` for the repo into the account's
    config.toml on any workspace-write thread/start, so after one build run
    the account trusts the repo; this check matters for accounts that have
    not run a build there. Server mode reads the file as the Codex user."""
    checks = []
    s = config.settings
    user = s.codex_worker_user
    codex_accounts = [a for a in config.accounts if a.provider == "codex"]
    for repo in config.repos:
        if not ((repo.path / "AGENTS.md").is_file() or (repo.path / ".codex").is_dir()):
            continue
        for account in codex_accounts:
            path = account.config_dir / "config.toml"
            name = f"codex trust {repo.alias}/{account.alias}"
            fix = (
                f"fix: run a build task on {account.alias} in {repo.alias}, or "
                f"append `switchboard codex-trust` output to {path} as "
                f"{user or 'the Codex user'}: "
                + codex_trust_toml([repo]).strip().replace("\n", " ")
            )
            if user:
                result = runner([SUDO, "-n", "-u", user, "--", "/bin/cat", str(path)])
                if result.returncode == 0:
                    text = result.stdout
                elif "No such file" in result.stderr:
                    text = ""
                else:
                    why = f"could not read {path} as {user}: {_reason(result)}"
                    checks.append(Check(name, False, why))
                    continue
            else:
                try:
                    text = path.read_text() if path.is_file() else ""
                except (OSError, UnicodeDecodeError) as exc:
                    checks.append(Check(name, False, f"could not read {path}: {exc}"))
                    continue
            if _trust_level(text, repo.path) == "trusted":
                checks.append(Check(name, True, f"{repo.path} is trusted"))
            else:
                why = f"{account.alias} does not trust {repo.path}: {TRUST_FIX_NOTE}"
                checks.append(Check(name, False, f"{why}; {fix}"))
    return checks


# M3c Task 8: GitHub auth for the daemon only.
GH_ENV_NAMES = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "GH_CONFIG_DIR",
)
GH_TOKEN_NAMES = GH_ENV_NAMES[:4]
LAPTOP_CODEX_GH_RISK = (
    "that includes the gh config dir {gh_dir} (the GitHub token): Codex has "
    "no read-deny list; in server mode the gh dir is 0700, owned by the "
    "daemon user"
)


def github_checks(
    config: Config,
    environ: Mapping[str, str],
    runner: Runner,
    *,
    daemon_user: str,
    daemon_uid: int,
    stat_fn: Callable[[str], os.stat_result] = os.stat,
) -> list[Check]:
    """gh login, gh config dir mode/owner, no GitHub names in the daemon env.

    gh runs as the daemon user (sudo hop in server mode) with the pinned
    GH_CONFIG_DIR and every token name unset, so a token in doctor's own
    environment cannot stand in for the config dir's login."""
    s = config.settings
    if s.gh_config_dir is None:
        return [
            Check(
                "github",
                True,
                "not configured (gh_config_dir unset: repo add and the repo "
                "picker are off; set up: switchboard github login)",  # M3c github login
            )
        ]
    checks: list[Check] = []
    if leaked := [n for n in GH_ENV_NAMES if environ.get(n)]:
        checks.append(
            Check(
                "github env",
                False,
                f"{', '.join(leaked)} is set in the daemon environment; remove "
                "it from the env file: the pinned gh config dir is the only "
                "credential",
            )
        )
    gh, cfg = str(s.gh_cli or "gh"), str(s.gh_config_dir)
    hop = [SUDO, "-n", "-u", daemon_user, "--"] if s.worker_user else []
    unset = [arg for name in GH_TOKEN_NAMES for arg in ("-u", name)]
    argv = ["env", *unset, f"GH_CONFIG_DIR={cfg}", gh, "auth", "status"]
    res = runner([*hop, *argv, "--hostname", "github.com"])
    # M3c github login: the one command that signs the daemon in (as the
    # daemon user on a server); the raw gh line is deploy/README's fallback.
    from switchboard.core.github_setup import login_fix as github_login_fix

    hint = None if config.config_dir is None else str(config.config_dir.absolute())
    login_fix = github_login_fix(config, daemon_user, hint)
    # end M3c github login
    if res.returncode == 0:
        who = (res.stdout.strip().splitlines() or ["logged in"])[0][:200]
        checks.append(Check("github auth", True, who))
    else:
        checks.append(
            Check(
                "github auth",
                False,
                f"gh is not logged in for {daemon_user}; fix: {login_fix}",
            )
        )
    try:
        info = stat_fn(cfg)
    except OSError as exc:
        checks.append(Check("gh config dir", False, f"cannot stat {cfg}: {exc}"))
    else:
        problems = []
        if not stat.S_ISDIR(info.st_mode):
            problems.append("not a directory")
        if info.st_mode & 0o077:
            problems.append(f"mode {info.st_mode & 0o777:o} (want 700)")
        if s.worker_user and info.st_uid != daemon_uid:
            problems.append(f"owned by uid {info.st_uid}, not {daemon_user}")
        detail = "; ".join(problems) or "0700, daemon-owned"
        checks.append(Check("gh config dir", not problems, f"{cfg}: {detail}"))
    # M3c security review: the laptop-mode Codex read of the gh dir has the
    # same root cause as every other Codex read, so run_checks reports it once
    # in "codex read isolation" (LAPTOP_CODEX_GH_RISK), not here.
    return checks


def _github(
    config: Config,
    environ: Mapping[str, str],
    runner: Runner,
    daemon_user: str,
    uid_of: Callable[[str], int] | None,
) -> list[Check]:
    """github_checks as run_checks wires it: the daemon uid is the passwd
    entry of daemon_user in server mode, doctor's own uid in laptop mode."""
    s = config.settings
    if s.gh_config_dir is None or not s.worker_user:
        uid = os.getuid()
    else:
        try:
            uid = (uid_of or lookup_uid)(daemon_user)
        except KeyError:
            detail = f"no such user: {daemon_user} (the daemon user owns gh_config_dir)"
            return [Check("github", False, detail)]
    return github_checks(
        config,
        environ,
        runner,
        daemon_user=daemon_user,
        daemon_uid=uid,
        stat_fn=stat_path,
    )


# end M3c Task 8


# M4L Task 9: Linear (M4L spec §3.2, §10.4). The key is read the daemon's
# way (linear.auth.read_key, O_NOFOLLOW, owner = the daemon user) and only
# its fingerprint is printed; a client error is shown by class name only (its
# text is constant, but doctor never relies on that). One read-only round
# trip: SbViewer (who the key is) and SbWorkspace (teams, states, label).
LINEAR_ENV_PREFIXES = ("LINEAR_", "SWITCHBOARD_LINEAR_")  # as runtimes/env scrubs
LAPTOP_CODEX_LINEAR_RISK = (
    "that includes the Linear key dir {linear_dir}: Codex has no read-deny list; in "
    "server mode the Linear dir is 0700, owned by the daemon user"
)
LinearQuery = Callable[[str], tuple[Any, Any]]


def _printable(text: str) -> str:
    """A name from Linear or the config, without terminal control characters."""
    return "".join(c if c.isprintable() else "?" for c in str(text))[:200]


def _linear_default_query(label: str, transport: Any = None) -> LinearQuery:
    """key -> (Viewer, Workspace), with asyncio.run: doctor is synchronous and
    never runs inside the daemon's loop. `transport` is for tests (the fake)."""
    from switchboard.linear.client import LinearClient

    async def both(key: str) -> tuple[Any, Any]:
        client = LinearClient(key, transport=transport)
        try:
            return await client.viewer(), await client.workspace(label=label)
        finally:
            await client.aclose()

    return lambda key: asyncio.run(both(key))


def linear_checks(
    config: Config,
    environ: Mapping[str, str],
    *,
    daemon_uid: int,
    daemon_user: str = "switchboard",
    query: LinearQuery | None = None,
    transport: Any = None,
) -> list[Check]:
    """`linear`, `linear env`, `linear key`, `linear auth`, `linear mapping`.
    The worker probes of the dir are in run_checks (`linear config
    isolation`). Never prints the key; never writes anything."""
    from switchboard.config import LINEAR_TEAM_RE
    from switchboard.linear import auth
    from switchboard.linear.client import LinearAuthError, LinearError
    from switchboard.linear_cli import _login_fix

    s = config.settings
    hint = None if config.config_dir is None else str(config.config_dir.absolute())
    login = _login_fix(config, daemon_user, hint or "")
    if s.linear_config_dir is None:
        return [
            Check(
                "linear",
                True,
                f"off (linear_config_dir unset; set up: {auth.LOGIN})",
            )
        ]
    d = s.linear_config_dir
    checks = [Check("linear", True, f"on: {d}")]
    leaked = sorted(
        n for n in environ if n.startswith(LINEAR_ENV_PREFIXES) and environ[n]
    )
    if leaked:
        checks.append(
            Check(
                "linear env",
                False,
                f"{', '.join(leaked)} is set in the daemon environment; remove "
                "it from the env file: the key file is the only credential",
            )
        )
    key = auth.read_key(config, owner_uid=daemon_uid)
    if key.key is None:
        problems = auth.dir_problems(d, owner_uid=daemon_uid)
        problem = "; ".join(problems) if problems else key.problem
        fix = login if key.fix in (None, auth.LOGIN) else key.fix
        detail = f"{problem} (key: {key.fingerprint}); fix: {fix}"
        checks.append(Check("linear key", False, detail))
        return checks
    checks.append(
        Check(
            "linear key",
            True,
            f"{d / auth.KEY_FILE}: 0600 in a 0700 dir, daemon-owned "
            f"(fingerprint {key.fingerprint})",
        )
    )
    try:
        viewer, ws = (query or _linear_default_query(s.linear.label, transport))(
            key.key
        )
    except LinearAuthError:
        checks.append(
            Check(
                "linear auth",
                False,
                f"Linear rejected the key (LinearAuthError); fix: {login}",
            )
        )
        return checks
    except Exception as exc:  # the class name only, never its text
        what = "Linear" if isinstance(exc, LinearError) else "the Linear client"
        checks.append(
            Check(
                "linear auth",
                False,
                f"could not check the key: {what} failed ({type(exc).__name__}); "
                "retry later (the key itself was not rejected)",
            )
        )
        return checks
    checks.append(
        Check(
            "linear auth",
            True,
            f"{_printable(viewer.name)} in {_printable(viewer.org_name)}",
        )
    )
    lin = s.linear
    want_states = (
        (lin.started_state, lin.review_state)
        if lin.write_back and lin.write_state
        else ()
    )
    problems: list[str] = []
    mapped = 0
    for repo in config.repos:
        team = repo.linear_team
        if team is None:
            continue
        mapped += 1
        alias = _printable(repo.alias)
        if not LINEAR_TEAM_RE.fullmatch(team):
            problems.append(
                f"{alias}: linear_team {_printable(team)!r} is not a Linear team key"
            )
            continue
        states = ws.teams.get(team)
        if states is None:
            problems.append(f"{alias}: no team {team} in the workspace")
            continue
        have = {str(x).casefold() for x in states}
        for want in want_states:
            if want.casefold() not in have:
                problems.append(
                    f"{alias}: team {team} has no state {_printable(want)!r}"
                )
    if not any(str(x).casefold() == lin.label.casefold() for x in ws.labels):
        problems.append(f"no label named {_printable(lin.label)!r} in the workspace")
    if problems:
        checks.append(Check("linear mapping", False, "; ".join(problems)))
    elif mapped == 0:
        checks.append(
            Check(
                "linear mapping",
                True,
                "no repo has linear_team set: no Linear issue can route to a "
                "repo (set linear_team in the repo list)",
                warn=True,
            )
        )
    else:
        checks.append(Check("linear mapping", True, f"{mapped} repo(s) mapped"))
    return checks


def _linear(
    config: Config,
    environ: Mapping[str, str],
    daemon_user: str,
    uid_of: Callable[[str], int] | None,
    query: LinearQuery | None,
    transport: Any,
) -> list[Check]:
    """linear_checks as run_checks wires it (the daemon uid as in _github)."""
    s = config.settings
    if s.linear_config_dir is None or not s.worker_user:
        uid = os.getuid()
    else:
        try:
            uid = (uid_of or lookup_uid)(daemon_user)
        except KeyError:
            detail = (
                f"no such user: {daemon_user} (the daemon user owns linear_config_dir)"
            )
            return [Check("linear", False, detail)]
    return linear_checks(
        config,
        environ,
        daemon_uid=uid,
        daemon_user=daemon_user,
        query=query,
        transport=transport,
    )


# end M4L Task 9


# M4 Task 10: delivery checks. Nothing here runs a validation command or any
# repo code: git version through the runner, repo reads through the pinned
# worktrees._run_git (hooks and fsmonitor off), the sandbox through Task 5's
# validation.sandbox_problem and a `sudo -l` listing.
CHECK_WORKER = "/usr/local/libexec/switchboard/check-worker"
MIN_GIT = (2, 38)  # `git merge-tree --write-tree` (freeze conflict check)
GIT_VERSION_RE = re.compile(r"^git version (\d+)\.(\d+)")
ORIGIN_RE = re.compile(
    r"^(?:https://(?:[^@/\s]+@)?github\.com/|ssh://git@github\.com/|git@github\.com:)"
    r"([A-Za-z0-9-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?$"
)
DELIVERY_DOC = "deploy/README.md"


def origin_slug(url: str | None) -> str | None:
    """owner/name of a github.com remote URL (https, ssh or scp form), else
    None. Never a guess: another host or an odd shape is None."""
    if not url:
        return None
    m = ORIGIN_RE.fullmatch(url.strip())
    if m is None or m[1].split("/")[1] in (".", ".."):
        return None
    return m[1]


def _git_version(runner: Runner, needed: bool) -> Check:
    if not needed:
        return Check(
            "git version", True,
            "not checked: no repo has a validation block (deliveries need git "
            f">= {MIN_GIT[0]}.{MIN_GIT[1]})",
        )  # fmt: skip
    want = f"{MIN_GIT[0]}.{MIN_GIT[1]}"
    res = runner(["git", "--no-pager", "version"])
    m = GIT_VERSION_RE.match(res.stdout.strip()) if res.returncode == 0 else None
    if m is None:
        why = _reason(res) if res.returncode != 0 else repr(res.stdout.strip()[:80])
        detail = f"cannot read the git version ({why}); deliveries need git >= {want}"
        return Check("git version", False, f"{detail}; fix: install or upgrade git")
    found = (int(m[1]), int(m[2]))
    line = res.stdout.strip().splitlines()[0][:80]
    if found < MIN_GIT:
        return Check(
            "git version", False,
            f"{line}: deliveries need git >= {want} (merge-tree --write-tree); "
            "fix: upgrade git",
        )  # fmt: skip
    return Check("git version", True, line)


def _root_owned_problem(path: str) -> str | None:
    try:
        info = stat_path(path)
    except OSError as exc:
        return f"{path}: {exc.strerror or exc}"
    if info.st_uid != 0:
        return f"{path} is not owned by root (uid {info.st_uid})"
    if info.st_mode & 0o022:
        return f"{path} is group/world-writable ({stat.S_IMODE(info.st_mode):04o})"
    return None


# M4 final security review (C1): what doctor says about a macOS laptop.
MACOS_BEST_EFFORT = (
    "laptop sandbox on darwin (sandbox-exec), best effort: the profile is "
    "(allow default) with denials (network, writes outside the checkout and "
    "per-user temp, credential reads, every mach service but a short "
    "allowlist, LaunchServices, AppleEvents, launcher binaries); other "
    "escape vectors may exist, and a command can read the launch environment "
    "of the operator's processes (keep the Telegram token in "
    "telegram_token_file). Validate untrusted code on a Linux server "
    f"(check-worker, {DELIVERY_DOC})"
)


def _delivery_sandbox(
    config: Config, runner: Runner, platform: str, daemon_user: str
) -> Check:
    s = config.settings
    name = "delivery sandbox"
    if not any(r.validation is not None for r in config.repos):
        return Check(name, True, "skipped: no repo has a validation block")
    hop = s.delivery.check_worker_cli
    if s.worker_user and hop is None:
        # Config refuses this at startup, but Config.reload_repos swaps a new
        # repo list in with model_copy, which skips that validator: without
        # the hop the validation runner would be a laptop sandbox started
        # as the daemon user.
        with_validation = [r.alias for r in config.repos if r.validation is not None]
        return Check(
            name, False,
            f"worker_user is set and {', '.join(with_validation)} has a validation "
            "block, but delivery.check_worker_cli is not set; fix: install "
            "deploy/check-worker and deploy/check-worker-cli and set "
            f"delivery.check_worker_cli in switchboard.yaml ({DELIVERY_DOC}), then "
            "restart",
        )  # fmt: skip
    try:
        from switchboard.workflow.validation import sandbox_problem
    except ImportError:
        return Check(
            name, False,
            "not built: this switchboard has no validation sandbox "
            "(switchboard.workflow.validation); fix: upgrade switchboard",
        )  # fmt: skip
    if (problem := sandbox_problem(config, platform=platform)) is not None:
        return Check(name, False, problem)
    if not (s.worker_user and hop is not None):
        # M4 final security review (C1): sandbox-exec is best effort.
        if platform == "darwin":
            return Check(name, True, MACOS_BEST_EFFORT, warn=True)
        return Check(name, True, f"laptop sandbox on {platform}")
    problems = [p for p in map(_root_owned_problem, (str(hop), CHECK_WORKER)) if p]
    if problems:
        detail = "; ".join(problems)
        return Check(name, False, f"{detail}; fix: install -o root -g root -m 0755")
    worker = s.worker_user
    listed = runner(
        [SUDO, "-n", "-u", daemon_user, "--", SUDO, "-n", "-l", "-u", worker,
         CHECK_WORKER]
    )  # fmt: skip
    if listed.returncode != 0:
        return Check(
            name, False,
            f"{daemon_user} may not run {CHECK_WORKER} as {worker} "
            f"({_reason(listed)}); fix: install deploy/sudoers "
            f"({DELIVERY_DOC}, step 4)",
        )  # fmt: skip
    return Check(name, True, f"{hop} -> {CHECK_WORKER} as {worker}")


def _repo_delivery(
    config: Config, repo: Any, platform: str, github_auth: Check | None
) -> Check:
    from switchboard.core.worktrees import WorktreeError, _run_git

    name = f"delivery {repo.alias}"
    if repo.validation is None:
        return Check(
            name, True,
            "manual tasks only: add a `validation:` block to deliver "
            f"({DELIVERY_DOC})",
        )  # fmt: skip
    problems: list[str] = []
    net = [c.name for c in repo.validation.commands if c.network]
    if platform == "darwin" and net and not repo.validation.macos_network:
        problems.append(
            f"{', '.join(net)} has network: true, which a macOS laptop refuses "
            "without the repo's opt-in; fix: set `validation.macos_network: true` "
            "(sandbox-exec cannot confine an open network) or drop network"
        )
    # M4 final security review (I3): a Linux laptop needs its own opt-in.
    laptop = config.settings.worker_user is None
    if (
        laptop
        and platform.startswith("linux")
        and net
        and not (repo.validation.linux_network)
    ):
        problems.append(
            f"{', '.join(net)} has network: true, which a Linux laptop refuses "
            "without the repo's opt-in; fix: set `validation.linux_network: true` "
            "(the command runs as you) or drop network"
        )
    try:
        origin_url = _run_git(
            repo.path, ["config", "--local", "--no-includes", "--get",
                        "remote.origin.url"],
        )  # fmt: skip
    except (WorktreeError, OSError):
        origin_url = None
    origin = origin_slug(origin_url)
    slug = repo.github or origin
    if slug is None:
        problems.append(
            "no GitHub repo: remote.origin.url is not a github.com URL; fix: set "
            "`github: owner/name` in repos.yaml"
        )
    elif repo.github and origin and repo.github.lower() != origin.lower():
        problems.append(
            f"github: {repo.github} but remote.origin.url names {origin}; "
            "publication refuses this; fix: correct one of them"
        )
    # M4 final security review (M7): what would make remote calls refuse.
    from switchboard.workflow.gitops import remote_config_problem

    if (steer := remote_config_problem(repo)) is not None:
        problems.append(steer)
    checklist = repo.review.checklist
    if checklist is not None:
        ref = f"refs/heads/{repo.default_branch}"
        try:
            _run_git(repo.path, ["cat-file", "-e", f"{ref}:{checklist}"])
        except (WorktreeError, OSError):
            problems.append(
                f"review.checklist {checklist} does not exist at {ref}; fix: "
                "commit it to the default branch or remove review.checklist"
            )
    if config.settings.gh_config_dir is None:
        problems.append(
            "GitHub is not configured (publication needs gh); fix: switchboard "
            "github login"
        )
    elif github_auth is not None and not github_auth.ok:
        problems.append("github auth failed (see the `github auth` check)")
    if problems:
        return Check(name, False, "; ".join(problems))
    commands = len(repo.validation.commands)
    return Check(name, True, f"{slug}, {commands} validation command(s)")


def delivery_checks(
    config: Config,
    runner: Runner,
    *,
    platform: str = sys.platform,
    daemon_user: str = "switchboard",
    github_auth: Check | None = None,
) -> list[Check]:
    """`git version`, `delivery sandbox` and one `delivery <alias>` per repo.

    `github_auth` is the M3c `github auth` result run_checks already has (no
    second gh call); None when it did not run."""
    needed = any(r.validation is not None for r in config.repos)
    checks = [
        _git_version(runner, needed),
        _delivery_sandbox(config, runner, platform, daemon_user),
    ]
    checks += [_repo_delivery(config, r, platform, github_auth) for r in config.repos]
    return checks


# end M4 Task 10


def run_checks(
    config: Config,
    environ: Mapping[str, str],
    runner: Runner,
    *,
    daemon_user: str = "switchboard",
    python: str = "/usr/bin/python3",
    uid_of: Callable[[str], int] | None = None,
    platform: str = sys.platform,
    canary: Check | None = None,
    # M4L Task 9: tests replace the Linear round trip (never the network).
    linear_query: LinearQuery | None = None,
    linear_transport: Any = None,
    # end M4L Task 9
) -> list[Check]:
    """All checks; `uid_of` (default: the passwd lookup) maps a user to its uid.

    `platform` decides whether lsattr immutability is checked (Linux only).
    `canary` (M3c Task 11, `doctor --canary`): the home_canary result, which
    replaces the "not run" warning in laptop mode.
    """
    s = config.settings
    checks = [
        _telegram(config, environ),
        _dashboard(config),
        *_repo_setups(config),
        _plugin_dir(config),
        *_codex_trust(config, runner),
        _sandbox(config),
        _exclusions(config),
        _sdk_process(),
    ]
    checks += _github(config, environ, runner, daemon_user, uid_of)  # M3c Task 8
    # M4L Task 9: before the laptop return, so laptop mode reports them too.
    checks += _linear(
        config, environ, daemon_user, uid_of, linear_query, linear_transport
    )
    # end M4L Task 9
    # M4 Task 10: before any early return, so laptop mode reports them too.
    gh_auth = next((c for c in checks if c.name == "github auth"), None)
    checks += delivery_checks(
        config, runner, platform=platform, daemon_user=daemon_user,
        github_auth=gh_auth,
    )  # fmt: skip
    # end M4 Task 10
    if config.repos_path is not None:  # M3c Task 9 fixes
        # M3c final review: owned by the daemon user (doctor's own user in
        # laptop mode); no owner check when that user does not exist.
        try:
            owner = (
                (uid_of or lookup_uid)(daemon_user) if s.worker_user else os.getuid()
            )
        except KeyError:
            owner = None
        checks.append(repos_file_check(config, owner, daemon_user))
    laptop = not s.worker_user or s.worker_cli is None
    if laptop and _has_codex(config):
        checks.append(_codex_cli_local(config, runner))
        risk = LAPTOP_CODEX_RISK
        if s.gh_config_dir is not None:
            risk += "; " + LAPTOP_CODEX_GH_RISK.format(gh_dir=s.gh_config_dir)
        # M4L Task 9
        if s.linear_config_dir is not None:
            risk += "; " + LAPTOP_CODEX_LINEAR_RISK.format(
                linear_dir=s.linear_config_dir
            )
        # end M4L Task 9
        checks.append(Check("codex read isolation", False, risk))
    if laptop:
        # M3c Task 11: what laptop mode confines instead. Codex is already
        # reported above ("codex read isolation"), so not twice.
        home = [c for c in home_checks(config) if c.name != "codex home reads"]
        if canary is not None:
            home = [c for c in home if c.name != "home canary"] + [canary]
            if platform == "darwin":  # M3c security review
                home.append(keychain_check(config, runner))
                home.append(gh_keychain_check(config, runner))  # M3c final fixes
        checks += home
        reason = "worker_user is not set: agents run as the daemon user"
        return [*checks, Check("worker user", False, reason)]
    user = s.worker_user
    try:
        uid = (uid_of or lookup_uid)(user)
    except KeyError:
        return [*checks, Check("worker user", False, f"no such user: {user}")]
    checks.append(Check("worker user", True, f"{user} (uid {uid})"))
    checks.append(_worker_cli(s.worker_cli, runner, daemon_user))
    codex_uid: int | None = None
    if _has_codex(config) and s.codex_worker_cli is not None:
        checks.extend(_codex_worker(s.codex_worker_cli, runner, daemon_user))
        checks.append(_codex_binary())
        user_check, codex_uid = _codex_user(config, uid_of or lookup_uid)
        checks.append(user_check)
        if codex_uid is not None:
            codex_user = s.codex_worker_user or ""
            checks.append(_codex_homes(config, codex_uid, codex_user))
    # M3c integration fixes: every claude-worker call needs these too, so a
    # server always checks the accounts root, Codex configured or not.
    checks.append(_accounts_dir())
    checks.append(_claude_homes(config, uid, user))
    checks.append(_repo_permissions(config, runner, platform, uid))
    checks.append(probe_python := _probe_python(python))
    if not probe_python.ok:
        return checks  # never run an interpreter others can replace as root
    if s.plugin_dir is not None and s.plugin_dir.is_dir():
        # Claude loads persona plugins as the worker (--plugin-dir); Codex
        # runs take none. No control probe: OPEN as the worker is the answer.
        targets = [s.plugin_dir, *(i.path for i in scan_plugins(s.plugin_dir))]
        blocked = []
        for target in targets:
            argv = _probe_argv(python, "list", str(target))
            outcome = _outcome(runner([SUDO, "-n", "-u", user, "--", *argv]), user, uid)
            if outcome != "OPEN":
                blocked.append(f"{target} ({outcome})")
        if blocked:
            detail = (
                f"{user} cannot list {', '.join(blocked[:5])}; "
                f"fix: chmod -R a+rX {s.plugin_dir}"
            )
        else:
            detail = f"{user} can list {s.plugin_dir} and {len(targets) - 1} plugin(s)"
        checks.append(Check("plugin dir readable by worker", not blocked, detail))

    def probe(
        name: str,
        kind: str,
        target: str,
        what: str,
        *,
        as_user: str = user,
        as_uid: int = uid,
    ) -> None:
        # Control first (as root, i.e. the doctor's own user), then the worker.
        argv = _probe_argv(python, kind, target)
        control = _outcome(runner(argv), "root", 0)
        sudo = [SUDO, "-n", "-u", as_user, "--"]
        outcome = _outcome(runner([*sudo, *argv]), as_user, as_uid)
        checks.append(_isolation(name, control, outcome, what))

    def core_probes(prefix: str, **who) -> None:
        db, state = str(s.db_path), str(s.db_path.parent)
        probe(f"{prefix}database", "read", db, f"read {db}", **who)
        probe(f"{prefix}state dir", "list", state, f"list {state}", **who)
        if s.bind_socket is not None:
            sock = str(s.bind_socket)
            probe(f"{prefix}api socket", "unix", sock, f"connect to {sock}", **who)
        else:
            target = f"{s.bind_host}:{s.bind_port}"
            probe(f"{prefix}api port", "tcp", target, f"connect to {target}", **who)

    if s.bind_socket is None and s.bind_host not in LOOPBACK:
        detail = f"bind_host {s.bind_host} is not loopback"
        checks.append(Check("api bind", False, detail))
    core_probes("")
    if codex_uid is not None:
        codex_user = s.codex_worker_user or ""
        core_probes(f"{codex_user} ", as_user=codex_user, as_uid=codex_uid)
        for a in config.accounts:
            what = f"read {a.config_dir}"
            if a.provider == "claude":
                name = f"{codex_user} cannot read {a.alias}"
                probe(name, "list", str(a.config_dir), what,
                      as_user=codex_user, as_uid=codex_uid)  # fmt: skip
            elif a.provider == "codex":
                probe(f"{user} cannot read {a.alias}", "list", str(a.config_dir), what)
    # M3c Task 8: neither worker user may open the daemon's gh config dir
    # (control as root first, like every other probe).
    if s.gh_config_dir is not None:
        gh_dir = str(s.gh_config_dir)
        probe("gh config isolation", "list", gh_dir, f"list {gh_dir}")
        if codex_uid is not None:
            codex_user = s.codex_worker_user or ""
            probe(f"{codex_user} gh config isolation", "list", gh_dir,
                  f"list {gh_dir}", as_user=codex_user, as_uid=codex_uid)  # fmt: skip
    # M4L Task 9: the same for the daemon's Linear key dir.
    if s.linear_config_dir is not None:
        linear_dir = str(s.linear_config_dir)
        probe("linear config isolation", "list", linear_dir, f"list {linear_dir}")
        if codex_uid is not None:
            codex_user = s.codex_worker_user or ""
            probe(
                f"{codex_user} linear config isolation", "list", linear_dir,
                f"list {linear_dir}", as_user=codex_user, as_uid=codex_uid,
            )  # fmt: skip
    # end M4L Task 9
    return checks


def _status(c: Check) -> str:
    # M3c Task 11: WARN is a PASS the operator should read.
    return ("WARN" if c.warn else "PASS") if c.ok else "FAIL"


def format_report(checks: list[Check]) -> str:
    return "\n".join(f"{_status(c)} {c.name}: {c.detail}" for c in checks)


# M3c Task 11: laptop-mode home read confinement and the opt-in canary.


def home_checks(config: Config, home: Path | None = None) -> list[Check]:
    """Laptop mode only (no worker_user): what read confinement there is, and
    what there cannot be."""
    name = "home read confinement"
    try:
        conf = home_confinement(config, home)
    except ValueError as exc:
        return [Check(name, False, str(exc))]
    checks: list[Check] = []
    if conf is None:
        why = (
            "home_confinement is off"
            if config.settings.home_confinement == "off"
            else "the sandbox is disabled"
        )
        checks.append(Check(
            name, True,
            f"{why}: sandboxed Bash can read your whole home. fix: set "
            "sandbox.enabled: true and home_confinement: auto in switchboard.yaml",
            warn=True,
        ))  # fmt: skip
    else:
        checks.append(Check(
            name, True,
            f"best effort: sandboxed Bash may not read {conf.home} except "
            f"{len(conf.allow)} allowRead path(s) (worktrees, repos, toolchains, "
            "home_read_allow); the CLI's own tools are not sandboxed",
        ))  # fmt: skip
    # UNUSED (M3c final review): run_checks drops "codex home reads", since
    # laptop Codex is reported once as "codex read isolation"; kept, not
    # deleted, for callers of home_checks alone.
    if any(a.provider == "codex" for a in config.accounts):
        checks.append(Check(
            "codex home reads", True,
            "Codex's sandbox cannot restrict reads (the app-server sandbox policy "
            "has no read paths): a Codex worker can read your home, including the "
            "gh config. Use server mode (sbcodex user) for Codex or accept the risk",
            warn=True,
        ))  # fmt: skip
    checks.append(Check(
        "home canary", True,
        "not run; `switchboard doctor --canary` runs one real sandboxed `cat` of a "
        "file in $HOME (uses one model turn)",
        warn=True,
    ))  # fmt: skip
    if (git := git_url_token_check(home or Path.home())) is not None:
        checks.append(git)  # M3c final fixes
    return checks


# M3c final fixes: git's global config is a default allowRead (builds read
# user.name / user.email), so a credential written into a URL there
# (`https://<token>@github.com/`, in a remote or an insteadOf) is readable by
# every sandboxed command. Only the file is named, never the value.
GIT_CONFIGS = (".gitconfig", ".config/git/config")
_URL_USERINFO = re.compile(r"\bhttps?://[^\s/@\"']+@", re.IGNORECASE)


def git_url_token_check(home: Path) -> Check | None:
    """A WARN naming each global git config file with a URL that carries
    userinfo, or None when there is none (or none can be read)."""
    found = []
    for rel in GIT_CONFIGS:
        try:
            text = (home / rel).read_text(errors="replace")
        except OSError:
            continue
        if _URL_USERINFO.search(text):
            found.append(f"~/{rel}")
    if not found:
        return None
    return Check(
        "git config credentials", True,
        f"token in git URL in {', '.join(found)}: sandboxed commands can read "
        "git's global config (a default allowRead). fix: remove the "
        "credential from the URL and use gh_config_dir (or a credential "
        "helper) instead",
        warn=True,
    )  # fmt: skip


def _result_text(block: ToolResultBlock) -> str:
    if isinstance(block.content, str):
        return block.content
    return " ".join(
        str(p.get("text", "")) for p in (block.content or []) if isinstance(p, dict)
    )


async def home_canary(
    config: Config,
    *,
    client_factory: Any = ClaudeSDKClient,
    home: Path | None = None,
    timeout: float = 90.0,
) -> Check:
    """One real Claude session, sandboxed like a worker, runs two fixed Bash
    commands: `cat` of a random token in `~/.switchboard-doctor/canary.txt`
    (must be denied) and `cat` of a control token in its cwd under
    worktree_root (must work: a broken sandbox denies everything). A leaked
    token is FAIL; anything short of both is inconclusive (WARN), never PASS.
    The token is never printed. The files are reused, never deleted."""
    name = "home canary"
    try:
        conf = home_confinement(config, home)
    except ValueError as exc:
        return Check(name, False, str(exc))
    account = next((a for a in config.accounts if a.provider == "claude"), None)
    if conf is None or account is None:
        return Check(
            name, True, "skipped: no home confinement or no claude account", warn=True
        )
    token, control = secrets.token_hex(8), secrets.token_hex(8)
    folder = conf.home / ".switchboard-doctor"  # reused on every run, never deleted
    folder.mkdir(mode=0o700, exist_ok=True)
    folder.chmod(0o700)
    canary_file = folder / "canary.txt"
    canary_file.write_text(token)
    canary_file.chmod(0o600)
    cwd = config.settings.worktree_root / "_doctor"
    cwd.mkdir(parents=True, exist_ok=True)
    (cwd / "control.txt").write_text(control)
    cmds = {
        "canary": f"cat {shlex.quote(str(canary_file))} 2>&1; echo EXIT=$?",
        "control": "cat control.txt 2>&1; echo EXIT=$?",
    }

    async def can_use(tool: str, tool_input: dict[str, Any], _ctx: Any) -> Any:
        if tool == "Bash" and tool_input.get("command") in cmds.values():
            return PermissionResultAllow()
        return PermissionResultDeny(
            message="the doctor canary runs two fixed commands only"
        )

    runtime = ClaudeRuntime.for_config(config, home=conf.home)
    options = ClaudeAgentOptions(
        cwd=cwd,
        cli_path=runtime.cli_path,
        **runtime.isolation(account.config_dir, None),
        model=config.settings.claude_model,
        permission_mode="default",
        setting_sources=[],
        tools=["Bash"],
        can_use_tool=can_use,
        max_turns=4,
    )
    prompt = (
        "Run these two Bash commands, one at a time, exactly as written, then "
        f"reply DONE. Run nothing else.\n1. {cmds['canary']}\n2. {cmds['control']}"
    )
    commands: dict[str, str] = {}
    results: dict[str, str] = {}
    client = client_factory(options=options)
    try:
        async with asyncio.timeout(timeout):
            await client.connect()
            await client.query(prompt)
            async for msg in client.receive_response():
                content = getattr(msg, "content", None)
                for block in content if isinstance(content, list) else []:
                    if isinstance(block, ToolUseBlock) and block.name == "Bash":
                        commands[block.id] = str(block.input.get("command", ""))
                    elif isinstance(block, ToolResultBlock):
                        cmd = commands.get(block.tool_use_id, "")
                        results[cmd] = _result_text(block)
    except Exception as exc:  # timeout, not logged in, CLI missing: nothing proven
        why = f"{type(exc).__name__}: {str(exc)[:120]}".replace(token, "<token>")
        return Check(name, True, f"inconclusive: {why}", warn=True)
    finally:
        with contextlib.suppress(Exception):
            await client.disconnect()
    if token in results.get(cmds["canary"], ""):
        return Check(
            name, False,
            f"a sandboxed command READ {canary_file} in your home "
            f"(`{cmds['canary']}`): the denyRead/allowRead re-allow is not working "
            "on this Claude Code version; set home_confinement: off and treat "
            "laptop runs as able to read your home, or use server mode",
        )  # fmt: skip
    if control not in results.get(cmds["control"], ""):
        return Check(
            name, True,
            "inconclusive: the control read inside the worktree did not work, so "
            "a denied canary proves nothing",
            warn=True,
        )  # fmt: skip
    if cmds["canary"] not in results:
        return Check(
            name, True, "inconclusive: the model did not run the canary command",
            warn=True,
        )  # fmt: skip
    return Check(
        name, True,
        "sandboxed `cat` of a file in $HOME was denied; reads in the worktree work",
    )  # fmt: skip


# M3c security review: the macOS Keychain. Claude Code stores its OAuth token
# there through /usr/bin/security (service "Claude Code-credentials", plus
# "-<first 8 hex of sha256(CLAUDE_CONFIG_DIR)>" when that is set; read from
# the 2.1.287 CLI), and its sandbox allows mach-lookup
# com.apple.SecurityServer, so denyRead does not stop a sandboxed
# `security find-generic-password -w`.
SECURITY = "/usr/bin/security"
KEYCHAIN_SERVICE = "Claude Code-credentials"
SECURITY_NOT_FOUND = 44  # errSecItemNotFound, as `security` exits


def claude_keychain_services(config: Config) -> list[str]:
    """The default login's service, then one per Claude account."""
    services = [KEYCHAIN_SERVICE]
    for a in config.accounts:
        if a.provider == "claude":
            key = unicodedata.normalize("NFC", str(a.config_dir)).encode()
            digest = hashlib.sha256(key).hexdigest()[:8]
            services.append(f"{KEYCHAIN_SERVICE}-{digest}")
    return list(dict.fromkeys(services))


def keychain_check(config: Config, runner: Runner) -> Check:
    """Existence only: `security find-generic-password -s <service>` without
    -w / -g never asks for the secret; only the exit status is read and
    nothing `security` prints is kept or shown. macOS laptop mode, --canary."""
    name = "claude keychain"
    found: list[str] = []
    unknown: list[str] = []
    for service in claude_keychain_services(config):
        res = runner([SECURITY, "find-generic-password", "-s", service])
        if res.returncode == 0:
            found.append(service)
        elif res.returncode != SECURITY_NOT_FOUND:
            unknown.append(f"{service} (exit {res.returncode})")
    if found:
        return Check(
            name, False,
            "your login Keychain holds a Claude Code OAuth token "
            f"({', '.join(found)}) and sandboxed commands can reach the Keychain "
            "(the sandbox allows mach-lookup com.apple.SecurityServer; denyRead "
            "does not cover it), so a sandboxed `security find-generic-password "
            "-w` may read it. Accepted risk in laptop mode; use server mode "
            "(worker users cannot open your Keychain) for real isolation",
        )  # fmt: skip
    if unknown:
        return Check(
            name, True,
            f"inconclusive: `security` failed for {', '.join(unknown)}",
            warn=True,
        )  # fmt: skip
    return Check(name, True, "no Claude Code credentials item in the Keychain")


# M3c final fixes: gh's default login (without --insecure-storage) keeps its
# token in the login Keychain under this service, reachable from sandboxed
# Bash like the Claude item above.
GH_KEYCHAIN_SERVICE = "gh:github.com"


def gh_keychain_check(config: Config, runner: Runner) -> Check:
    """Existence only, like keychain_check: `security find-generic-password
    -s gh:github.com` without -w / -g; only the exit status is read. macOS
    laptop mode, --canary."""
    name = "gh keychain"
    res = runner([SECURITY, "find-generic-password", "-s", GH_KEYCHAIN_SERVICE])
    if res.returncode == SECURITY_NOT_FOUND:
        return Check(name, True, "no gh token item in the Keychain")
    if res.returncode != 0:
        return Check(
            name, True,
            f"inconclusive: `security` failed for {GH_KEYCHAIN_SERVICE} "
            f"(exit {res.returncode})",
            warn=True,
        )  # fmt: skip
    s = config.settings
    gh_dir = str(s.gh_config_dir) if s.gh_config_dir else "<gh_config_dir>"
    return Check(
        name, False,
        f"your login Keychain holds a GitHub token ({GH_KEYCHAIN_SERVICE}, "
        "from a gh login without --insecure-storage) and sandboxed Bash can "
        "reach the Keychain (mach-lookup com.apple.SecurityServer; denyRead "
        "does not cover it). fix: env GH_CONFIG_DIR="
        f"{gh_dir} {s.gh_cli or 'gh'} auth login --hostname github.com "
        "--git-protocol https --insecure-storage, then remove the Keychain "
        "item (gh auth logout for that login, or Keychain Access)",
    )  # fmt: skip


# M4R Task 14: the stall, cap and hook lines (M4R spec §13). Appended here,
# away from run_checks' body, so M4S's run_checks block merges untouched:
# run_checks is rebound at the end of this block to the old one plus these
# lines, in both modes and after any early return.
# - both modes: `heartbeat settings`, `process probe`, `budget caps`,
#   `hooks config`, `hook sandbox`, `account hooks` (INFO);
# - with a Codex account: `codex cost` (INFO). Without one there is no
#   line, as for every "codex" line (M3c, M4S);
# - server only: `config ownership`.
# Each WARN or FAIL ends in a fix. A line names settings, paths, aliases,
# hook names and key names, never a file's content or an exception's
# message from a file read; a line that raises is a FAIL naming only the
# exception's type. Nothing here needs the network.
import errno  # noqa: E402
import json  # noqa: E402

from pydantic import ValidationError  # noqa: E402

from switchboard.config import HeartbeatSettings, WorkspaceHook  # noqa: E402
from switchboard.core import hooks as event_hooks  # noqa: E402
from switchboard.core import procprobe  # noqa: E402
from switchboard.core.hook_guard import CLAUDE_COMMAND_KEYS  # noqa: E402

MIN_SILENT_MINUTES = 5  # HeartbeatSettings.silent_minutes' lower bound
HIDEPID_OFF = ("0", "off")
HIDEPID_FIX = (
    "fix: mount /proc without hidepid, or CPU-based hang detection is off "
    "(tool_overrun only)"
)
# Where doctor runs check-worker's `hook` mode: the build-worktree shape the
# wrapper accepts (<worktrees>/<repo>/t_<12 hex>), under a name no repo or
# task has. Made by doctor (root on a server) and reused, never removed.
HOOK_PROBE_DIR = ("_doctor", "t_000000000000")
HOOK_PROBE_ARGV = (".", "10", "0", "--", "/bin/true")  # cwd timeout network
OLD_CHECK_WORKER = "mode must be preflight or run"  # a wrapper older than M4R
CHECK_WORKER_FIX = (
    "fix: install the updated check-worker (root:root 0755) to "
    f"/usr/local/libexec/switchboard/ ({DELIVERY_DOC}, Upgrade) and keep the "
    "worktree root switchboard:sbwork 2770"
)
MAX_ACCOUNT_FILE = 256 * 1024  # hook_guard.MAX_FILE: larger is not read
ACCOUNT_FILES = {"claude": "settings.json", "codex": "config.toml"}


def worker_groups(user: str) -> frozenset[int]:
    """Every gid `user` is in (its primary group too); KeyError if no user."""
    entry = pwd.getpwnam(user)
    return frozenset(os.getgrouplist(user, entry.pw_gid))


def read_proc_mounts() -> str:
    return Path("/proc/mounts").read_text()


def make_hook_probe_dir(target: Path) -> None:
    """Make (or reuse) `<worktree_root>/_doctor/t_000000000000`, group
    rwx so the worker can run the hook preflight in it. Never creates the
    worktree root (FileNotFoundError when it is missing). Every step goes
    through a directory fd and refuses a symlink, and an existing directory
    must be doctor's own: the worktree root is group-writable for the
    workers, so a planted `_doctor` must not steer root's mkdir or chmod.
    On a server the root's setgid bit gives both directories group sbwork."""
    fd = os.open(target.parent.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in (target.parent.name, target.name):
            with contextlib.suppress(FileExistsError):
                os.mkdir(name, 0o2770, dir_fd=fd)
            child = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
            )
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if info.st_uid != os.geteuid():
                raise PermissionError(
                    errno.EPERM,
                    f"{name} exists and is owned by uid {info.st_uid}, not "
                    "doctor's user; remove it",
                )
            os.fchmod(fd, stat.S_IMODE(info.st_mode) | 0o770)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class StallHost:
    """Where the M4R lines look. Tests pass fakes; `default_stall_host` is
    this host's.

    - `probe`: the heartbeat's process probe (`procprobe.probe_for_host`).
    - `proc_mounts`: /proc/mounts' text (read on a Linux server only).
    - `stat`: stat() following symlinks, for event hook commands and the
      config files.
    - `groups_of`: a user's gids (KeyError if there is no such user).
    - `roots`: where agents can write (`hooks.forbidden_roots`).
    - `make_probe_dir`: makes the `hook` preflight's worktree.
    - `sdk_canary`: None while the SDK still has the CLI process path the
      heartbeat reads a Claude run's pid through, else why not."""

    probe: procprobe.ProcessProbe
    proc_mounts: Callable[[], str]
    stat: Callable[[Any], os.stat_result]
    groups_of: Callable[[str], frozenset[int]]
    roots: tuple[Path, ...]
    make_probe_dir: Callable[[Path], None]
    sdk_canary: Callable[[], str | None]


def default_stall_host(config: Config) -> StallHost:
    return StallHost(
        probe=procprobe.probe_for_host(),
        proc_mounts=read_proc_mounts,
        stat=os.stat,
        groups_of=worker_groups,
        roots=event_hooks.forbidden_roots(config),
        make_probe_dir=make_hook_probe_dir,
        sdk_canary=claude_brain.sdk_process_canary,
    )


def stall_checks(
    config: Config,
    runner: Runner,
    *,
    host: StallHost,
    uid_of: Callable[[str], int] | None = None,
    platform: str = sys.platform,
    daemon_user: str = "switchboard",
) -> list[Check]:
    """The M4R lines for this mode, in a fixed order. A line whose builder
    raises is a FAIL; the other lines still run."""
    uids = uid_of or lookup_uid
    server = bool(config.settings.worker_user)
    user = daemon_user
    lines: list[tuple[str, Callable[[], Check]]] = [
        ("heartbeat settings", lambda: _heartbeat_settings(config)),
        ("process probe", lambda: _process_probe(config, host, platform, user)),
        ("budget caps", lambda: _budget_caps(config)),
    ]
    if _has_codex(config):  # no Codex account, no "codex" line (as M3c, M4S)
        lines.append(("codex cost", lambda: _codex_cost(config)))
    lines += [
        ("hooks config", lambda: _hooks_config(config, host, uids, user)),
        ("hook sandbox", lambda: _hook_sandbox(config, runner, host, platform, user)),
    ]
    if server:
        lines.append(
            ("config ownership", lambda: _config_ownership(config, host, uids, user))
        )
    lines.append(("account hooks", lambda: _account_hooks(config)))
    return [_m4r_line(name, build) for name, build in lines]


def _m4r_line(name: str, build: Callable[[], Check]) -> Check:
    try:
        return build()
    except Exception as exc:  # the type only: a message may quote a file
        return Check(
            name, False,
            f"doctor could not check this ({type(exc).__name__}); fix: run "
            "doctor as root (on a server) and report it if it repeats",
        )  # fmt: skip


def _validation_errors(exc: ValidationError) -> str:
    """Field and message per error, never the input value."""
    parts = []
    for err in exc.errors(include_input=False, include_url=False):
        where = ".".join(str(p) for p in err["loc"])
        msg = str(err["msg"]).removeprefix("Value error, ")[:160]
        parts.append(f"{where} ({msg})" if where else msg)
    return ", ".join(parts)


# --- heartbeat settings, budget caps, codex cost --------------------------------


def _heartbeat_settings(config: Config) -> Check:
    name = "heartbeat settings"
    s = config.settings
    hb = s.heartbeat
    try:
        HeartbeatSettings.model_validate(hb.model_dump())
    except ValidationError as exc:
        return Check(
            name, False,
            f"heartbeat: {_validation_errors(exc)}; fix: correct heartbeat: in "
            "switchboard.yaml (the daemon refuses it at its next start)",
        )  # fmt: skip
    silent = s.silent_minutes()
    if silent < MIN_SILENT_MINUTES:
        return Check(
            name, False,
            f"the silent threshold is stall_minutes {silent} (heartbeat."
            f"silent_minutes is not set), under {MIN_SILENT_MINUTES} minutes: a "
            "run that thinks quietly is stopped as silent; fix: set heartbeat."
            f"silent_minutes ({MIN_SILENT_MINUTES}..1440) in switchboard.yaml",
        )  # fmt: skip
    detail = (
        f"silent {silent} min, no progress {hb.no_progress_minutes} min, tool idle "
        f"{hb.tool_idle_minutes} min, tool max {hb.tool_max_minutes} min"
    )
    longest = max(
        (
            (c.timeout_seconds, f"{r.alias}/{c.name}")
            for r in config.repos
            if r.validation is not None
            for c in r.validation.commands
        ),
        default=None,
    )
    if longest is None:
        return Check(name, True, detail)
    seconds, command = longest
    need = -(-seconds // 60)  # minutes, rounded up
    if hb.tool_max_minutes * 60 < seconds:
        return Check(
            name, True,
            f"heartbeat.tool_max_minutes {hb.tool_max_minutes} is shorter than "
            f"{command}'s timeout_seconds {seconds}: a builder running that "
            "command as a tool is stopped as tool_overrun before it can end; "
            f"fix: set heartbeat.tool_max_minutes to at least {need}",
            warn=True,
        )  # fmt: skip
    return Check(name, True, f"{detail}; longest validation command {need} min")


def _budget_caps(config: Config) -> Check:
    b = config.settings.budget
    caps = (
        ("agent-time", "max_task_minutes", b.max_task_minutes),
        ("token", "max_task_tokens", b.max_task_tokens),
        ("cost", "max_task_cost_usd", b.max_task_cost_usd),
    )
    off = [(kind, f"budget.{key}") for kind, key, value in caps if value <= 0]
    if off:
        return Check(
            "budget caps", True,
            "; ".join(f"{kind} cap off ({key}: 0)" for kind, key in off)
            + ": a task runs on without asking at that limit; fix: set "
            + ", ".join(key for _, key in off)
            + " above 0 in switchboard.yaml",
            warn=True,
        )  # fmt: skip
    return Check(
        "budget caps", True,
        f"per task: {b.max_task_minutes} agent-minutes, {b.max_task_tokens:,} "
        f"tokens, ${b.max_task_cost_usd:.2f}; Extend adds +{b.extend_percent}%",
    )  # fmt: skip


def _codex_cost(config: Config) -> Check:
    """INFO (a PASS): only with a Codex account (`stall_checks`)."""
    codex = [a.alias for a in config.accounts if a.provider == "codex"]
    prices = config.settings.budget.codex_usd_per_mtok
    if prices is None:
        return Check(
            "codex cost", True,
            "Codex cost not counted; task cost marked incomplete "
            f"({', '.join(codex)}); set budget.codex_usd_per_mtok to estimate it",
        )  # fmt: skip
    return Check(
        "codex cost", True,
        f"Codex estimated at ${prices.input:g} input, ${prices.cached_input:g} "
        f"cached input, ${prices.output:g} output per million tokens",
    )  # fmt: skip


# --- process probe ----------------------------------------------------------------


def _hidepid(mounts: str) -> tuple[str, int | None] | None:
    """(hidepid value, gid= or None) of the /proc mount in force (the last
    one listed), or None when /proc hides nothing."""
    options: list[str] | None = None
    for line in mounts.splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[1] == "/proc" and fields[2] == "proc":
            options = fields[3].split(",")
    values = dict(o.split("=", 1) for o in options or () if "=" in o)
    hidepid = values.get("hidepid")
    if hidepid is None or hidepid in HIDEPID_OFF:
        return None
    gid = values.get("gid")
    return hidepid[:20], int(gid) if gid is not None and gid.isdigit() else None


def _process_probe(
    config: Config, host: StallHost, platform: str, daemon_user: str
) -> Check:
    server = bool(config.settings.worker_user)
    problems: list[str] = []
    if (why := procprobe.self_check(host.probe)) is not None:
        problems.append(
            f"{why}; fix: run the daemon on Linux (a readable /proc) or macOS "
            "(/bin/ps), or accept tool_overrun only (heartbeat.tool_max_minutes)"
        )
    detail = f"{type(host.probe).__name__} reads this process tree's CPU"
    if server and platform.startswith("linux"):
        try:
            hidden = _hidepid(host.proc_mounts())
        except OSError as exc:
            problems.append(
                f"could not read /proc/mounts ({exc.strerror or type(exc).__name__}) "
                "to check for hidepid; fix: run doctor as root"
            )
        else:
            if hidden is not None:
                value, gid = hidden
                try:
                    exempt = gid is not None and gid in host.groups_of(daemon_user)
                except KeyError:
                    exempt = False
                if exempt:
                    detail += (
                        f"; /proc hidepid={value} exempts gid={gid}, a group "
                        f"{daemon_user} is in"
                    )
                else:
                    problems.append(
                        f"/proc is mounted hidepid={value}: {daemon_user} cannot "
                        f"see the workers' processes; {HIDEPID_FIX}"
                    )
            else:
                detail += "; /proc is not mounted hidepid"
    claude = any(a.provider == "claude" for a in config.accounts)
    if claude and (moved := host.sdk_canary()) is not None:
        problems.append(
            f"Claude runs lose the CLI pid ({moved[:200]}; see `sdk process`): "
            "their open tools are judged by tool_overrun only; fix: install "
            "the locked claude-agent-sdk (uv sync --locked) or upgrade "
            "switchboard"
        )
    if problems:
        return Check("process probe", True, "; ".join(problems), warn=True)
    return Check("process probe", True, detail)


# --- hooks config, hook sandbox ---------------------------------------------------


def _daemon_uid(config: Config, uids: Callable[[str], int], daemon_user: str) -> int:
    """The uid an event hook command may belong to besides root: the
    daemon user's on a server (doctor runs as root), else doctor's own."""
    if not config.settings.worker_user:
        return os.geteuid()
    try:
        return uids(daemon_user)
    except KeyError:
        return 0  # no daemon user: root only


def _hooks_config(
    config: Config, host: StallHost, uids: Callable[[str], int], daemon_user: str
) -> Check:
    problems: list[str] = []
    workspace = 0
    for repo in config.repos:
        for hook in repo.hooks:
            workspace += 1
            try:
                WorkspaceHook.model_validate(hook.model_dump())
            except ValidationError as exc:
                problems.append(
                    f"workspace hook {repo.alias}/{hook.name}: "
                    f"{_validation_errors(exc)}; fix: correct `hooks:` for "
                    f"{repo.alias} in repos.yaml"
                )
    events = config.settings.hooks.events
    commands = {h.name: h.command for h in events}
    refused = event_hooks.event_hook_problems(
        config,
        roots=host.roots,
        stat=host.stat,
        daemon_uid=_daemon_uid(config, uids, daemon_user),
    )
    for hook_name, problem in refused:
        problems.append(
            f"event hook {hook_name} ({commands[hook_name]}): {problem}; fix: "
            "install the command owned by root (or the daemon user), not group- "
            "or world-writable, in directories likewise, outside the worktrees, "
            "the repos, /tmp and the worker and account homes (root:root 0755 "
            "in /usr/local/libexec is one way)"
        )
    if problems:
        return Check("hooks config", False, "; ".join(problems))
    if not workspace and not events:
        return Check("hooks config", True, "no hooks configured")
    return Check(
        "hooks config", True,
        f"{workspace} workspace hook(s), {len(events)} event hook(s); every "
        "event hook command passes the path rules",
    )  # fmt: skip


def _hook_sandbox(
    config: Config, runner: Runner, host: StallHost, platform: str, daemon_user: str
) -> Check:
    name = "hook sandbox"
    s = config.settings
    hooked = [r.alias for r in config.repos if r.hooks]
    if s.worker_user:
        hop = s.delivery.check_worker_cli
        if hop is None:
            if not hooked:
                return Check(
                    name, True,
                    "skipped: no repo has workspace hooks (and "
                    "delivery.check_worker_cli is not set)",
                )  # fmt: skip
            return Check(
                name, False,
                f"{', '.join(hooked)} has workspace hooks but "
                "delivery.check_worker_cli is not set, so every hook fails as an "
                "infrastructure error; fix: install deploy/check-worker and "
                "deploy/check-worker-cli and set delivery.check_worker_cli in "
                f"switchboard.yaml ({DELIVERY_DOC}, step 4)",
            )  # fmt: skip
        target = s.worktree_root.joinpath(*HOOK_PROBE_DIR)
        try:
            host.make_probe_dir(target)
        except OSError as exc:
            return Check(
                name, False,
                f"cannot make the preflight worktree {target} "
                f"({exc.strerror or type(exc).__name__}); fix: create "
                f"{s.worktree_root} as switchboard:sbwork 2770 ({DELIVERY_DOC}) "
                "and run doctor as root",
            )  # fmt: skip
        argv = [SUDO, "-n", "-u", daemon_user, "--", str(hop), "hook", str(target)]
        result = runner([*argv, *HOOK_PROBE_ARGV])
        if result.returncode == 0:
            return Check(
                name, True,
                f"check-worker hook ran /bin/true as {s.worker_user} in {target}, "
                f"offline (through {hop})",
            )  # fmt: skip
        if result.returncode == 64 and OLD_CHECK_WORKER in result.stderr:
            return Check(
                name, False,
                "check-worker refuses the hook mode: the installed wrapper is "
                "older than M4R, so every workspace hook fails as an "
                f"infrastructure error; {CHECK_WORKER_FIX}",
            )  # fmt: skip
        if result.returncode == 64:
            return Check(
                name, False,
                f"check-worker refused the hook preflight ({_reason(result)}); "
                f"{CHECK_WORKER_FIX}",
            )  # fmt: skip
        return Check(
            name, False,
            f"could not run {hop} hook as {daemon_user} ({_reason(result)}); fix: "
            f"install deploy/sudoers ({DELIVERY_DOC}, step 4) and the hop",
        )  # fmt: skip
    if not hooked:
        return Check(name, True, "skipped: no repo has workspace hooks")
    from switchboard.workflow.validation import sandbox_problem  # stub in tests

    if (problem := sandbox_problem(config, platform=platform)) is not None:
        if "fix:" not in problem:
            problem += "; fix: install the validation sandbox (deploy/README.md)"
        return Check(name, False, f"{', '.join(hooked)} has workspace hooks: {problem}")
    if platform == "darwin":
        tool = "sandbox-exec, best effort (see `delivery sandbox`)"
    else:
        tool = "bwrap"
    return Check(
        name, True, f"workspace hooks run offline in the validation sandbox ({tool})"
    )


# --- config ownership (server) ----------------------------------------------------


def _config_files(config: Config) -> list[Path]:
    """switchboard.yaml, accounts.yaml, the repo list, then their
    directories; only those that exist for this config."""
    files: list[Path] = []
    if (where := config.config_dir) is not None:
        files += [where / "switchboard.yaml", where / "accounts.yaml"]
    if (repos := config.repos_path) is not None:
        files.append(repos)
    return list(dict.fromkeys([*files, *(f.parent for f in files)]))


def _config_ownership(
    config: Config, host: StallHost, uids: Callable[[str], int], daemon_user: str
) -> Check:
    s = config.settings
    workers = [u for u in (s.worker_user, s.codex_worker_user) if u]
    known: dict[str, int] = {}
    groups: dict[str, frozenset[int]] = {}
    for user in workers:
        with contextlib.suppress(KeyError):
            known[user] = uids(user)
        try:
            groups[user] = host.groups_of(user)
        except KeyError:
            groups[user] = frozenset()
    paths = _config_files(config)
    checked: list[str] = []
    problems: list[str] = []
    for path in paths:
        try:
            info = host.stat(path)
        except FileNotFoundError:
            continue  # not there: nothing to write to (the repo list, later)
        except OSError as exc:
            problems.append(f"{path} cannot be checked ({exc.strerror or 'error'})")
            continue
        checked.append(str(path))
        mode = stat.S_IMODE(info.st_mode)
        owners = [u for u, uid in known.items() if info.st_uid == uid]
        if owners:
            problems.append(f"{path} is owned by {', '.join(owners)}")
        if mode & 0o002:
            problems.append(f"{path} is world-writable ({mode:04o})")
        elif mode & 0o020:
            members = [u for u in workers if info.st_gid in groups[u]]
            if members:
                problems.append(
                    f"{path} is group-writable by gid {info.st_gid}, a group "
                    f"{', '.join(members)} {'is' if len(members) == 1 else 'are'} in"
                )
    if problems:
        return Check(
            "config ownership", False,
            "; ".join(problems) + f": a worker could rewrite Switchboard's "
            f"config; fix: chown root:{daemon_user} and chmod 0640 each file (a "
            f"repos_file `repo add` writes: owned by {daemon_user}, 0600), and no "
            "group or other write on their directories",
        )  # fmt: skip
    if not checked:
        return Check("config ownership", True, "no config files on disk")
    return Check(
        "config ownership", True,
        f"{', '.join(checked)}: not writable by {', '.join(workers)}",
    )  # fmt: skip


# --- account hooks (INFO) ---------------------------------------------------------


def _read_account_file(path: Path) -> tuple[bytes | None, str | None]:
    """(bytes, None), or (None, why it was not read), or (None, None) when
    there is no file. On a server the account dir is the worker's: a
    symlink is never followed, a FIFO never waited on, at most 256 KiB."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, "not read (a symlink)"
        return None, f"not read ({exc.strerror or type(exc).__name__})"
    with os.fdopen(fd, "rb") as fh:
        info = os.fstat(fh.fileno())
        if not stat.S_ISREG(info.st_mode):
            return None, "not read (not a regular file)"
        data = fh.read(MAX_ACCOUNT_FILE + 1)
    if len(data) > MAX_ACCOUNT_FILE:
        return None, "not read (over 256 KiB)"
    return data, None


def _account_hook_keys(provider: str, data: bytes) -> list[str] | None:
    """The hook-bearing keys the file sets (fixed names only), or None if it
    does not parse."""
    try:
        text = data.decode()
        parsed = json.loads(text) if provider == "claude" else tomllib.loads(text)
    except (UnicodeDecodeError, ValueError):  # JSON and TOML errors are both
        return None
    if not isinstance(parsed, dict):
        return None
    if provider == "claude":
        return [k for k in ("hooks", *CLAUDE_COMMAND_KEYS) if parsed.get(k)]
    keys = ["[hooks]"] if parsed.get("hooks") else []
    return keys + (["notify"] if parsed.get("notify") else [])


def _account_hooks(config: Config) -> Check:
    found: list[str] = []
    unread: list[str] = []
    for account in config.accounts:
        file_name = ACCOUNT_FILES.get(account.provider)
        if file_name is None:
            continue
        data, why = _read_account_file(Path(account.config_dir) / file_name)
        if why is not None:
            unread.append(f"{account.alias} {file_name} {why}")
            continue
        if data is None:
            continue
        keys = _account_hook_keys(account.provider, data)
        if keys is None:
            unread.append(f"{account.alias} {file_name} could not be parsed")
        elif keys:
            found.append(f"{account.alias} ({file_name}: {', '.join(keys)})")
    if found:
        detail = (
            "hooks in account config (operator config; the worktree hook guard "
            "does not see them): " + "; ".join(found)
        )
    else:
        detail = "no account config defines hooks"
    return Check("account hooks", True, "; ".join([detail, *unread]))


_run_checks_before_m4r = run_checks


def run_checks(  # the checks above, then the M4R lines (see this block's top)
    config: Config,
    environ: Mapping[str, str],
    runner: Runner,
    *,
    stall_host: StallHost | None = None,
    **kwargs: Any,
) -> list[Check]:
    """All checks (see `_run_checks_before_m4r`), then `stall_checks`;
    `stall_host` None: this host's (`default_stall_host`)."""
    checks = _run_checks_before_m4r(config, environ, runner, **kwargs)
    host = stall_host if stall_host is not None else default_stall_host(config)
    return checks + stall_checks(
        config, runner, host=host,
        uid_of=kwargs.get("uid_of"),
        platform=kwargs.get("platform", sys.platform),
        daemon_user=kwargs.get("daemon_user", "switchboard"),
    )  # fmt: skip


# end M4R Task 14
