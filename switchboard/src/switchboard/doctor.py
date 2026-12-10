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
import functools  # Pair Task 15
import hashlib
import os
import pwd
import re
import secrets
import shlex
import sqlite3  # M4S Task 14
import stat
import subprocess
import sys
import tomllib
import unicodedata
from collections.abc import Callable, Mapping, Sequence  # yolo mode: Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit  # M4S Task 14

import yaml  # M3c Task 9 fixes: repos_file_check
from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    PermissionResultDeny,
    ToolResultBlock,
    ToolUseBlock,
)

from switchboard import egress_cli  # M4S Task 14
from switchboard.config import (  # Pair Task 20
    TELEGRAM_TOKEN_ENV,
    Config,
    auto_approve_plan_source,  # 041
    repo_auto_approve_plan,  # 041
    repo_full_access,  # fullaccess
    repo_skip_permissions,  # skip permissions
    repo_yolo,
)
from switchboard.core import worktrees  # M4S Task 14
from switchboard.core.agent_setup import (
    claude_env_problem,
    codex_trust_toml,
    describe_setup,
    detect_setup,
)
from switchboard.core.github import rules_plan_unavailable  # rulesets plan fix
from switchboard.core.plugins import scan_plugins
from switchboard.core.worktrees import config_includes, worktree_config_enabled
from switchboard.egress import render as egress_render  # M4S Task 14
from switchboard.egress.hosts import UPLOAD_CAPABLE  # M4S Task 14
from switchboard.orchestrator import claude_brain
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.egress import (  # M4S Task 14
    INSTALLED_DIR,
    NETNS_DIR,
    PROXY_PORT,  # M4S final fix B
)
from switchboard.runtimes.home_confine import home_confinement

# M4S Task 14: bound at import (tests stand a stub in for the module).
from switchboard.workflow.validation import NETWORK_REFUSED, network_commands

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


# What a finished `pnpm run build` leaves in web-ui/dist: the app shell and the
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
            f"{dist} has no {', '.join(missing)}: run "
            "`pnpm install --frozen-lockfile && pnpm run build` "
            "in web-ui (deploy/README.md, step 3)",
        )  # fmt: skip
    return Check("dashboard", True, f"built at {dist} (served under /app/)")


# 042 Task 4: the code graph's server and builder (addendum A10). Never a
# FAIL: without them a run just has no graph.
def _graph_python(server: Path) -> str | None:
    """The interpreter of a python console script (its shebang), or None."""
    try:
        with server.open("rb") as fh:
            first = fh.readline(512).decode(errors="replace").strip()
    except OSError:
        return None
    if not first.startswith("#!"):
        return None
    words = first[2:].split()
    return words[0] if words and "python" in Path(words[0]).name else None


def _graph_probe(python: str) -> tuple[bool, str]:
    """(the mcp extra imports, graphifyy's version or the error)."""
    code = (
        "import importlib.metadata as m\n"
        "v = m.version('graphifyy')\n"
        "import mcp\n"
        "print(v)"
    )
    try:
        res = subprocess.run(
            [python, "-I", "-c", code], capture_output=True, text=True, timeout=20,
            env={"PATH": "/usr/bin:/bin"},
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)[:200]
    if res.returncode != 0:
        last = (res.stderr.strip().splitlines() or ["?"])[-1]
        return False, last[:200]
    return True, res.stdout.strip()


def code_graph_check(
    config: Config, probe: Callable[[str], tuple[bool, str]] | None = None
) -> Check:
    from switchboard.core import code_graph as cg
    from switchboard.core import mcp_pins as mp

    name = "code graph"
    s = config.settings.code_graph
    if not s.enabled:
        return Check(name, True, "off (code_graph.enabled: false)")
    repos = [r.alias for r in config.repos if cg.repo_on(config, r)]
    if not repos:
        return Check(name, True, "on; no repo sets code_graph: true (add_repo does)")
    where = f"{len(repos)} repo(s) in graph mode ({', '.join(repos)})"
    no = f"no graph for {where}: "
    server, builder = s.server_path(), s.builder_path()
    try:
        mp.hash_files(cg.server_def(s), mp.forbidden_roots(config))
    except mp.PinProblem as exc:
        return Check(name, True, f"{no}{exc}; install: {cg.INSTALL_HINT}", warn=True)
    if not builder.is_file():
        return Check(
            name, True, f"{no}builder {builder} is missing; install: {cg.INSTALL_HINT}",
            warn=True,
        )  # fmt: skip
    python = _graph_python(server)
    if python is None:
        return Check(
            name, True, f"{server} (not a python script: version unknown); {where}"
        )  # fmt: skip
    ok, text = (probe or _graph_probe)(python)
    if not ok:
        return Check(
            name, True,
            f"{no}{server} cannot serve ({text}); install: {cg.INSTALL_HINT}",
            warn=True,
        )  # fmt: skip
    return Check(name, True, f"graphifyy {text} at {server}; {where}")


# end 042 Task 4


# 052 Task 1: whether crew is found, and which version (spec 2026-11-03-052)
def crew_check(crew_settings: Any) -> Check:
    """`crew --version` at `crew.bin`; `off` when crew is not enabled."""
    from switchboard.core.crew import Crew, CrewUnavailable

    if not crew_settings.enabled:
        return Check("crew", True, "off (crew.enabled: false)")
    try:
        version = Crew(crew_settings).version_sync()
    except CrewUnavailable as exc:
        return Check(
            "crew", False,
            f"{exc}; nothing starts while crew.enabled is on: fix crew.bin "
            "or set crew.enabled: false",
        )  # fmt: skip
    # 052 v1.1: the WIP cap holds per lane only with crew's `wip_scope: lane`
    # (Switchboard joins one session per run); a session scope is reported.
    try:
        scope = Crew(crew_settings).wip_scope_sync()
    except CrewUnavailable as exc:
        return Check("crew", False, f"{version} at {crew_settings.bin}, but {exc}")
    if scope != "lane":
        return Check(
            "crew", True,
            f"{version} at {crew_settings.bin}; wip_scope is {scope}: set "
            "`wip_scope: lane` in crew.yaml, or the WIP cap never fills for "
            "Switchboard (one session per run)",
        )  # fmt: skip
    return Check("crew", True, f"{version} at {crew_settings.bin}, wip_scope lane")


# end 052 Task 1


# 088 T4
def crew_platform_checks(config: Any) -> list[Check]:
    """crew_platform: repo and crew.py found, python 3.10+, each key's source
    (never its value), and a WARN when loops run as the operator."""
    from switchboard.core import crew_platform_keys

    cp = config.settings.crew_platform
    if not cp.enabled:
        return [Check("crew_platform", True, "off (crew_platform.enabled: false)")]
    repo = next((r for r in config.repos if r.alias == cp.repo), None)
    if repo is None:
        return [Check(
            "crew_platform", False,
            f"repo {cp.repo!r} is not in repos.yaml",
        )]  # fmt: skip
    out: list[Check] = []
    script = Path(repo.path) / "scripts" / "crew" / "crew.py"
    if script.is_file():
        out.append(Check("crew_platform", True, f"{script} found"))
    else:
        out.append(Check("crew_platform", False, f"{script} not found"))
    # 088 R1: every crew name the protocol bridge calls is still there
    if script.is_file():
        out.append(_crew_protocol_check(config, cp, Path(repo.path)))
    # end 088 R1
    try:
        proc = subprocess.run(
            [str(cp.python), "-c", "import sys;print(sys.version_info[:2])"],
            capture_output=True, text=True, timeout=5, check=False,
        )  # fmt: skip
        nums = re.findall(r"\d+", proc.stdout)
        ver = (int(nums[0]), int(nums[1])) if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, IndexError):
        ver = None
    if ver is None:
        out.append(Check("crew_platform python", False, f"{cp.python} did not run"))
    elif ver < (3, 10):
        out.append(Check(
            "crew_platform python", False,
            f"{cp.python} is {ver[0]}.{ver[1]}; crew.py needs 3.10+",
        ))  # fmt: skip
    else:
        detail = f"{cp.python} {ver[0]}.{ver[1]}"
        out.append(Check("crew_platform python", True, detail))
    loops_on = any(spec.count > 0 for spec in cp.loops.values())
    required = ("LINEAR_API_KEY", "SLACK_USER_TOKEN")
    resolved = crew_platform_keys.resolve(cp)
    # crew door keys: CircleCI is one key under crew's two names; the door's
    # address and org have crew defaults, so they are not checked
    sources = dict(resolved.sources)
    if sources["CIRCLE_TOKEN"] == "missing" and sources["CIRCLECI_TOKEN"] != "missing":
        sources["CIRCLE_TOKEN"] = f"{sources['CIRCLECI_TOKEN']} (CIRCLECI_TOKEN)"
    unchecked = ("CIRCLECI_TOKEN", "JO_API_URL", "JO_ORG_ID")
    for name in (n for n in crew_platform_keys.KEYS if n not in unchecked):
        src = sources[name]
        # end crew door keys
        if src != "missing":
            out.append(Check(f"crew_platform {name}", True, src))
        elif name in required or loops_on:
            out.append(Check(f"crew_platform {name}", False, src))
        else:
            out.append(
                Check(f"crew_platform {name}", True, "missing (loops off, not needed)")
            )
    if loops_on:
        out.append(Check(
            "crew lane", True, "WARN crew lane: loops run as you", warn=True
        ))  # fmt: skip
        # crew door keys: each loop's own jobs bearer, by crew's name for it
        from switchboard.crew_loop_cli import local_name

        names = [
            local_name(role, n)
            for role, spec in cp.loops.items()
            for n in range(1, spec.count + 1)
        ]
        bearer = crew_platform_keys.loop_bearer
        bare = [n for n in names if bearer(n) not in resolved.values]
        if bare:
            out.append(Check(
                "crew_platform loop bearers", True,
                f"WARN no own door bearer for {', '.join(bare)}: crew uses "
                "JO_CREW_TOKEN for their jobs; fix: add JO_CREW_TOKEN_<LOOP> "
                f"(e.g. {bearer(bare[0])}) to "
                "crew_platform.env_file",
                warn=True,
            ))  # fmt: skip
        else:
            out.append(Check(
                "crew_platform loop bearers", True,
                f"every loop has its own: {', '.join(names)}",
            ))  # fmt: skip
        # end crew door keys
        # 088 R3: Switchboard runs crew's tick; crew's own timer must not
        found = crew_tick_scheduled(Path.home(), _crontab)
        if found:
            out.append(Check(
                "crew tick", True,
                f"WARN crew's own scheduled tick is installed ({', '.join(found)}): "
                "with Switchboard's tick both launch loops; remove it",
                warn=True,
            ))  # fmt: skip
        else:
            out.append(Check("crew tick", True, "Switchboard runs crew's tick"))
        # end 088 R3
        # 088 T15: crew finds this host's `fleet` line by the policy's email
        if not cp.email:
            out.append(Check(
                "crew email", True,
                "WARN crew_platform.email is not set: crew's `fleet` line for "
                "you never applies to these loops",
                warn=True,
            ))  # fmt: skip
        # end 088 T15
    return out


# end 088 T4


# 088 R3
_CREW_TICK = re.compile(r"\bcrew(?:\.py)?\b.*\bagent\b.*--tick\b", re.S)


def _crontab() -> str | None:
    try:
        proc = subprocess.run(
            ["crontab", "-l"], capture_output=True, text=True, timeout=5, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def crew_tick_scheduled(home: Path, crontab: Any) -> list[str]:
    """Where crew's own `agent --tick` is scheduled for this user: a
    LaunchAgent plist naming it, or an uncommented crontab line."""
    found: list[str] = []
    agents = home / "Library" / "LaunchAgents"
    try:
        plists = sorted(agents.glob("*.plist"))
    except OSError:
        plists = []
    for plist in plists:
        try:
            text = plist.read_text(errors="replace")
        except OSError:
            continue
        words = re.sub(r"<[^>]+>", " ", text)
        if _CREW_TICK.search(words):
            found.append(str(plist))
    lines = (crontab() or "").splitlines()
    if any(_CREW_TICK.search(x) for x in lines if not x.lstrip().startswith("#")):
        found.append("crontab")
    return found


# end 088 R3
# 088 R1
def _crew_protocol_check(config: Any, cp: Any, repo: Path) -> Check:
    """The bridge's `check`: a FAIL names each crew name that is gone."""
    from switchboard.core.crew_platform import CrewPlatform, CrewPlatformError

    db_path = getattr(config.settings, "db_path", None)
    state = Path(db_path).parent if db_path else repo / ".switchboard-doctor"
    try:
        gone = CrewPlatform(cp, repo, state).check_sync()
    except CrewPlatformError as exc:
        return Check("crew_platform protocol", False, f"bridge check: {exc.reason}")
    if gone:
        return Check(
            "crew_platform protocol", False,
            f"protocol changed: {', '.join(gone)} (crew.py no longer has "
            "them; the desk is not read and nothing is sent)",
        )  # fmt: skip
    return Check("crew_platform protocol", True, "every crew name the bridge calls")


# end 088 R1


# mockups Task 5
def _mockup_renderer(config: Config) -> Check:
    """The headless Chrome or Chromium that turns SVG and HTML mockups into
    photos for Telegram (core/mockup_render.py). Optional: without one,
    Telegram gets the question with a "mockups on the dashboard" line, so a
    missing browser WARNs and never FAILs."""
    from switchboard.core import mockup_render

    s = config.settings
    name = "mockup renderer"
    if s.telegram_chat_id is None or not s.mockups.telegram:
        return Check(name, True, "off (no Telegram photos of mockups)")
    browser = mockup_render.find_browser(s.mockups.browser)
    if browser is not None:
        return Check(name, True, f"{browser} (SVG and HTML mockups as photos)")
    where = (
        f"mockups.browser {s.mockups.browser} is not an executable file"
        if s.mockups.browser is not None
        else "no Chrome or Chromium found"
    )
    return Check(
        name,
        True,
        f"{where}: Telegram gets links to the dashboard for SVG and HTML"
        " mockups (PNGs are still sent). Install Chromium or set"
        " mockups.browser to show them as photos",
        warn=True,
    )


# end mockups Task 5


# 087 T4
def _doc_pages_mermaid(config: Config) -> list[Check]:
    """The browser and the vendored Mermaid build that draw doc-page figures
    (docpages/mermaid.py). Only with `doc_pages.enabled`; without either the
    figures are shown as their Mermaid source, so it WARNs, never FAILs."""
    from switchboard.docpages import mermaid

    s = config.settings
    # Settings.doc_pages is 087 T1's: absent means off.
    if not getattr(getattr(s, "doc_pages", None), "enabled", False):
        return []
    name = "doc page figures"
    browser, js = mermaid.status(s)
    missing = []
    if browser is None:
        missing.append(
            f"mockups.browser {s.mockups.browser} is not an executable file"
            if s.mockups.browser is not None
            else "no Chrome or Chromium found"
        )
    if js is None:
        missing.append(
            f"no verified Mermaid {mermaid.MERMAID_VERSION} at"
            f" {mermaid.vendored_path(s.dashboard_path)} (run pnpm build in web-ui)"
        )
    if not missing:
        return [Check(name, True, f"{browser} with Mermaid {mermaid.MERMAID_VERSION}")]
    return [
        Check(
            name,
            True,
            "; ".join(missing) + ": doc pages show each figure as its Mermaid source",
            warn=True,
        )
    ]


# end 087 T4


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
            # M4S Task 14: the fix; a server's config load refuses it (Task 4)
            if config.settings.worker_user:
                return Check(
                    "sandbox", False,
                    "sandbox.enabled is false: the Claude Bash sandbox is "
                    "required in server mode (M4S); fix: set sandbox.enabled: "
                    "true",
                )  # fmt: skip
            return Check(
                "sandbox", False,
                "sandbox.enabled is false: on a laptop the Bash sandbox is the "
                "only limit on what commands reach and read (M4S); fix: set "
                "sandbox.enabled: true",
            )  # fmt: skip
            # end M4S Task 14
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


# M4S Task 19: Codex repo trust is off by design (runtimes/repo_context):
# every thread marks the checkout and its repository untrusted, so the line
# no longer advises trusting it. `_codex_trust` above is UNUSED since then
# (kept, never deleted). Plus a WARN per account that takes its model key
# from the daemon env (config.AccountConfig.model_key_env).
CODEX_UNTRUSTED = (
    "untrusted by design: every Codex thread marks {path} untrusted, so its "
    "checkout's AGENTS.md, .codex/ and skills never load; the AGENTS.md of "
    "the base branch reaches agents as data. No trust entry is needed."
)
MODEL_KEY_ENV = (
    "{alias} takes its model credential from ${name} (model_key_env), not "
    "only its account dir: every sandboxed command its runs start inherits "
    "it, and on macOS any process of yours can read the CLI's launch env. "
    "Prefer the account dir's login and drop model_key_env (on a server, "
    "sudo's env_reset drops the name anyway)."
)


def _codex_untrusted(config: Config) -> list[Check]:
    codex = [a for a in config.accounts if a.provider == "codex"]
    return [
        Check(
            f"codex trust {repo.alias}/{account.alias}",
            True,
            CODEX_UNTRUSTED.format(path=repo.path),
        )
        for repo in config.repos
        if (repo.path / "AGENTS.md").is_file() or (repo.path / ".codex").is_dir()
        for account in codex
    ]


def _model_key_envs(config: Config) -> list[Check]:
    return [
        Check(
            f"model key env {a.alias}",
            True,
            MODEL_KEY_ENV.format(alias=a.alias, name=a.model_key_env),
            warn=True,
        )
        for a in config.accounts
        if a.model_key_env
    ]


# end M4S Task 19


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
# agents gh: the accepted risk of core/agent_gh (until follow-up 036)
AGENTS_GH_RISK = (
    "accepted risk: agents' sandboxes can read the daemon's gh login file "
    "(until 036, a per-task token)"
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


# agents gh
def agents_gh_checks(
    config: Config, runner: Runner, *, daemon_user: str = "switchboard"
) -> list[Check]:
    """`agents gh` (laptop; a server never gives agents gh, so no line):
    the login agents use on full-access repos, asked with the same argv as
    `github auth`; WARN when gh_config_dir is unset, gh is not signed in or
    no repo is full access. Never prints gh's output, only the login."""
    from switchboard.core import agent_gh
    from switchboard.core.github_setup import login_fix, parse_status

    s = config.settings
    name = "agents gh"
    if s.worker_user:
        return []
    if s.gh_config_dir is None:
        return [
            Check(
                name, True, "agents have no gh; fix: switchboard github login",
                warn=True,
            )
        ]  # fmt: skip
    aliases = [
        r.alias for r in config.repos if r.github and repo_full_access(config, r.alias)
    ]
    if not aliases:
        return [Check(name, True, "off: no full-access repo", warn=True)]
    gh, cfg = str(s.gh_cli or "gh"), str(s.gh_config_dir)
    unset = [arg for n in GH_TOKEN_NAMES for arg in ("-u", n)]
    res = runner(
        ["env", *unset, f"GH_CONFIG_DIR={cfg}", gh, "auth", "status",
         "--hostname", "github.com"]
    )  # fmt: skip
    login, _ = parse_status(f"{res.stdout}\n{res.stderr}")
    if res.returncode != 0 or login is None:
        hint = None if config.config_dir is None else str(config.config_dir.absolute())
        fix = login_fix(config, daemon_user, hint)
        return [
            Check(
                name, True,
                f"gh is not signed in for agents (gh_config_dir {cfg}); fix: {fix}",
                warn=True,
            )
        ]  # fmt: skip
    detail = (
        f"agents use gh as {login} (gh_config_dir {cfg}) on full-access repos: "
        f"{', '.join(aliases)}; everyone reads, builders act on their own PR; "
        "push, PR create and merge stay with Core"
    )
    if not agent_gh.CODEX_HOOKS_PROVEN and _has_codex(config):
        detail += f"; codex full-access builders: no gh ({agent_gh.CODEX_FALLBACK})"
    return [Check(name, True, f"{detail}; {AGENTS_GH_RISK}")]


# end agents gh


# Pair Task 15 (ruling S7): each repo with `github` set, asked through the
# daemon's own gh login (the same argv as `github auth`). WARN, never FAIL,
# in this build: no agent pushes (Core publishes Deliver's PRs); design B
# promotes them to FAIL when an agent gets push rights.
GITHUB_REPO_FIX = (
    "fix: protect {branch} in the repo's settings (a branch protection rule or "
    "a ruleset that requires a pull request)"
)


def _gh_api(
    config: Config, runner: Runner, daemon_user: str, *args: str
) -> CommandResult:
    s = config.settings
    gh, cfg = str(s.gh_cli or "gh"), str(s.gh_config_dir)
    hop = [SUDO, "-n", "-u", daemon_user, "--"] if s.worker_user else []
    unset = [arg for name in GH_TOKEN_NAMES for arg in ("-u", name)]
    return runner([*hop, "env", *unset, f"GH_CONFIG_DIR={cfg}", gh, "api", *args])


def _not_found(result: CommandResult) -> bool:
    return result.returncode != 0 and "HTTP 404" in (result.stderr + result.stdout)


def github_repo_checks(
    config: Config, runner: Runner, alias: str, *, daemon_user: str = "switchboard"
) -> tuple[Check, Check]:
    """("github push rights <alias>", "github branch protection <alias>")
    for one repo with `github` set; both WARN (ok, never FAIL) when not PASS."""
    repo = config.repo(alias)
    slug, branch = str(repo.github), repo.default_branch
    api = functools.partial(_gh_api, config, runner, daemon_user)
    res = api(f"repos/{slug}", "--jq", ".permissions.push")
    if res.returncode != 0:
        push = Check(
            f"github push rights {alias}", True,
            f"unreadable: {_reason(res)}; fix: check `switchboard github "
            f"login` and that the login can read {slug}",
            warn=True,
        )  # fmt: skip
    elif res.stdout.strip() == "true":
        push = Check(
            f"github push rights {alias}", True,
            f"the daemon's GitHub login can push to {slug}",
        )  # fmt: skip
    else:
        push = Check(
            f"github push rights {alias}", True,
            f"the daemon's GitHub login cannot push to {slug} (Core cannot "
            f"publish a delivery's branch there); fix: give that login write "
            f"access to {slug}",
            warn=True,
        )  # fmt: skip
    name = f"github branch protection {alias}"
    fix = GITHUB_REPO_FIX.format(branch=branch)
    prot = api(f"repos/{slug}/branches/{branch}/protection")
    if prot.returncode == 0:
        return push, Check(name, True, f"{branch} is protected (branch protection)")
    # Not readable as a protection rule (404: none, or no admin view; 403: the
    # plan has none): a ruleset is readable with read access.
    rules = api(f"repos/{slug}/rules/branches/{branch}")
    types: list[Any] = []
    # rulesets plan fix: a free-plan private repo has no rulesets (nor branch
    # protection); GitHub's plan 403 says so, and is not unreadable
    no_rulesets = _plan_403(rules)
    if rules.returncode == 0:
        try:
            data = json.loads(rules.stdout or "[]")
        except ValueError:
            data = None
        if not isinstance(data, list):
            detail = f"unreadable: the rules answer is not a JSON list; {fix}"
            return push, Check(name, True, detail, warn=True)
        types = [r.get("type") for r in data if isinstance(r, dict)]
    if "pull_request" in types:
        detail = f"{branch} is protected (a ruleset requires a pull request)"
        return push, Check(name, True, detail)
    failed = [
        r
        for r in (prot, rules)
        if r.returncode != 0 and not _not_found(r) and not _plan_403(r)
    ]
    if failed:
        detail = f"unreadable: {_reason(failed[0])}; {fix}"
        return push, Check(name, True, detail, warn=True)
    why = "rulesets not available on this plan, so " if no_rulesets else ""
    detail = (
        f"unprotected: {why}an agent with push rights could push to {branch}; {fix}"
    )
    return push, Check(name, True, detail, warn=True)


def _plan_403(result: CommandResult) -> bool:
    return rules_plan_unavailable(result.returncode, result.stdout, result.stderr)


# end rulesets plan fix


def github_repos_checks(
    config: Config, runner: Runner, *, daemon_user: str = "switchboard"
) -> list[Check]:
    """github_repo_checks for every repo with `github` set (none without a
    gh login dir: the `github` line already says it is not configured)."""
    if config.settings.gh_config_dir is None:
        return []
    out: list[Check] = []
    for repo in config.repos:
        if repo.github:
            out += github_repo_checks(
                config, runner, repo.alias, daemon_user=daemon_user
            )
    return out


# end Pair Task 15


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


# P2b Task 8: GitHub issues (the lines are github_issues/status.py's, shared
# with `switchboard github issues status`). Reads only; doctor is synchronous,
# so the round trips run with asyncio.run, never inside the daemon's loop.
def github_issues_checks(
    config: Config,
    api_factory: "Callable[[], Any] | None" = None,
    *,
    daemon_user: str = "switchboard",
    runner: Any = None,
) -> list[Check]:
    import asyncio

    from switchboard.core.github import daemon_hop, github_auth, run_cmd
    from switchboard.github_issues import status as gi_status
    from switchboard.github_issues.api import IssuesApi

    api = None
    if config.settings.github_issues.enabled:
        if api_factory is not None:
            api = api_factory()
        elif (auth := github_auth(config)) is not None:
            gh_run = runner or run_cmd
            if config.settings.worker_user:  # gh runs as the daemon user
                gh_run = daemon_hop(gh_run, daemon_user)
            api = IssuesApi(auth, gh_run)
    lines = asyncio.run(gi_status.check_lines(config, api))
    return [
        Check(x.name, x.level != "fail", x.detail, warn=x.level == "warn")
        for x in lines
    ]


# end P2b Task 8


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
    # M4S Task 14: validation is always offline (Task 9) and the old
    # macos_network / linux_network opt-ins are UNUSED, so a `network: true`
    # command makes the repo undeliverable on every platform (admission
    # refuses it). Was: per platform, advice to set the opt-in, which no
    # longer opens anything.
    net = network_commands(repo.validation)
    if net and not repo_full_access(config, repo.alias):  # fullaccess: online
        problems.append(
            f"{', '.join(net)} has network: true, which deliveries refuse "
            f"(validation runs offline); fix: {NETWORK_REFUSED}"
        )
    # end M4S Task 14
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
    # 015 (W6): each target document, the same as the checklist
    for target in repo.review.target_documents:
        ref = f"refs/heads/{repo.default_branch}"
        try:
            _run_git(repo.path, ["cat-file", "-e", f"{ref}:{target}"])
        except (WorktreeError, OSError):
            problems.append(
                f"review.target_documents {target} does not exist at {ref}; "
                "fix: commit it to the default branch or remove it from the list"
            )
    # end 015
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


# M4S Task 14: the security lines (M4S spec §5.5-§5.7, §6.3, §7, §8, §9,
# §12, §13). run_checks adds them before its laptop return:
# - server: `egress namespaces`, `egress probe`, `egress backstop`,
#   `worker credentials`;
# - laptop: `egress` (spec §5.5's text, always WARN), `git credential
#   helper`, `git config guard`;
# - both: `upload-capable hosts`, `sandbox domains`, `validation network`,
#   `codex account mcp`, `mcp pins`, `rule of two`.
# On a server doctor runs as root: the probe enters each namespace through
# the root launcher and nft lists the host's table. A line names paths,
# hosts, aliases, setting kinds and labels, never a file's content, a
# setting's value, an env value or what the evaluator captured. The
# database is opened read-only: Core stays its only writer.

NFT = "/usr/sbin/nft"
NFT_FILE = "/etc/switchboard/switchboard.nft"  # deploy/switchboard.nft
SYSTEMCTL = "systemctl"
ENV = "/usr/bin/env"
SYSTEM_GITCONFIG = Path("/etc/gitconfig")
# deploy/egress-probe's allowed host: it cannot read the 0640 hosts file, so
# it assumes a model host every namespace allows by default (plan Decisions).
PROBE_HOST = "api.anthropic.com"
# Spec §5.5, verbatim (one line).
LAPTOP_EGRESS = (
    "laptop best effort — Claude Bash limited to each repo's egress.hosts; no "
    "web tools; Codex sandbox offline; validation offline. NOT enforced: "
    "approved command escapes, excluded_commands, the CLI processes' own "
    "connections. Use server mode for unattended Linear intake."
)
LAPTOP_EGRESS_OFF = (
    "egress.mode off — the Claude Bash sandbox allows "
    "sandbox.network_allowed_domains for every run, as before M4S; no web "
    "tools; Codex sandbox offline; validation offline. NOT enforced: a "
    "per-repo host list, approved command escapes, excluded_commands, the CLI "
    "processes' own connections. fix: set egress.mode: auto"
)
UPLOAD_FIX = (
    "fix: list a read-only mirror (devpi, Verdaccio in read-only mode, an "
    "internal Artifactory) in egress.hosts instead of the public host"
)
# Spec §7.1: what a worker home must not hold (besides ~/.ssh/known_hosts).
WORKER_CREDENTIAL_PATHS = (
    ".git-credentials",
    ".netrc",
    ".config/gh",
    ".config/git/credentials",
    ".docker/config.json",
    ".npmrc",
)
WORKER_GIT_CONFIGS = (".gitconfig", ".config/git/config")
WORKER_RC_FILES = (".bashrc", ".profile")
MAX_RC_BYTES = 1 << 20
MAX_ACCOUNT_TOML = 256 * 1024
# Hosts a `git push` with the operator's helper reaches (plus each repo's
# own origin host).
GIT_HOSTS = frozenset(
    {"github.com", "ssh.github.com", "gitlab.com", "bitbucket.org", "codeberg.org"}
)
# Helpers backed by the OS credential store (the Keychain on macOS).
STORE_HELPERS = ("osxkeychain", "manager", "manager-core", "libsecret", "wincred")
_OIF_LO = re.compile(r'\boif(?:name)?\s*!=\s*"?lo"?(?![\w.-])')
_SCP_HOST = re.compile(r"^(?:[^@/\s]+@)?([^:/\s]+):")
# M4S final fix B: the loopback rules of deploy/switchboard.nft (`nft list`
# may print a protocol by name or number).
_L4_NOT_TCP = re.compile(r"\bl4proto\s*!=\s*(?:tcp|6)(?![\w.-])")
_DPORT_NOT_PROXY = re.compile(rf"\btcp\s+dport\s*!=\s*{PROXY_PORT}(?![\w.-])")
# end M4S final fix B


def worker_home(user: str) -> Path:
    """A user's home from the passwd database; KeyError if there is none."""
    return Path(pwd.getpwnam(user).pw_dir)


@dataclass(frozen=True)
class SecurityHost:
    """Where the security lines look. Tests pass temp dirs, homes and fakes.
    `runner` None: run_checks' runner; `assess` None: the real Rule-of-Two
    evaluator (security/probe.assess_sync, capturing fakes, no CLI)."""

    installed_dir: Path = INSTALLED_DIR
    netns_dir: Path = NETNS_DIR
    system_gitconfig: Path = SYSTEM_GITCONFIG
    home_of: Callable[[str], Path] = worker_home
    runner: Runner | None = None
    assess: Callable[..., Any] | None = None


def default_security_host(config: Config) -> SecurityHost:
    """This host's paths and tools."""
    return SecurityHost()


def security_checks(
    config: Config,
    runner: Runner,
    *,
    security: SecurityHost,
    environ: Mapping[str, str] | None = None,
    uid_of: Callable[[str], int] | None = None,
) -> list[Check]:
    """The M4S lines for this mode, in a fixed order. `environ`: what the
    daemon's runtimes would read (the evaluator's CLI env)."""
    run = security.runner or runner
    server = bool(config.settings.worker_user)
    checks: list[Check] = []
    if server:
        namespaces, rows = _egress_namespaces(config, run, security)
        checks += [
            namespaces,
            _egress_probe(config, run, rows),
            _egress_backstop(config, run, uid_of or lookup_uid),
        ]
        checks.append(_claude_seccomp(config, security))  # M4S final fix B
    else:
        checks.append(_laptop_egress(config))
    checks += [_upload_hosts(config), _sandbox_domains(config)]
    checks += _egress_hosts(config)  # M4S final fix B (P4)
    checks.append(_validation_network(config))
    if server:
        checks.append(_worker_credentials(config, run, security))
    else:
        checks.append(_git_credential_helper(config, run))
    # Without a Codex account there is no line (no "codex" check at all then).
    account_mcp, views = _codex_account_mcp(config)
    checks += [account_mcp] if account_mcp is not None else []
    checks.append(_mcp_pins(config))
    checks += _mcp_installs(config)  # 049 Task 11
    if not server:
        checks.append(_git_config_guard(config))
    # yolo mode: the evaluator judges the grants in force; one WARN each.
    stored = stored_grants(config)
    checks.append(_rule_of_two(config, security, environ, views, stored))
    checks += _yolo_checks(config, stored)
    # end yolo mode
    checks += full_access_checks(config)  # fullaccess
    checks += skip_permissions_checks(config)  # skip permissions
    checks += auto_approve_plan_checks(config)  # 041
    checks += pair_checks(config)  # 031 Task 14
    checks += connector_checks(config)  # Connectors Task 8
    # M4S final fix D: only for repos with workflows at the default branch.
    if (ci := _ci_secrets(config)) is not None:
        checks.append(ci)
    # end M4S final fix D
    return checks


# --- egress (server: spec §5.3, §5.4; laptop: §5.5) ---------------------------


def _socket_state(run: Runner, unit: str) -> str:
    """`systemctl is-active`'s word (egress_cli.socket_state, through run)."""
    words = run([SYSTEMCTL, "is-active", unit]).stdout.split()
    return words[0][:32] if words else "unknown"


def _egress_namespaces(
    config: Config, run: Runner, security: SecurityHost
) -> tuple[Check, list[Any] | None]:
    name = "egress namespaces"
    try:
        rows = egress_cli.namespace_status(
            config,
            installed_dir=security.installed_dir,
            netns_dir=security.netns_dir,
            is_active=lambda unit: _socket_state(run, unit),
        )
        gone = egress_cli.unwanted(config, security.installed_dir)
    except ValueError as exc:  # a delivery repo's alias names no namespace
        return Check(name, False, str(exc)), None
    left = "".join(f"; no longer wanted: {ns} (left in place)" for ns in gone)
    bad = [
        f"{r.ns}: {r.problem}" if r.problem else f"{r.ns}: proxy socket {r.socket}"
        for r in rows
        if not r.ok
    ]
    if bad:
        fix = f"fix: switchboard egress render && {egress_cli.setup_command(config)}"
        return Check(name, False, f"{'; '.join(bad)}{left}; {fix}"), rows
    spaces = ", ".join(r.ns for r in rows)
    return Check(
        name, True,
        f"{spaces}: installed, hosts as `switchboard egress render` writes them, "
        f"proxy sockets active{left}",
    ), rows  # fmt: skip


def _probe_fix(config: Config, ns: str, key: str | None, text: str) -> str:
    if key == "allowed_connect":
        hosts = egress_render.namespaces_for(config).get(ns, ())
        if "got '403'" in text and PROBE_HOST not in hosts:
            return (
                f"{PROBE_HOST} is not in egress.model_hosts, and the probe uses it "
                "as its allowed host (it cannot read the hosts file): add it back "
                "to egress.model_hosts.claude, then render and run egress-setup"
            )
        return (
            f"the proxy of {ns} did not tunnel {PROBE_HOST}: check `systemctl "
            f"status switchboard-egress@{ns}.socket` and that proxy's journal"
        )
    if key == "denied_connect":
        return (
            f"the proxy of {ns} tunnelled a host nobody listed: its hosts file is "
            "not the rendered one; run `switchboard egress render`, then egress-setup"
        )
    if key in ("direct_tcp", "udp_dns", "resolver"):
        return (
            f"{ns} has a way out besides its proxy; it must have no interface but "
            f"lo (`ip -n {ns} addr`): restart switchboard-netns@{ns}.service, then "
            "run egress-setup"
        )
    # M4S final fix B (C2)
    if key in ("dbus_socket", "resolved_socket"):
        return (
            f"a host daemon answers over its Unix socket inside {ns} (a name "
            "resolved through it leaves the host): install the current "
            "deploy/sb-netns-exec and deploy/egress-probe in "
            "/usr/local/libexec/switchboard (the launcher masks /run in a "
            "private mount namespace)"
        )
    # end M4S final fix B
    argv = " ".join(egress_cli.probe_argv(ns))
    return f"run `{argv}` as root and fix what it says"


def _egress_probe(config: Config, run: Runner, rows: list[Any] | None) -> Check:
    """Spec §13: per namespace, `sb-netns-exec <ns> probe --` as root; its
    JSON line must show the namespace sealed (egress_cli.probe_problems)."""
    name = "egress probe"
    if rows is None:
        return Check(
            name, False,
            "not run: the egress namespaces cannot be named (see `egress "
            "namespaces`)",
        )  # fmt: skip
    problems: list[str] = []
    fixes: list[str] = []
    sealed: list[str] = []
    for r in rows:
        if r.problem is not None:
            problems.append(f"{r.ns}: not probed (not ready: see `egress namespaces`)")
            continue
        res = run(egress_cli.probe_argv(r.ns))
        if res.returncode != 0:
            problems.append(f"{r.ns}: the probe did not run ({_reason(res)})")
            fixes.append(_probe_fix(config, r.ns, None, ""))
            continue
        found = egress_cli.probe_problems(res.stdout)
        if not found:
            sealed.append(r.ns)
        for text in found:
            key = next(
                (
                    k
                    for k, what in egress_cli.PROBE_CHECKS.items()
                    if text.startswith(f"{what}:")
                ),
                None,
            )
            problems.append(f"{r.ns} {key}: {text}" if key else f"{r.ns}: {text}")
            fixes.append(_probe_fix(config, r.ns, key, text))
    if problems:
        fix = "; ".join(dict.fromkeys(fixes)) or "fix the namespaces first"
        return Check(name, False, f"{'; '.join(problems)}; fix: {fix}")
    return Check(
        name, True,
        f"{', '.join(sealed)}: CONNECT {PROBE_HOST} 200, example.com 403; direct "
        "TCP, UDP 53 and name resolution blocked"
        # M4S final fix B (C2)
        "; the D-Bus and systemd-resolved sockets masked",
    )  # fmt: skip


def _egress_backstop(
    config: Config, run: Runner, uid_of: Callable[[str], int]
) -> Check:
    """Spec §5.3: `meta skuid { workers } oif != "lo" drop` is loaded, so a
    worker process in the host namespace reaches loopback only; (M4S final
    fix B) and the loopback drops (`meta l4proto != tcp`, `tcp dport !=
    3128`), so only TCP to the proxy port. `nft list` may print a user by
    name (quoted or not) or by uid."""
    name = "egress backstop"
    s = config.settings
    users = list(dict.fromkeys(u for u in (s.worker_user, s.codex_worker_user) if u))
    want = ", ".join(users)
    fix = f"fix: nft -f {NFT_FILE} (deploy/switchboard.nft)"
    res = run([NFT, "list", "table", "inet", "switchboard"])
    if res.returncode != 0:
        return Check(
            name, False,
            f"the nftables table inet switchboard is not loaded ({_reason(res)}): "
            f"nothing stops {want} reaching the network from the host namespace; "
            f"{fix}",
        )  # fmt: skip
    patterns = []
    for user in users:
        alternatives = [re.escape(user)]
        with contextlib.suppress(KeyError, TypeError, ValueError):
            alternatives.append(str(int(uid_of(user))))
        patterns.append(
            re.compile(r'(?<![\w.-])"?(?:' + "|".join(alternatives) + r')"?(?![\w.-])')
        )
    # M4S final fix B: loopback is closed too, but for TCP to the proxy port
    # (was: the oif rule alone passed, and loopback stayed open).
    off_lo = lo_other = lo_tcp = False
    for line in res.stdout.splitlines():
        words = line.split()
        if "skuid" not in words or "drop" not in words:
            continue
        if not all(p.search(line) for p in patterns):
            continue
        off_lo = off_lo or bool(_OIF_LO.search(line))
        lo_other = lo_other or bool(_L4_NOT_TCP.search(line))
        lo_tcp = lo_tcp or bool(_DPORT_NOT_PROXY.search(line))
    if off_lo and lo_other and lo_tcp:
        return Check(
            name, True,
            f"loaded: {want} reach only 127.0.0.1:{PROXY_PORT} (TCP) from the "
            'host namespace (meta skuid ... oif != "lo" drop, meta l4proto != '
            f"tcp drop, tcp dport != {PROXY_PORT} drop)",
        )  # fmt: skip
    if off_lo:
        return Check(
            name, False,
            f"loaded, but loopback is open: {want} reach every local service "
            "from the host namespace, systemd-resolved's stub (127.0.0.53:53) "
            "included, which resolves any name (a way out); the current "
            "deploy/switchboard.nft drops all but TCP to port "
            f"{PROXY_PORT} on lo; {fix}",
        )  # fmt: skip
    # end M4S final fix B
    return Check(
        name, False,
        f"no rule drops what {want} send out of the host namespace (`meta skuid "
        f'{{ {want} }} oif != "lo" drop`): a hop without its namespace, a launcher '
        f"bug or the check-worker would reach the network; {fix}",
    )  # fmt: skip


def _laptop_egress(config: Config) -> Check:
    if config.settings.egress.mode == "off":
        return Check("egress", True, LAPTOP_EGRESS_OFF, warn=True)
    return Check("egress", True, LAPTOP_EGRESS, warn=True)


def _upload_hosts(config: Config) -> Check:
    """Spec §5.6 (S11): an allowed host is reachable for any purpose."""
    name = "upload-capable hosts"
    s = config.settings
    found = [
        f"every role can upload to {h} (egress.model_hosts) with any token it has "
        "or finds"
        for h in s.egress.all_model_hosts()
        if h in UPLOAD_CAPABLE
    ]
    # M4S final fix B (P4): on a server the list never reaches the namespace
    # proxy (was: the laptop text in both modes).
    if s.worker_user:
        found += [
            f"{h} is in sandbox.network_allowed_domains, which does not reach the "
            "namespace proxy on a server (no builder uploads to it there); move it "
            "to the egress.hosts of the repos that need it and empty the list"
            for h in s.sandbox.network_allowed_domains
            if h in UPLOAD_CAPABLE
        ]
    else:
        found += [
            f"every builder can upload to {h} (sandbox.network_allowed_domains) "
            "with any token it has or finds"
            for h in s.sandbox.network_allowed_domains
            if h in UPLOAD_CAPABLE
        ]
    # end M4S final fix B
    found += [
        f"builders of {repo.alias} can upload to {h} with any token they have or find"
        for repo in config.repos
        for h in repo.egress.hosts
        if h in UPLOAD_CAPABLE
    ]
    if found:
        return Check(name, True, f"{'; '.join(found)}; {UPLOAD_FIX}", warn=True)
    return Check(
        name, True,
        f"no repo or model host takes uploads ({', '.join(sorted(UPLOAD_CAPABLE))})",
    )  # fmt: skip


def _sandbox_domains(config: Config) -> Check:
    """Spec §12: network_allowed_domains reaches every builder of every repo.
    Local binding: sandbox.allow_local_binding is reported here, as a WARN."""
    check = _sandbox_domains_only(config)
    # Local binding
    if config.settings.sandbox.allow_local_binding:
        return Check(
            check.name, check.ok,
            f"{check.detail}; sandbox.allow_local_binding is on: sandboxed "
            "commands may listen on localhost ports (macOS only), so any "
            "local process can connect to what they serve; no outbound host "
            "is added. fix: set it false unless runs need a local server",
            warn=True,
        )  # fmt: skip
    # end local binding
    return check


def _sandbox_domains_only(config: Config) -> Check:
    name = "sandbox domains"
    extra = config.settings.sandbox.network_allowed_domains
    # M4S final fix B (P4): on a server the namespace proxy allows the model
    # hosts and the repo's egress.hosts only; this list never reaches it.
    if extra and config.settings.worker_user:
        return Check(
            name, True,
            f"sandbox.network_allowed_domains lists {', '.join(extra)}, but on a "
            "server it does not reach the namespace proxy: a builder's proxy "
            "allows the model hosts and its repo's egress.hosts only, so these "
            "hosts get 403. fix: move each host to the egress.hosts of the repos "
            "that need it and empty the list, then `switchboard egress render` "
            f"and `{egress_cli.setup_command(config)}`",
            warn=True,
        )  # fmt: skip
    # end M4S final fix B
    if extra:
        return Check(
            name, True,
            f"sandbox.network_allowed_domains adds {', '.join(extra)} to every "
            "builder run of every repo; prefer per-repo egress.hosts. fix: move "
            "each host to the egress.hosts of the repos that need it and empty "
            "the list",
            warn=True,
        )  # fmt: skip
    return Check(
        name, True,
        "sandbox.network_allowed_domains is empty: a builder gets its own repo's "
        "egress.hosts only",
    )  # fmt: skip


# M4S final fix B (P4)
def _egress_hosts(config: Config) -> list[Check]:
    """One line per delivery repo (a builder namespace): a WARN when its
    egress.hosts is empty, so its builders reach the model hosts only and
    installing dependencies fails."""
    server = bool(config.settings.worker_user)
    then = (
        f", then `switchboard egress render` and `{egress_cli.setup_command(config)}`"
        if server
        else ""
    )
    lines = []
    for repo in config.repos:
        if not egress_render.has_builder_namespace(repo):
            continue
        name = f"egress hosts {repo.alias}"
        if repo.egress.hosts:
            listed = ", ".join(repo.egress.hosts)
            detail = f"builders of {repo.alias} reach {listed} besides the model hosts"
            lines.append(Check(name, True, detail))
            continue
        detail = (
            f"{repo.alias} is a delivery repo but its egress.hosts is empty: "
            "its builders reach the model hosts only, so installing "
            "dependencies (pip, npm, cargo) fails. fix: add the exact hosts its "
            "builds need (a package registry, better a read-only mirror) to "
            f"the egress.hosts of {repo.alias} in repos.yaml{then}"
        )
        lines.append(Check(name, True, detail, warn=True))
    return lines


# Claude's Linux Bash sandbox blocks new Unix sockets (socket(AF_UNIX)) only
# through its seccomp helper, apply-seccomp. The CLI (2.1.28x) looks for it
# under a global npm install of @anthropic-ai/sandbox-runtime (`npm root -g`,
# /usr/lib/node_modules, /usr/local/lib/node_modules, the user's ~/.npm and
# ~/.npm-global lib dirs) and only logs when it is missing; sandboxed
# commands then reach every Unix socket they can see. Tests replace the
# roots, the architecture and the stat.
SECCOMP_ROOTS = ("/usr/lib/node_modules", "/usr/local/lib/node_modules")
SECCOMP_HOME_ROOTS = (".npm/lib/node_modules", ".npm-global/lib/node_modules")
SECCOMP_REL = "@anthropic-ai/sandbox-runtime/vendor/seccomp/{arch}/apply-seccomp"
SECCOMP_FIX = (
    "npm install -g @anthropic-ai/sandbox-runtime (as root, so the helper is "
    "root-owned under /usr/lib/node_modules or /usr/local/lib/node_modules)"
)


def seccomp_arch() -> str | None:
    """The CLI's name for this machine's architecture, or None (no helper)."""
    import platform

    machine = platform.machine().lower()
    return {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(
        machine
    )


def stat_helper(path: str) -> os.stat_result:
    """stat() of a seccomp helper (follows symlinks: the real file)."""
    return os.stat(path)


def _claude_seccomp(config: Config, security: "SecurityHost") -> Check:
    name = "claude seccomp helper"
    arch = seccomp_arch()
    if arch is None:
        return Check(
            name, True,
            "no apply-seccomp build exists for this architecture (x64 and arm64 "
            "only): Claude's Bash sandbox runs without its Unix socket filter; "
            "the launcher's mask of the host's daemon sockets is the only guard",
            warn=True,
        )  # fmt: skip
    roots = [Path(r) for r in SECCOMP_ROOTS]
    user = config.settings.worker_user
    with contextlib.suppress(KeyError, OSError, TypeError):
        home = security.home_of(user)
        roots += [home / rel for rel in SECCOMP_HOME_ROOTS]
    rel = SECCOMP_REL.format(arch=arch)
    for root in roots:
        path = root / rel
        if not path.is_file():
            continue
        try:
            st = stat_helper(str(path))
        except OSError:
            continue
        if st.st_uid != 0 or st.st_mode & 0o022:
            return Check(
                name, True,
                f"the CLI uses {path}, owned by uid {st.st_uid} or group/world-"
                "writable: the worker can replace it with one that filters "
                f"nothing; fix: {SECCOMP_FIX}, then remove that copy",
                warn=True,
            )  # fmt: skip
        return Check(
            name, True,
            f"{path}: Claude's Bash sandbox blocks new Unix sockets (seccomp)",
        )  # fmt: skip
    looked = ", ".join(str(r) for r in roots)
    return Check(
        name, True,
        f"apply-seccomp ({arch}) not found under {looked}: Claude's Bash sandbox "
        "then runs without its Unix socket filter (the CLI only logs it), so "
        "sandboxed commands reach every Unix socket they can see (the launcher "
        "masks the host's daemon sockets under /run, not those elsewhere). A CLI "
        "build that embeds the helper needs none (live checklist L26 tells). "
        f"fix: {SECCOMP_FIX}",
        warn=True,
    )  # fmt: skip


# end M4S final fix B


def _validation_network(config: Config) -> Check:
    """Spec §5.7: validation runs offline; `network: true` is refused."""
    name = "validation network"
    with_validation = [r for r in config.repos if r.validation is not None]
    # fullaccess: a full-access repo's validation runs online, unsandboxed
    online = [r.alias for r in with_validation if repo_full_access(config, r.alias)]
    with_validation = [r for r in with_validation if r.alias not in online]
    if online:
        offline = _validation_network_offline(with_validation)
        note = (
            f"full access (online, unsandboxed, your environment): {', '.join(online)}"
        )
        detail = f"{offline.detail}; {note}" if with_validation else note
        return Check(name, offline.ok, detail, warn=offline.warn)
    return _validation_network_offline(with_validation)


def _validation_network_offline(with_validation: list[Any]) -> Check:
    """`_validation_network` for the repos that validate offline."""
    name = "validation network"
    # end fullaccess
    net = [(r.alias, network_commands(r.validation)) for r in with_validation]
    listed = [f"{alias} ({', '.join(names)})" for alias, names in net if names]
    old = [
        f"{r.alias} sets validation.{key}"
        for r in with_validation
        for key in ("macos_network", "linux_network")
        if getattr(r.validation, key)
    ]
    unused = (
        f"{'; '.join(old)}, UNUSED since M4S (validation is always offline) and ignored"
        if old
        else ""
    )
    if listed:
        detail = (
            f"network: true in {'; '.join(listed)}: validation runs offline, so "
            f"deliveries of these repos are refused; fix: {NETWORK_REFUSED}"
        )
        return Check(name, False, f"{detail}; {unused}" if unused else detail)
    if unused:
        return Check(
            name, True, f"{unused}; fix: take them out of repos.yaml", warn=True
        )
    if not with_validation:
        return Check(name, True, "no repo has a validation block")
    return Check(name, True, "every validation command runs offline")


# --- credentials (server: spec §7.1; laptop: §7.3) --------------------------------


def _git_credential_settings(path: Path, run: Runner) -> list[str]:
    """`credential.*` settings in one git config file, counted, never shown
    (a URL key can carry a token). Links and special files are not read."""
    if not os.path.lexists(path):
        return []
    if os.path.islink(path):
        return [f"{path} is a symbolic link (not read)"]
    if not path.is_file():
        return [f"{path} is not a regular file (not read)"]
    res = run(
        ["git", "config", "--file", str(path), "--name-only", "--get-regexp",
         r"^credential\."]
    )  # fmt: skip
    if res.returncode == 1:
        return []
    if res.returncode == 0:
        count = len([ln for ln in res.stdout.splitlines() if ln.strip()])
        return [f"{path} sets {count} credential.* setting(s)"]
    return [f"git cannot read {path} (exit {res.returncode})"]


def _rc_agent(path: Path) -> list[str]:
    """A shell rc that sets SSH_AUTH_SOCK or starts ssh-agent (outside a
    comment). O_NONBLOCK: a planted FIFO must not hang doctor."""
    if not os.path.lexists(path):
        return []
    if os.path.islink(path):
        return [f"{path} is a symbolic link (not read)"]
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        return [f"{path} cannot be read ({exc.strerror})"]
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return [f"{path} is not a regular file (not read)"]
        data = os.read(fd, MAX_RC_BYTES)
    except OSError as exc:
        return [f"{path} cannot be read ({exc.strerror})"]
    finally:
        os.close(fd)
    for line in data.decode("utf-8", "replace").splitlines():
        code = line.split("#", 1)[0]
        if "SSH_AUTH_SOCK" in code or "ssh-agent" in code:
            return [f"{path} sets SSH_AUTH_SOCK (or starts ssh-agent)"]
    return []


def _home_credentials(home: Path, run: Runner) -> list[str]:
    found: list[str] = []
    ssh = home / ".ssh"
    if os.path.islink(ssh):
        found.append(f"{ssh} is a symbolic link")
    elif ssh.is_dir():
        try:
            names = sorted(os.listdir(ssh))
        except OSError as exc:
            found.append(f"{ssh} cannot be listed ({exc.strerror})")
        else:
            found += [str(ssh / n) for n in names if n != "known_hosts"][:10]
    elif os.path.lexists(ssh):
        found.append(f"{ssh} is not a directory")
    found += [
        str(home / rel)
        for rel in WORKER_CREDENTIAL_PATHS
        if os.path.lexists(home / rel)
    ]
    for rel in WORKER_GIT_CONFIGS:
        found += _git_credential_settings(home / rel, run)
    for rel in WORKER_RC_FILES:
        found += _rc_agent(home / rel)
    return found


def _worker_credentials(config: Config, run: Runner, security: SecurityHost) -> Check:
    """Spec §7.1: workers authenticate to nothing but their model provider."""
    name = "worker credentials"
    s = config.settings
    users = list(dict.fromkeys(u for u in (s.worker_user, s.codex_worker_user) if u))
    found: list[str] = []
    for user in users:
        try:
            home = security.home_of(user)
        except KeyError:
            found.append(f"no such user: {user} (create it: deploy/README.md)")
            continue
        found += _home_credentials(home, run)
    found += _git_credential_settings(security.system_gitconfig, run)
    if found:
        return Check(
            name, False,
            f"{'; '.join(found[:20])}; fix: as root, move each one aside, out of "
            "the worker's home (keep it, never delete it): workers authenticate "
            "to nothing but their model provider, through their account dir",
        )  # fmt: skip
    return Check(
        name, True,
        f"{', '.join(users)}: no SSH key, credential file, git credential setting "
        f"or SSH agent in their homes or {security.system_gitconfig}",
    )  # fmt: skip


def _origin_host(repo: Any) -> str | None:
    """The host of the repo's remote.origin.url (https, ssh or scp form)."""
    try:
        url = worktrees._run_git(
            repo.path,
            ["config", "--local", "--no-includes", "--get", "remote.origin.url"],
        ).strip()
    except (worktrees.WorktreeError, OSError):
        return None
    if "://" in url:
        host = urlsplit(url).hostname
    else:
        m = _SCP_HOST.match(url)
        host = m[1] if m else None
    return host.lower().rstrip(".") if host else None


def _git_hosts_listed(config: Config) -> list[tuple[str, str]]:
    """(alias, host) for each git host a builder of the repo may reach."""
    extra = list(config.settings.sandbox.network_allowed_domains)
    listed: list[tuple[str, str]] = []
    for repo in config.repos:
        hosts = list(dict.fromkeys([*repo.egress.hosts, *extra]))
        if not hosts:
            continue
        git_hosts = set(GIT_HOSTS)
        if (origin := _origin_host(repo)) is not None:
            git_hosts.add(origin)
        listed += [(repo.alias, h) for h in hosts if h in git_hosts]
    return listed


def _helper_kind(value: str) -> str:
    """What a helper is, never its value (an argument may hold a path or a
    secret): a credential-store helper by name, anything else generically."""
    words = value.split()
    base = Path(words[0]).name.removeprefix("git-credential-") if words else ""
    if base in STORE_HELPERS:
        return f"the {base} credential helper"
    return "a credential helper"


def _git_credential_helper(config: Config, run: Runner) -> Check:
    """Spec §7.3: build runs reset every helper; on a laptop the operator's
    own helper (the Keychain) stays reachable to a determined command, which
    matters once a repo lets builders reach a git host."""
    name = "git credential helper"
    pairs = worktrees.BUILD_GIT_CONFIG
    if not pairs or pairs[-1] != ("credential.helper", ""):
        return Check(
            name, False,
            "the build runs' git pin no longer ends with the `credential.helper=` "
            "reset (core/worktrees.BUILD_GIT_CONFIG): a builder's git would answer "
            "with your credentials; fix: restore the reset (M4S Task 8)",
        )  # fmt: skip
    listed = _git_hosts_listed(config)
    if not listed:
        return Check(
            name, True,
            "no repo lists a git host in egress.hosts; build runs also reset "
            "every credential helper (credential.helper=)",
        )  # fmt: skip
    env = [f"GIT_CONFIG_COUNT={len(pairs)}"]
    for i, (key, value) in enumerate(pairs):
        env += [f"GIT_CONFIG_KEY_{i}={key}", f"GIT_CONFIG_VALUE_{i}={value}"]
    res = run(
        [ENV, *env, "git", "config", "-z", "--get-regexp", r"^credential\..*helper$"]
    )
    if res.returncode not in (0, 1):
        return Check(
            name, True,
            f"cannot list your git credential helpers (git exit {res.returncode}); "
            "build runs reset them (credential.helper=)",
            warn=True,
        )  # fmt: skip
    entries = [
        (key, value or None)
        for key, _, value in (e.partition("\n") for e in res.stdout.split("\0") if e)
    ]
    if not entries or entries[-1] != ("credential.helper", None):
        return Check(
            name, False,
            "git does not apply the build pin's `credential.helper=` reset last, "
            "so a builder's git may use your helpers; fix: upgrade git",
        )  # fmt: skip
    helpers = [value for _, value in entries[:-1] if value]
    if not helpers:
        return Check(
            name, True,
            "no credential helper is configured; build runs reset it anyway",
        )  # fmt: skip
    kinds = ", ".join(sorted({_helper_kind(v) for v in helpers}))
    where = "; ".join(f"{alias} lists {host}" for alias, host in listed)
    return Check(
        name, True,
        f"your git uses {kinds} and {where} in egress.hosts: build runs reset the "
        "helper (credential.helper=), but a determined command can still ask it "
        "(`git -c credential.helper=...`, `security`); fix: remove the host from "
        "the repo's egress.hosts, or the helper from your git config",
        warn=True,
    )  # fmt: skip


# --- MCP (spec §6.3) ------------------------------------------------------------


def _read_account_toml(path: Path) -> dict[str, Any] | None:
    """A Codex account's config.toml (None: there is none). ValueError with
    a reason that never quotes the file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(
            f"cannot be read ({exc.strerror}); run doctor as root"
        ) from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("is not a regular file")
        raw = os.read(fd, MAX_ACCOUNT_TOML + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_ACCOUNT_TOML:
        raise ValueError(f"is larger than {MAX_ACCOUNT_TOML // 1024} KiB")
    try:
        return tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise ValueError("is not valid TOML") from None


def _codex_account_mcp(config: Config) -> tuple[Check | None, dict[str, Any]]:
    """Spec §6.3 (INFO, printed as a PASS): per Codex account, the MCP
    servers of its own config.toml, which every run turns off (Task 12).
    Also the account's `config/read`-like view for the evaluator, by
    CODEX_HOME. No line without a Codex account."""
    from switchboard.core.mcp_pins import q
    from switchboard.runtimes.codex import mcp_overrides

    name = "codex account mcp"
    accounts = [a for a in config.accounts if a.provider == "codex"]
    if not accounts:
        return None, {}
    parts: list[str] = []
    problems: list[str] = []
    views: dict[str, Any] = {}
    for a in accounts:
        path = a.config_dir / "config.toml"
        try:
            data = _read_account_toml(path)
            if data is None:
                parts.append(f"{a.alias}: none")
                continue
            view = {
                "config": data,
                "layers": [{"name": {"type": "user", "file": str(path)},
                            "config": data}],
            }  # fmt: skip
            off = sorted(mcp_overrides(view))
        except ValueError as exc:
            reason = str(exc) if str(exc).startswith(("is ", "cannot")) else (
                "has malformed mcp_servers"
            )  # fmt: skip
            problems.append(f"{a.alias}: {path} {reason}")
            continue
        views[str(a.config_dir)] = view
        if off:
            shown = ", ".join(q(n) for n in off[:20])
            parts.append(f"{a.alias}: {shown} turned off for every run")
        else:
            parts.append(f"{a.alias}: none")
    if problems:
        return Check(
            name, True,
            f"{'; '.join(problems + parts)}; Codex runs still turn off every "
            "server their config/read shows (fix the file to see them here)",
            warn=True,
        ), views  # fmt: skip
    return Check(
        name, True,
        f"MCP servers of each Codex account's own config.toml: {'; '.join(parts)}",
    ), views  # fmt: skip


class _ReadOnlyDb:
    """`core.conn` for the read helpers (mcp_pins.live_pins,
    worktrees.guard_row): the daemon's database opened read-only."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn


# The note a line carries when the daemon's -wal holds writes the database
# file does not (see `_read_only_db`).
WAL_NOTE = "the newest writes are not shown"


def _read_only_db(path: Path) -> _ReadOnlyDb | None:
    """None when there is no database yet. sqlite3.Error when it cannot be
    opened (an error may also come at the first query).

    Opened `mode=ro&immutable=1`: a plain `mode=ro` open of a WAL-mode
    database whose daemon is stopped makes SQLite create `-wal` and `-shm`
    next to it, owned by whoever runs doctor (often root), and the daemon
    then cannot open its own database. `immutable=1` never creates or reads
    them, so it also cannot see writes still in a live `-wal`
    (`_wal_note`)."""
    if not path.is_file():
        return None
    conn = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return _ReadOnlyDb(conn)


def _wal_note(path: Path) -> str:
    """WAL_NOTE when `path` has a non-empty `-wal` (the daemon is running,
    or stopped with writes not yet merged), else "": the read above cannot
    see those writes."""
    try:
        live = path.with_name(path.name + "-wal").stat().st_size > 0
    except OSError:
        return ""
    return WAL_NOTE if live else ""


def _mcp_pins(config: Config) -> Check:
    """Spec §6.3: every server an allow_mcp repo defines at its default
    branch is pinned and still matches (what a run start would refuse)."""
    from switchboard.core import mcp_pins as mp

    name = "mcp pins"
    repos = [r for r in config.repos if r.allow_mcp]
    if not repos:
        return Check(
            name, True,
            "no repo sets allow_mcp: no repo MCP server loads (Claude runs are "
            "strict, Codex turns every server off)",
        )  # fmt: skip
    readers = {"claude": mp.read_claude_defs_at, "codex": mp.read_codex_defs_at}
    path = config.settings.db_path
    good: list[str] = []
    problems: list[str] = []
    db: _ReadOnlyDb | None = None
    read_db = False  # a repo with servers needed the database
    try:
        for repo in repos:
            fix = f"switchboard repo mcp-pin {repo.alias}"
            try:
                ref, sha = mp.default_rev(repo)
                found = {rt: readers[rt](repo, sha) for rt in mp.RUNTIMES}
            except (ValueError, worktrees.WorktreeError) as exc:
                problems.append(
                    f"{repo.alias}: its MCP servers at the default branch cannot "
                    f"be read ({str(exc)[:200]})"
                )
                continue
            total = sum(len(d) for d in found.values())
            if not total:
                good.append(f"{repo.alias}: no MCP server at {ref}")
                continue
            read_db = True
            if db is None:
                try:
                    db = _read_only_db(path)
                except sqlite3.Error as exc:
                    problems.append(f"the database {path} cannot be opened ({exc})")
                    break
            if db is None:
                problems.append(
                    f"{repo.alias}: no database at {path} yet, so nothing is "
                    f"pinned; fix: start the daemon once, then `{fix}`"
                )
                continue
            before = len(problems)
            for rt, defs in found.items():
                if not defs:
                    continue
                try:
                    roots = mp.forbidden_roots(config)
                    mp.check(db, repo.alias, rt, defs, roots, base=repo.path)  # type: ignore[arg-type]
                except mp.McpRefused as exc:
                    problems.append(f"{exc.reason}; fix: {exc.fix}")
                except sqlite3.Error as exc:
                    problems.append(
                        f"the pins in {path} cannot be read ({exc}); fix: restart "
                        "the daemon (it runs migration 8)"
                    )
            if len(problems) == before:
                good.append(f"{repo.alias}: {total} server(s) pinned and matching")
    finally:
        if db is not None:
            db.conn.close()
    wal = _wal_note(path) if read_db else ""
    note = [wal] if wal else []
    if problems:
        return Check(name, False, "; ".join(problems + good + note))
    return Check(name, True, "; ".join(good + note))


# 049 Task 11: MCP servers installed from chat (spec §10) -------------------------


def _scope_hosts(config: Config, scope: str) -> frozenset[str] | None:
    """The hosts the scope's sessions reach on a server (None: no namespace,
    a laptop; the CLI reaches what it reaches)."""
    from switchboard.core import mcp_installs as mi
    from switchboard.runtimes.egress import plan_for

    kind, repo = mi.parse_scope(scope)
    try:
        if kind == "orchestrator":
            on = config.settings.connectors.on("claude")
            plan = plan_for("read_only", None, config, connectors=on)
        elif kind == "builders":
            plan = plan_for("build", repo, config)
        else:
            plan = plan_for("read_only", repo, config)
    except Exception:  # an unknown alias, a namespace that cannot be named
        return frozenset()
    return frozenset(plan.hosts) if plan.mode == "netns" else None


def _reaches(host: str, hosts: frozenset[str]) -> bool:
    return any(host == h or host.endswith("." + h.lstrip("*.")) for h in hosts)


def _mcp_installs(config: Config) -> list[Check]:
    """Every active install's pin is live and matches its definition, values
    and files now (what the next session open would refuse). On a server, a
    WARN names each url server's host its scope's namespace does not allow.
    Read-only; no line at all while nothing is installed."""
    from urllib.parse import urlsplit

    from switchboard.core import mcp_installs as mi
    from switchboard.core import mcp_pins as mp

    name = "mcp installs"
    path = config.settings.db_path
    try:
        db = _read_only_db(path)
    except sqlite3.Error as exc:
        why = f"the database {path} cannot be opened ({exc})"
        return [Check(name, True, why, warn=True)]
    if db is None:
        return []
    try:
        try:
            rows = mi.list_installs(db, {"active"})  # type: ignore[arg-type]
        except sqlite3.Error:
            return []  # before migration 33: nothing installed
        if not rows:
            return []
        roots = mp.forbidden_roots(config)
        good: list[str] = []
        problems: list[str] = []
        far: list[str] = []
        for row in rows:
            label = f"{row.scope} {row.name}"
            try:
                d = mi.server_def(config, row)
            except PermissionError:
                problems.append(
                    f"{label}: its values cannot be read by this user; run doctor "
                    "as the daemon's user"
                )
                continue
            pin = mp.live_pins(db, row.scope, "claude").get(row.name)  # type: ignore[arg-type]
            what = mp._mismatch(pin, d, roots, None)
            if what is not None:
                problems.append(f"{label} {what}; fix: {mi.FIX}")
                continue
            tools = len(row.tools or ())
            when = (pin.pinned_at if pin else row.answered_at or "")[:10]
            good.append(f"{label}: {tools} tools, pinned {when}")
            if d.url and config.settings.worker_user:
                hosts = _scope_hosts(config, row.scope)
                host = (urlsplit(d.url).hostname or "").lower()
                if hosts is not None and not _reaches(host, hosts):
                    far.append(f"{label} ({host})")
    finally:
        db.conn.close()
    wal = _wal_note(path)
    out = [
        Check(name, not problems, "; ".join(problems + good + ([wal] if wal else [])))
    ]
    if far:
        out.append(
            Check(
                "mcp installs egress",
                True,
                "the scope's namespace does not allow the host of "
                + ", ".join(far)
                + "; its sessions cannot reach it (add the host to that scope's "
                "egress; a card-approved host list is a follow-up)",
                warn=True,
            )
        )
    return out


# end 049 Task 11


# --- the laptop .git/config guard (spec §8) ----------------------------------------


def _git_config_guard(config: Config) -> Check:
    """What the Task 13 guard would refuse now, read-only: `unrecorded` is a
    WARN (the daemon records it at its next start or first use)."""
    name = "git config guard"
    path = config.settings.db_path
    try:
        db = _read_only_db(path)
    except sqlite3.Error as exc:
        return Check(name, True, f"the database {path} cannot be opened ({exc})",
                     warn=True)  # fmt: skip
    if db is None:
        return Check(
            name, True,
            f"no database at {path} yet: the daemon records each repo's "
            ".git/config at its first start",
            warn=True,
        )  # fmt: skip
    fails: list[str] = []
    warns: list[str] = []
    wal = _wal_note(path)
    note = [wal] if wal else []
    try:
        for repo in config.repos:
            try:
                refusal = worktrees.git_config_refusal(db, repo, config)  # type: ignore[arg-type]
            except sqlite3.Error as exc:
                return Check(
                    name, True,
                    f"the recorded guards in {path} cannot be read ({exc}); fix: "
                    "restart the daemon (it runs migration 8)"
                    + (f"; {wal}" if wal else ""),
                    warn=True,
                )  # fmt: skip
            if refusal is None:
                continue
            # fullaccess: the gate only warns there (but what git cannot use)
            if repo_full_access(config, repo.alias) and refusal.kind not in (
                worktrees.STILL_REFUSED
            ):
                warns.append(f"{repo.alias} (full access, warns only): {refusal}")
                continue
            # end fullaccess
            (warns if refusal.kind == "unrecorded" else fails).append(str(refusal))
    finally:
        db.conn.close()
    if fails:
        return Check(name, False, "; ".join(fails + warns + note))
    if warns:
        return Check(name, True, "; ".join(warns + note), warn=True)
    recorded = f"{len(config.repos)} repo(s): .git/config is what Switchboard recorded"
    return Check(name, True, "; ".join([recorded, *note]))


# M4S final fix D (review Important 5, accepted risk; spec §18.1): CI runs
# the builder's code before a human merges. Core pushes `sb/<task>` to the
# repository itself and opens the PR there, so a workflow that runs on
# `push` (for that branch) or on `pull_request`/`pull_request_target` (to
# the default branch) runs that code with whatever secrets it uses. Doctor
# names those workflows at the default branch (a static parse, best effort).
CI_TRIGGERS = ("push", "pull_request", "pull_request_target")
SB_BRANCH = "sb/task"  # what Switchboard's branches look like
MAX_WORKFLOWS = 100
MAX_WORKFLOW_BYTES = 256 * 1024
_USES_SECRETS = re.compile(
    r"\$\{\{[^}]*\b(?:secrets\s*[.\[]|github\.token\b)|^\s*secrets\s*:\s*inherit\b",
    re.MULTILINE,
)
CI_GUIDANCE = (
    "CI runs the builder's commits before any human merges (an accepted "
    "risk): use required reviews, give secrets to `pull_request` workflows "
    "from forks only, and keep secrets in GitHub environments that need an "
    "approval"
)


def _glob(pattern: str) -> re.Pattern[str]:
    """A GitHub branch filter pattern (`*`, `**`, `?`, `+`, `[...]`)."""
    out, i = "", 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**", i):
            out, i = out + ".*", i + 2
            continue
        if c == "*":
            out += "[^/]*"
        elif c in "?+":
            out += c if out else re.escape(c)
        elif c == "[":
            end = pattern.find("]", i)
            if end < 0:
                out += re.escape(c)
            else:
                out, i = out + pattern[i : end + 1], end + 1
                continue
        else:
            out += re.escape(c)
        i += 1
    try:
        return re.compile(out)
    except re.error:
        return re.compile(re.escape(pattern))


def _runs_for(cfg: Any, branch: str) -> bool:
    """Whether a trigger's branch filters let `branch` through."""
    if not isinstance(cfg, dict):
        return True
    include = cfg.get("branches")
    exclude = cfg.get("branches-ignore")
    if include is None and exclude is None:
        return True
    if isinstance(exclude, list):
        return not any(_glob(str(p)).fullmatch(branch) for p in exclude)
    matched = False
    for p in include if isinstance(include, list) else [include]:
        p = str(p)
        if p.startswith("!"):
            matched = matched and not _glob(p[1:]).fullmatch(branch)
        elif _glob(p).fullmatch(branch):
            matched = True
    return matched


def workflow_secret_triggers(text: str, default_branch: str) -> list[str]:
    """The triggers (sorted) under which a workflow file runs the builder's
    commits with secrets: `push` of an `sb/<task>` branch, or a pull
    request to `default_branch`. ["unreadable"] when it is not YAML."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return ["unreadable"]
    if not isinstance(data, dict) or not _USES_SECRETS.search(text):
        return []
    on = data.get("on", data.get(True))  # YAML 1.1 reads a bare `on` as true
    if isinstance(on, str):
        on = {on: None}
    elif isinstance(on, list):
        on = {str(t): None for t in on}
    elif not isinstance(on, dict):
        return []
    found = []
    for trigger in CI_TRIGGERS:
        if trigger not in on:
            continue
        cfg = on[trigger]
        if trigger == "push":
            tags_only = isinstance(cfg, dict) and (
                ("tags" in cfg or "tags-ignore" in cfg)
                and "branches" not in cfg
                and "branches-ignore" not in cfg
            )
            if tags_only or not _runs_for(cfg, SB_BRANCH):
                continue
        elif not _runs_for(cfg, default_branch):
            continue
        found.append(trigger)
    return sorted(found)


def _ci_secrets(config: Config) -> Check | None:
    """`ci secrets`: WARN naming each workflow at a repo's default branch
    that runs Switchboard's branches with secrets; PASS when there are
    workflows and none does; no line when no repo has a workflow."""
    from switchboard.core import mcp_pins as mp
    from switchboard.workflow import gitops

    seen = False
    found: list[str] = []
    for repo in config.repos:
        try:
            _ref, sha = mp.default_rev(repo)
            listing = gitops._read(
                repo, "ls-tree", "-z", "--name-only", f"{sha}:.github/workflows"
            )
        except (ValueError, worktrees.WorktreeError):
            continue
        names = [
            n for n in listing.split("\0") if n.lower().endswith((".yml", ".yaml"))
        ]
        for n in names[:MAX_WORKFLOWS]:
            seen = True
            path = f".github/workflows/{n}"
            try:
                text = gitops.show_at(repo, sha, path, MAX_WORKFLOW_BYTES)
            except worktrees.WorktreeError:
                text = None
            triggers = (
                ["unreadable"]
                if text is None
                else workflow_secret_triggers(text, repo.default_branch)
            )
            if triggers:
                found.append(
                    f"{repo.alias}: {_printable(path)} ({', '.join(triggers)})"
                )
    if not seen:
        return None
    if not found:
        return Check(
            "ci secrets", True,
            "no workflow at a default branch runs Switchboard's branches with "
            "secrets (push of sb/*, or a pull request)",
        )  # fmt: skip
    shown = "; ".join(found[:20]) + (
        f" and {len(found) - 20} more" if len(found) > 20 else ""
    )
    return Check("ci secrets", True, f"{shown}. {CI_GUIDANCE}", warn=True)


# end M4S final fix D


# --- the Rule of Two (spec §9) --------------------------------------------------


def _legs_text(v: Any) -> str:
    """RoleVerdict.summary() plus the other legs' labels (never `captured`)."""
    text = v.summary()
    if v.legs is not None and v.violates():
        text += (
            f" (untrusted: {', '.join(v.legs.untrusted_input)}; sensitive: "
            f"{', '.join(v.legs.sensitive_access)})"
        )
    return text


def _rule_of_two(
    config: Config,
    security: SecurityHost,
    environ: Mapping[str, str] | None,
    views: dict[str, Any],
    stored: Sequence[Any] = (),  # yolo mode: the grants in force
) -> Check:
    """Task 15's evaluator over the options the real runtimes build for this
    config (capturing fakes: no CLI starts, no network), each Codex account
    judged with its own config.toml. FAILs on a role holding all three legs
    and on a role that could not be assessed."""
    from switchboard.security import probe

    name = "rule of two"
    assess = security.assess or probe.assess_sync

    def codex_view(spec: Any) -> Any:
        return views.get(str(spec.config_dir), probe.DEFAULT_CODEX_READ)

    try:
        extra = {"grants": tuple(stored)} if stored else {}  # yolo mode
        report = assess(config, codex_config_read=codex_view, environ=environ, **extra)
    except Exception as exc:  # the evaluator broke: no role is vouched for
        why = f"{type(exc).__name__}: {str(exc)[:160]}"
        return Check(
            name, False,
            f"the Rule-of-Two evaluator could not run ({why}), so no role is "
            "vouched for; fix: report it with this line",
        )  # fmt: skip
    bad = report.violations()  # 031 Task 14: Pair's dormant rows retired
    if bad:
        fix = (
            "fix: take away what `external` names (a web tool, an unpinned MCP "
            "server, a host outside egress.model_hosts and the repo's "
            "egress.hosts, an orchestrator tool that acts without a user "
            "message); a role that could not be assessed is no pass: fix the "
            "reason given"
        )
        if any(v.role == "orchestrator" for v in bad):
            fix += (
                "; until switchboard closes the orchestrator's gap, "
                "`orchestrator_enabled: false` turns it off"
            )
        return Check(
            name,
            False,
            f"{'; '.join(map(_legs_text, bad))}; {fix}"
            + _uncounted_text(report),  # 031 Task 10
        )
    # yolo mode: say which repos run Bash unasked (the evaluator counted it:
    # B grows, the builder's "operator answers asked calls" gate is gone).
    # Pair Task 20: inherited from switchboard.yaml too
    yolo = [r.alias for r in config.repos if repo_yolo(config, r.alias)]
    yolo += [f"grant {g.id}" for g in stored]
    yolo_note = (
        f"; yolo: {', '.join(yolo)} (requests run unasked there, inside the "
        "sandbox; still no role holds all three legs)"
        if yolo
        else ""
    )
    # end yolo mode
    if not report.verdicts:
        return Check(
            name, True,
            f"no role to assess (no account, no orchestrator){yolo_note}",
        )  # fmt: skip
    roles = (
        ", ".join(
            dict.fromkeys(
                f"{v.role}/{v.runtime}"
                for v in report.verdicts
                if not getattr(v, "unconfined", False)  # fullaccess: own part
                and not getattr(v, "unguarded", False)  # skip permissions: own part
                and not getattr(v, "uncounted", False)  # 031 Task 10: own part
            )
        )
        or "none"
    )  # fullaccess: every role may be a full-access one
    # M4S final fix A (product review): on a laptop the network limits the
    # evaluator reads are best effort (spec §10): the Claude Bash sandbox's
    # domains only; the CLIs, Codex and approved escapes are not confined.
    laptop = ""
    if not config.settings.worker_user:
        laptop = (
            "; laptop: network limits are best effort (the Claude Bash sandbox's "
            "domains only; the CLIs, Codex and approved escapes are not confined)"
        )
        # Local binding: say the accepted risk where the verdict is.
        if config.settings.sandbox.allow_local_binding:
            laptop += (
                "; local binding: accepted on this laptop "
                "(sandbox.allow_local_binding; a server still fails it)"
            )
        # end local binding
    # end M4S final fix A
    laptop += yolo_note  # yolo mode
    # fullaccess: named, never a FAIL (the per-repo WARN names the risk)
    unconfined = [
        f"{v.role}/{v.runtime} on {v.repo}"
        for v in report.verdicts
        if getattr(v, "unconfined", False)
    ]
    if unconfined:
        laptop += f"; not confined (full access): {', '.join(unconfined)}"
    # end fullaccess
    laptop += _unguarded_text(report)  # skip permissions
    laptop += _uncounted_text(report)  # 031 Task 10
    return Check(
        name, True,
        "no role holds all three legs (untrusted input, sensitive access, "
        f"external) over the options the runtimes build: {roles}{laptop}",
    )  # fmt: skip


# skip permissions: named, never a FAIL (the WARNs name the risk); the
# orchestrator is still counted (its wake gates are Core's) and named here
def _unguarded_text(report: Any) -> str:
    rows = [
        f"{v.role}/{v.runtime} on {v.repo}"
        for v in report.verdicts
        if getattr(v, "unguarded", False)
        and not getattr(v, "uncounted", False)  # named under "not counted"
    ]
    rows += [
        f"{v.role}/{v.runtime}"
        for v in report.verdicts
        if v.role == "orchestrator"
        and getattr(getattr(v.facts, "brain", None), "skip_permissions", False)
    ]
    if not rows:
        return ""
    return f"; not guarded (skip permissions): {', '.join(rows)}"


# end skip permissions


# 031 Task 10: the composed agents' rows while compose is off (judged and
# printed, never counted) or on a server (not run: config refuses compose).
def _uncounted_text(report: Any) -> str:
    rows = [v for v in report.verdicts if getattr(v, "uncounted", False)]
    if not rows:
        return ""
    return "; not counted: " + "; ".join(v.summary() for v in rows)


# end 031 Task 10


# Connectors Task 8
LOGIN = {"claude": "claude.ai", "codex": "ChatGPT"}


def connector_checks(config: Config) -> list[Check]:
    """Nothing unless a connector is listed or a repo opted in. Then one
    `connectors` line (the lists, the read globs, each listed runtime's
    login: subscription connectors need a claude.ai or ChatGPT login, so an
    account with an API key WARNs; on a server `sb-mcp` is judged by the
    `egress namespaces` line) and one WARN per opted-in repo, the accepted
    risk (as yolo's)."""
    c = config.settings.connectors
    opted = [r for r in config.repos if r.connectors]
    if not c.any() and not opted:
        return []
    parts = [f"{rt}: {', '.join(c.names(rt)) or 'none'}" for rt in ("claude", "codex")]
    problems: list[str] = []
    for rt in ("claude", "codex"):
        keyed = [
            a.alias
            for a in config.accounts
            if a.provider == rt and a.model_key_env and c.on(rt)
        ]
        if keyed:
            problems.append(
                f"{', '.join(keyed)} sign in with an API key: {rt}'s subscription "
                f"connectors need a {LOGIN[rt]} login (fix: drop model_key_env)"
            )
    if opted and not c.any():
        problems.append(
            "a repo opted in but switchboard.yaml lists no connector (fix: list "
            "them under connectors.claude / connectors.codex)"
        )
    where = (
        "egress: sb-mcp and opted-in builder namespaces (see egress namespaces)"
        if config.settings.worker_user
        else "laptop: the CLIs reach the connector hosts themselves"
    )
    orchestrator = (
        "the orchestrator's own session loads connectors.claude"
        if c.on("claude") and config.settings.orchestrator_on
        else "the orchestrator loads none"
    )
    detail = (
        f"{'; '.join(parts)}; reads run unasked ({', '.join(c.read_tools)}); "
        f"every other connector tool waits for your Allow, yolo included; "
        f"{orchestrator}; {where}"
    )
    if problems:
        detail += "; " + "; ".join(problems)
    out = [Check("connectors", True, detail, warn=bool(problems))]
    for repo in opted:
        names = ", ".join(
            f"{rt}: {', '.join(c.names(rt))}" for rt in ("claude", "codex") if c.on(rt)
        )
        out.append(
            Check(
                f"connectors {repo.alias}", True,
                f"accepted risk: planner/builder runs of {repo.alias} can read "
                f"your connected workspaces ({names or 'none listed'}) and could "
                "copy what they read into a commit or PR; a write needs your "
                f"tap; fix: set connectors: false on {repo.alias} in repos.yaml",
                warn=True,
            )
        )  # fmt: skip
    return out


# end Connectors Task 8


# yolo mode
def stored_grants(config: Config) -> list[Any]:
    """The grants in force in the daemon's database (read-only, like the
    other DB lines); [] without a database or before migration 11."""
    from switchboard.core import grants
    from switchboard.core.store import iso, utcnow

    try:
        db = _read_only_db(config.settings.db_path)
    except sqlite3.Error:
        return []
    if db is None:
        return []
    try:
        rows = grants.stored(db, ("active",))  # type: ignore[arg-type]
    except sqlite3.Error:
        return []
    finally:
        db.conn.close()
    now = iso(utcnow())
    return [g for g in rows if g.live(now)]


# 031 Task 14: a `pair:` block is ignored (Pair is retired)
def pair_checks(config: Config) -> list[Check]:
    """One WARN when switchboard.yaml still has a `pair:` block."""
    from switchboard.config import PAIR_RETIRED

    if config.settings.pair is None:
        return []
    return [Check("pair", True, PAIR_RETIRED, warn=True)]


# end 031 Task 14


# 041
AUTO_APPROVE_WARN = (
    "plans of {alias} are approved without you ({source}); you still merge "
    "every PR. Fix: set auto_approve_plan: false on {alias} in repos.yaml, or "
    "in switchboard.yaml"
)


def auto_approve_plan_checks(config: Config) -> list[Check]:
    """One WARN per repo whose plans approve by themselves (031 Task 14: a
    composed task's request_plan_approval)."""
    return [
        Check(
            f"auto_approve_plan {r.alias}",
            True,
            AUTO_APPROVE_WARN.format(
                alias=r.alias,
                source="set in repos.yaml"
                if auto_approve_plan_source(config, r.alias) == "repo"
                else "from switchboard.yaml",
            ),
            warn=True,
        )
        for r in config.repos
        if repo_auto_approve_plan(config, r.alias)
    ]


# end 041


# fullaccess
FULL_ACCESS_WARN = (
    "full_access {alias}: no sandbox, full network, your environment (SSH "
    "agent and gh login included); agents could push outside Core; set "
    "full_access: false in repos.yaml to turn off"
)
FULL_ACCESS_IGNORED = (
    "full_access ignored (server mode): worker_user is set, so runs keep the "
    "worker users, the sandbox and the egress namespaces"
)


def full_access_checks(config: Config) -> list[Check]:
    """One WARN per full-access repo (laptop), naming the risk and the off
    switch; on a server one line saying the key is ignored (only when
    switchboard.yaml or a repo asks for it)."""
    s = config.settings
    if s.worker_user:
        asked = s.full_access or any(r.full_access for r in config.repos)
        if not asked:
            return []
        return [Check("full_access", True, FULL_ACCESS_IGNORED, warn=True)]
    return [
        Check(
            f"full_access {r.alias}",
            True,
            FULL_ACCESS_WARN.format(alias=r.alias),
            warn=True,
        )
        for r in config.repos
        if repo_full_access(config, r.alias)
    ]


# end fullaccess


# skip permissions
SKIP_PERMISSIONS_WARN = (
    "skip_permissions {target}: {who} in bypassPermissions (claude "
    "--dangerously-skip-permissions): nothing is asked but AskUserQuestion "
    "and connector writes, and Switchboard denies nothing; an injected agent "
    "can edit outside its worktree and push with whatever credentials it "
    "can reach; {off} to turn off"
)


def skip_permissions_checks(config: Config) -> list[Check]:
    """One WARN per repo whose Claude runs skip permissions, and one for the
    orchestrator when switchboard.yaml's key is on: the risk and the off
    switch."""
    out = [
        Check(
            f"skip_permissions {r.alias}",
            True,
            SKIP_PERMISSIONS_WARN.format(
                target=r.alias,
                who="every Claude run of this repo (every role, evals too) starts",
                off="set skip_permissions: false in repos.yaml",
            ),
            warn=True,
        )
        for r in config.repos
        if repo_skip_permissions(config, r.alias)
    ]
    if config.settings.skip_permissions:
        out.append(
            Check(
                "skip_permissions orchestrator",
                True,
                SKIP_PERMISSIONS_WARN.format(
                    target="orchestrator",
                    who="the orchestrator's sessions (they may Read any file "
                    "you can) start",
                    off="set skip_permissions: false in switchboard.yaml",
                ),
                warn=True,
            )
        )
    return out


# end skip permissions


def _yolo_checks(config: Config, stored: Sequence[Any] | None = None) -> list[Check]:
    """One WARN per grant in force (a repo with `yolo: true`, then each
    stored grant): what runs unasked, what still protects the operator, and
    as whom the commands run."""
    s = config.settings
    who = (
        f"as {s.worker_user}"
        if s.worker_user
        else "run as you (laptop: no worker_user; the sandbox's denyRead still "
        "hides your credential locations)"
    )
    sandbox = (
        "the Claude Bash sandbox (its egress allowlist, denyRead and git pin)"
        if s.sandbox.enabled
        else "NOTHING: the sandbox is off, so no grant covers a command "
        "(fix: sandbox.enabled: true)"
    )
    still = (
        f"Still holding them: {sandbox}; the credential scrub; web tools "
        "denied; edits outside the worktree, a changed-skill Skill call and "
        "excluded commands still ask; every operator gate is unchanged and "
        "Core alone publishes. Codex still asks (an approval runs outside its "
        "sandbox); the orchestrator is never covered. Audit: "
        "permission.auto_allowed events"
    )
    # Pair Task 20: yolo (on by default) is never asked; Codex approvals off.
    still_yolo = (
        f"Still holding them: {sandbox}; the credential scrub; web tools "
        "denied; edits outside the worktree, a changed-skill Skill call and "
        "excluded commands are denied with a reason to the agent, never "
        "asked; every operator gate is unchanged and Core alone publishes. "
        "Codex runs with approvals off (approvalPolicy never), inside its "
        "sandbox; Pair runs and the orchestrator are never covered. Audit: "
        "permission.auto_allowed events"
    )
    out = []
    for repo in config.repos:
        if not repo_yolo(config, repo.alias):
            continue
        source = (
            "set in repos.yaml" if repo.yolo is not None else "from switchboard.yaml"
        )
        out.append(
            Check(
                f"yolo {repo.alias}", True,
                f"yolo {source}: runs of {repo.alias} (builder, planner, "
                "reviewer, stack reviewer, manual) run every Bash command "
                "without asking, chained ones included, and every other request "
                f"a grant can cover; commands {who}. {still_yolo}; fix: set "
                f"yolo: false on {repo.alias} in repos.yaml, or yolo: false in "
                "switchboard.yaml",
                warn=True,
            )
        )  # fmt: skip
    # end Pair Task 20
    if stored is None:
        stored = stored_grants(config)
    for g in stored:
        until = f" until {g.expires_at}" if g.expires_at else " (no expiry)"
        out.append(
            Check(
                f"grant {g.id}", True,
                f"Claude runs: {g.describe()} run without asking{until}; "
                f"commands {who}. {still}; fix: switchboard grants revoke "
                f"{g.id} (or Revoke in Settings or /grants)",
                warn=True,
            )
        )  # fmt: skip
    return out


# end yolo mode


# end M4S Task 14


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
    # M4S Task 14: where the security lines look (None: this host's).
    security: "SecurityHost | None" = None,
    # P2b Task 8: tests replace the GitHub round trips (never the network).
    github_issues_api: "Callable[[], Any] | None" = None,
    # end P2b Task 8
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
        _mockup_renderer(config),  # mockups Task 5
        *_doc_pages_mermaid(config),  # 087 T4
        crew_check(config.settings.crew),  # 052 Task 1
        *crew_platform_checks(config),  # 088 T4
        code_graph_check(config),  # 042 Task 4
        *_repo_setups(config),
        _plugin_dir(config),
        *_codex_untrusted(config),  # M4S Task 19 (was _codex_trust)
        *_model_key_envs(config),  # M4S Task 19
        _sandbox(config),
        _exclusions(config),
        _sdk_process(),
    ]
    checks += _github(config, environ, runner, daemon_user, uid_of)  # M3c Task 8
    checks += agents_gh_checks(config, runner, daemon_user=daemon_user)  # agents gh
    # Pair Task 15
    checks += github_repos_checks(config, runner, daemon_user=daemon_user)
    # end Pair Task 15
    # M4L Task 9: before the laptop return, so laptop mode reports them too.
    checks += _linear(
        config, environ, daemon_user, uid_of, linear_query, linear_transport
    )
    # end M4L Task 9
    checks += github_issues_checks(
        config, github_issues_api, daemon_user=daemon_user
    )  # P2b Task 8
    # M4 Task 10: before any early return, so laptop mode reports them too.
    gh_auth = next((c for c in checks if c.name == "github auth"), None)
    checks += delivery_checks(
        config, runner, platform=platform, daemon_user=daemon_user,
        github_auth=gh_auth,
    )  # fmt: skip
    # end M4 Task 10
    # M4S Task 14: before any early return, so both modes report theirs.
    checks += security_checks(
        config, runner,
        security=security if security is not None else default_security_host(config),
        environ=environ, uid_of=uid_of,
    )  # fmt: skip
    # end M4S Task 14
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
    found = [_m4r_line(name, build) for name, build in lines]
    # P1 Task 4
    try:
        found += _isolation_checks(config)
    except Exception as exc:  # the type only, as _m4r_line
        found.append(Check(
            "isolation", False,
            f"doctor could not check this ({type(exc).__name__}); fix: report "
            "it if it repeats",
        ))  # fmt: skip
    # end P1 Task 4
    return found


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


# P1 Task 4: isolation lines (roadmap 018): per repo, WARN only.
SECRET_COPY = re.compile(
    r"(^|/)(\.env(\.(local|prod\w*))?|.*secret.*|.*credential.*|.*\.pem|.*\.key"
    r"|id_rsa\w*)$",
    re.I,
)
HARDCODED_PORT = re.compile(
    r"\b(localhost|127\.0\.0\.1|0\.0\.0\.0):\d{2,5}\b|--port[ =]\d{2,5}\b"
    r"|-p\s*\d{2,5}:\d{2,5}"
)


def _isolation_checks(config: Config) -> list[Check]:
    """`isolation copy|port|teardown <alias>`: WARN lines, never a FAIL."""
    found: list[Check] = []
    for repo in config.repos:
        secret = [e for e in repo.workspace.copy if SECRET_COPY.search(e)]
        if secret:
            found.append(Check(
                f"isolation copy {repo.alias}", True,
                f"workspace.copy lists {', '.join(secret)}, which looks like a "
                "secret; every worktree would get a copy"
                "; fix: copy only non-secret files (e.g. .env.test); secrets "
                "stay out of worktrees",
                warn=True,
            ))  # fmt: skip
        argvs = [(f"hook {h.name}", h.run) for h in repo.hooks]
        if repo.validation is not None:
            argvs += [(f"check {c.name}", c.run) for c in repo.validation.commands]
        fixed = [
            who for who, run in argvs if any(HARDCODED_PORT.search(a) for a in run)
        ]
        if fixed:
            found.append(Check(
                f"isolation port {repo.alias}", True,
                f"{', '.join(fixed)} hard-codes a port, so two deliveries on "
                "this repo collide"
                "; fix: use $SB_PORT_BASE (+0..9)",
                warn=True,
            ))  # fmt: skip
        phases = {h.phase for h in repo.hooks}
        if "after_create" in phases and "before_remove" not in phases:
            found.append(Check(
                f"isolation teardown {repo.alias}", True,
                "an after_create hook sets something up and no before_remove "
                "hook tears it down"
                "; fix: add a before_remove hook that drops what after_create "
                "creates",
                warn=True,
            ))  # fmt: skip
    return found


# end P1 Task 4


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


# M5 Task 5: the LangGraph lines (M5 spec §9.3): `langgraph`, `langgraph
# tracing`, `graph saves`, `executor`, `graph threads`. Appended after M4R's
# block and rebinding run_checks the same way, so neither block is edited;
# both modes, after any early return. Both SQLite files are opened only
# read-only and immutable (S4; see graph/acceptance.py).
from switchboard.workflow.graph import acceptance as graph_acceptance  # noqa: E402

_run_checks_before_m5 = run_checks


def run_checks(  # the checks above, then the M5 lines
    config: Config, environ: Mapping[str, str], runner: Runner, **kwargs: Any
) -> list[Check]:
    """All checks (see `_run_checks_before_m5`), then the LangGraph lines.
    `env_file` (M5 final fix B): the file `doctor --env-file` read, named by
    the tracing line's fix."""
    env_file = kwargs.pop("env_file", None)  # M5 final fix B
    checks = _run_checks_before_m5(config, environ, runner, **kwargs)
    return checks + graph_acceptance.doctor_checks(
        config, environ=environ,
        daemon_user=kwargs.get("daemon_user", "switchboard"),
        uid_of=kwargs.get("uid_of"),
        env_file=env_file,  # M5 final fix B
    )  # fmt: skip


# end M5 Task 5


# Fix accounts-live: one `account <alias>` line per account, from a probe made
# now (never the saved verdict). A definite logout and two aliases on one
# current login FAIL with their fix; a probe that fails is a WARN naming the
# last verdict a probe gave and when. Run by `switchboard doctor` (cli.py),
# outside run_checks, so the checks above keep their own tests' fakes.
from switchboard.core.account_health import AccountProber  # noqa: E402
from switchboard.core.account_state import last_verdict  # noqa: E402


def _saved_verdicts(config: Config) -> dict[str, tuple[str, str] | None]:
    """{alias: st.last_verdict} read-only from the daemon's database ({}
    when it is missing or unreadable; doctor never creates it)."""
    db = config.settings.db_path
    if not db.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            return {a.alias: last_verdict(conn, a.alias) for a in config.accounts}
        finally:
            conn.close()
    except sqlite3.Error:
        return {}


def account_login_checks(
    config: Config, config_hint: str | None = None, prober: Any = None
) -> list[Check]:
    accounts = list(config.accounts)
    if not accounts:
        return []
    prober = prober or AccountProber(config)

    async def probe_all() -> list[Any]:
        return await asyncio.gather(*(prober.probe(a) for a in accounts))

    results = dict(
        zip([a.alias for a in accounts], asyncio.run(probe_all()), strict=True)
    )
    saved = _saved_verdicts(config)
    flag = f" --config {shlex.quote(config_hint)}" if config_hint else ""
    checks = []
    for a in accounts:
        r, name = results[a.alias], f"account {a.alias}"
        login = f"fix: switchboard account login {a.alias}{flag}"
        if r.status == "auth":
            checks.append(Check(name, False, f"not logged in (live); {login}"))
            continue
        if r.status != "ok":
            verdict = saved.get(a.alias)
            last = (
                f"last checked {verdict[1]} ({verdict[0]})"
                if verdict
                else "never checked"
            )
            detail = f"probe failed ({r.detail}); {last}"
            checks.append(Check(name, True, detail, warn=True))
            continue
        other = next(
            (
                b.alias
                for b in accounts
                if b.alias != a.alias
                and b.provider == a.provider
                and r.fingerprint is not None
                and results[b.alias].status == "ok"
                and results[b.alias].fingerprint == r.fingerprint
            ),
            None,
        )
        if other is not None:
            detail = f"same login as {other} (live); {login} with a different account"
            checks.append(Check(name, False, detail))
            continue
        checks.append(Check(name, True, f"{r.detail} (live)"))
    return checks


# end Fix accounts-live


# Orchestrator failover: which account the orchestrator is using now, from the
# daemon's database (read-only, like the saved verdicts above).
def orchestrator_account_checks(config: Config) -> list[Check]:
    if not config.settings.orchestrator_on:
        return []
    try:
        primary = config.orchestrator_account_config().alias
    except KeyError:
        return []
    used = primary
    db = config.settings.db_path
    if db.exists():
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                row = conn.execute(
                    "SELECT value FROM kv WHERE key = 'orchestrator.account'"
                ).fetchone()
            finally:
                conn.close()
            used = row[0] if row and row[0] else primary
        except sqlite3.Error:
            pass
    if used == primary:
        return [Check("orchestrator account", True, f"using {primary}")]
    detail = f"using {used} while {primary} is unavailable (switches back by itself)"
    return [Check("orchestrator account", True, detail, warn=True)]


# Pair Task 18: `validation config`, a WARN listing the open config errors
# (a required check that cannot run as configured; ruling F11) with the
# plain sentence the operator got. No line when none is open (or there is
# no database yet). Read-only and immutable, like the other database lines.
_run_checks_before_pair_t18 = run_checks


def validation_config_check(config: Config) -> Check | None:
    name = "validation config"
    path = config.settings.db_path
    try:
        db = _read_only_db(path)
        if db is None:
            return None
        try:
            from switchboard.workflow.core_steps import open_config_errors

            rows = open_config_errors(db.conn)
        finally:
            db.conn.close()
    except sqlite3.Error:
        return None
    if not rows:
        return None
    found = "; ".join(f"{key}: {text}" for key, text in rows)
    wal = _wal_note(path)
    return Check(
        name, True,
        f"{len(rows)} open config error(s): {found}; fix: correct the "
        "validator in repos.yaml, then answer Retry on the delivery"
        + (f"; {wal}" if wal else ""),
        warn=True,
    )  # fmt: skip


def run_checks(  # the checks above, then `validation config` when one is open
    config: Config, environ: Mapping[str, str], runner: Runner, **kwargs: Any
) -> list[Check]:
    checks = _run_checks_before_pair_t18(config, environ, runner, **kwargs)
    line = validation_config_check(config)
    return checks + ([line] if line is not None else [])


# end Pair Task 18


# 031 Task 10: the composed-task lines, only with compose.enabled on. Core
# pushes and opens PRs for the orchestrator (push_branch, open_pr; S7), so
# each repo's GitHub rows are promoted from WARN to FAIL (same names, in
# place: no row twice). `compose research`: a research agent has no Bash
# and no checkout (B-R7); `compose build`: a build agent has no web tool
# (operator ruling R-A, 2026-10-22). Both read the real ceiling.
_run_checks_before_compose = run_checks
GITHUB_ROWS = ("github push rights ", "github branch protection ")
COMPOSE_CEILING_FIX = (
    "fix: this Switchboard build widened the composed {what} ceiling "
    "(compose/ceiling.py); install a released build, or set "
    "`compose: {{enabled: false}}` in switchboard.yaml and restart"
)


def compose_checks(
    config: Config,
    runner: Runner,
    *,
    daemon_user: str = "switchboard",
    github: Sequence[Check] | None = None,
) -> list[Check]:
    """[] unless compose.enabled; else each repo's GitHub rows (`github`:
    the ones run_checks already has, else asked now) with every WARN a
    FAIL, then `compose research` and `compose build`."""
    if not config.settings.compose.enabled:
        return []
    if github is None:
        github = github_repos_checks(config, runner, daemon_user=daemon_user)
    rows = [Check(c.name, False, c.detail) if c.warn else c for c in github]
    return [*rows, _compose_research(), _compose_build()]


def _compose_research() -> Check:
    from switchboard.compose import ceiling
    from switchboard.runtimes import tool_profiles

    name = "compose research"
    _, tools, cwd = ceiling.profile("research", "claude")
    bash = "Bash" in tool_profiles.COMPOSE_RESEARCH_TOOLS or "Bash" in tools
    if bash or cwd != "scratch":
        why = "it has Bash" if bash else f"it gets a {cwd}, not an empty scratch dir"
        fix = COMPOSE_CEILING_FIX.format(what="research")
        return Check(
            name, False,
            f"a research agent reads the web and could read the repo: {why}; {fix}",
        )  # fmt: skip
    return Check(
        name, True,
        "research agents have the web, no Bash and no checkout (an empty "
        f"scratch dir): {', '.join(tools)}",
    )  # fmt: skip


def _compose_build() -> Check:
    from switchboard.compose import ceiling
    from switchboard.runtimes import tool_profiles

    name = "compose build"
    _, tools, _ = ceiling.profile("build", "claude")
    web = sorted(tool_profiles.WEB_TOOLS & {*tool_profiles.COMPOSE_BUILD_TOOLS, *tools})
    if web:
        fix = COMPOSE_CEILING_FIX.format(what="build")
        return Check(
            name, False,
            f"a build agent has web tools ({', '.join(web)}) beside the repo "
            f"and its worktree; {fix}",
        )  # fmt: skip
    return Check(
        name, True,
        "build agents have no web tool, no GitHub login and no author hosts; "
        "Core pushes and opens PRs (push_branch, open_pr)",
    )  # fmt: skip


def run_checks(  # the checks above, the GitHub rows promoted while composing
    config: Config, environ: Mapping[str, str], runner: Runner, **kwargs: Any
) -> list[Check]:
    checks = _run_checks_before_compose(config, environ, runner, **kwargs)
    github = [c for c in checks if c.name.startswith(GITHUB_ROWS)]
    extra = compose_checks(
        config, runner,
        daemon_user=kwargs.get("daemon_user", "switchboard"), github=github,
    )  # fmt: skip
    promoted = {c.name: c for c in extra}
    out = [promoted.pop(c.name, c) for c in checks]
    return out + list(promoted.values())


# end 031 Task 10


# 038: one `review fallback` line per shared account (spec 2026-11-04-038 D5)
_run_checks_before_review_fallback = run_checks


def review_fallback_checks(config: Config) -> list[Check]:
    """Why a review passes over a shared account (or waits for it, with
    `review.fallback: wait`); [] when no account is shared."""
    claude = any(a.provider == "claude" for a in config.accounts)
    if config.settings.review.fallback == "wait":
        tail = "reviews wait for it (review.fallback: wait)"
    elif not claude:
        tail = "reviews wait for it (no Claude account to fall back to)"
    else:
        tail = "reviews prefer Claude"
    return [
        Check("review fallback", True, f"{a.alias}: {a.shared_label}; {tail}")
        for a in config.accounts
        if a.shared
    ]


def run_checks(  # the checks above, then the shared accounts (038)
    config: Config, environ: Mapping[str, str], runner: Runner, **kwargs: Any
) -> list[Check]:
    checks = _run_checks_before_review_fallback(config, environ, runner, **kwargs)
    return checks + review_fallback_checks(config)


# end 038
