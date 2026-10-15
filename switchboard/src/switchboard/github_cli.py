"""`switchboard github login|status|logout` (M3c github login).

The daemon's own GitHub login in one command. `login` picks the directory
(`gh_config_dir`, else the default: server /srv/switchboard/gh, laptop
<state dir>/gh), creates it 0700 for the user running it, runs gh's own
interactive login there (`gh auth login --hostname github.com
--git-protocol https --insecure-storage`, browser or one-time code: it works
over SSH) with an allowlisted environment (no GH_TOKEN / GITHUB_TOKEN, no
SWITCHBOARD_*), verifies it with `gh auth status`, and records
`gh_config_dir` in switchboard.yaml when it is missing (appended,
text-preserving, backed up; when the file is not writable, e.g. root owns
/etc/switchboard, the exact line is printed instead).

Server mode (worker_user set): gh must run as the daemon user (the directory
and hosts.yml are its own; there is no sudo wrapper for gh as there is for
the worker CLIs), so root or any other user is refused with the exact
`sudo -u <daemon user>` command, and a missing directory that the daemon user
cannot create gets the `install -d` line for root.

The token is never printed: gh's output is only parsed for the login name
and the scope names (core/github_setup.probe); the login itself prints only
what gh prints in the operator's own terminal.
"""

import argparse
import asyncio
import os
import pwd
import shlex
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from switchboard.config import Config, add_config_argument, load_config
from switchboard.core import github_setup as gs
from switchboard.core.github import GH_HOST, Runner, run_cmd
from switchboard.runtimes.env import CODEX_PASS_THROUGH

Interactive = Callable[[Sequence[str], Mapping[str, str]], int]

DESCRIPTIONS = {
    "login": "Sign the daemon in to GitHub with gh's own login (browser or a\n"
    "one-time code; works over SSH), verify it and record gh_config_dir.\n"
    "On a server run it as the daemon user: sudo -u switchboard switchboard\n"
    "github login. The token stays in the gh config dir and is never printed.\n\n"
    "exit codes:\n"
    "  0    signed in and verified (when switchboard.yaml is not writable,\n"
    "       the line to add is printed)\n"
    "  1    gh's login failed or could not be verified, or switchboard.yaml\n"
    "       could not take the setting\n"
    "  2    no terminal, the wrong user (server: the daemon user, never root),\n"
    "       or a directory problem; the fix is printed\n"
    "  130  interrupted (Ctrl-C); nothing was verified or written",
    "status": "Show whether the daemon is signed in to GitHub: the login, the gh\n"
    "config dir, the token scopes, and problems with their fix lines.\n\n"
    "exit codes: 0 signed in; 1 not signed in; 130 interrupted",
    "logout": "Sign the daemon out of GitHub (gh auth logout for github.com in\n"
    "the gh config dir). The directory is kept. Needs --yes.\n\n"
    "exit codes:\n"
    "  0    signed out (or was not signed in)\n"
    "  1    gh auth logout failed\n"
    "  2    no --yes, or the wrong user (server: the daemon user)\n"
    "  130  interrupted",
}
HELP = {
    "login": "sign the daemon in to GitHub (needs a terminal)",
    "status": "is the daemon signed in to GitHub",
    "logout": "sign the daemon out of GitHub (--yes)",
}
# P2b Task 8
ISSUES_STATUS_DESCRIPTION = (
    "Show GitHub issues intake: the checks doctor makes for each repo (Issues\n"
    "on, the label, the operator login, push permission, the base branch), the\n"
    "last poll, any backoff or pause, and failed comment ops. Reads only.\n\n"
    "exit codes: 0 nothing is failing (a WARN is not); 1 a FAIL line or a pause"
)
# end P2b Task 8


def add_parsers(sub: argparse._SubParsersAction) -> None:
    github = sub.add_parser("github", help="the daemon's GitHub login")
    cmds = github.add_subparsers(dest="github_command", required=True)
    for name in ("login", "status", "logout"):
        p = cmds.add_parser(
            name,
            help=HELP[name],
            description=DESCRIPTIONS[name],
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        add_config_argument(p)
        p.add_argument(
            "--daemon-user",
            default="switchboard",
            help="server mode: the user the daemon runs as (default: switchboard)",
        )
        if name == "logout":
            p.add_argument("--yes", action="store_true", help="really sign out")
    # P2b Task 8: github issues status
    issues = cmds.add_parser("issues", help="GitHub issues intake")
    icmds = issues.add_subparsers(dest="issues_command", required=True)
    st = icmds.add_parser(
        "status",
        help="is GitHub issues intake healthy",
        description=ISSUES_STATUS_DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add_config_argument(st)
    st.add_argument(
        "--daemon-user",
        default="switchboard",
        help="server mode: the user the daemon runs as (default: switchboard)",
    )
    # end P2b Task 8


def _interactive(argv: Sequence[str], env: Mapping[str, str]) -> int:
    """gh's login in the operator's terminal (stdin/stdout shared)."""
    try:
        return subprocess.run(list(argv), env=dict(env)).returncode
    except KeyboardInterrupt:
        return 130
    except OSError:
        return 127


def run(
    args: argparse.Namespace,
    config: Config,
    config_hint: str,
    *,
    run_interactive: Interactive | None = None,
    isatty: Callable[[], bool] | None = None,
    runner: Runner = run_cmd,
) -> int:
    try:
        if args.github_command == "issues":  # P2b Task 8
            return _issues_status(args, config, config_hint, runner)
        if args.github_command == "login":
            return _login(
                args,
                config,
                config_hint,
                run_interactive or _interactive,
                isatty or sys.stdin.isatty,
                runner,
            )
        if args.github_command == "status":
            return _status(args, config, config_hint, runner)
        return _logout(args, config, config_hint, runner)
    except KeyboardInterrupt:
        print("interrupted; nothing was verified or written", file=sys.stderr)
        return 130


def _err(*lines: str) -> None:
    print("\n".join(lines), file=sys.stderr)


def _wrong_user(
    config: Config, daemon_user: str, hint: str, command: str, path: Path
) -> int | None:
    """Server mode: refuse root and every user but the daemon user (exit 2)
    before anything runs; None when it may go on."""
    if not config.settings.worker_user:
        return None
    name, uid = gs.current_user()
    if uid != 0 and name == daemon_user:
        return None
    who = "root" if uid == 0 else name
    lines = [
        f"github {command} must run as the daemon user {daemon_user}, not {who}: "
        "the gh config dir and its token are the daemon's own."
    ]
    if command == "login" and not os.path.lexists(path):
        lines.append(f"fix (as root): {gs.install_line(path, daemon_user)}")
        lines.append("then: " + _as_daemon(daemon_user, command, hint))
    else:
        lines.append("fix: " + _as_daemon(daemon_user, command, hint))
    _err(*lines)
    return 2


def _as_daemon(daemon_user: str, command: str, hint: str) -> str:
    return (
        f"sudo -u {shlex.quote(daemon_user)} {gs.switchboard_exe()} github "
        f"{command}{gs.config_flag(hint)}"
    )


def _owner(config: Config, daemon_user: str) -> tuple[str, int | None]:
    """Who must own the gh dir: the daemon user on a server, you on a laptop."""
    name, uid = gs.current_user()
    if not config.settings.worker_user or name == daemon_user:
        return name, uid
    try:
        return daemon_user, pwd.getpwnam(daemon_user).pw_uid
    except KeyError:
        return daemon_user, None


def _prepare_dir(config: Config, path: Path, daemon_user: str, hint: str) -> int | None:
    """Create the gh dir 0700 when missing; tighten a loose mode we own.
    Prints the problem and its fix and returns 2 when it cannot."""
    server = bool(config.settings.worker_user)
    name, uid = gs.current_user()
    if not os.path.lexists(path):
        try:
            path.mkdir(parents=not server, mode=0o700)
            os.chmod(path, 0o700)  # the umask may have taken bits off; not added
        except OSError as exc:
            owner = daemon_user if server else name
            _err(
                f"cannot create {path}: {exc.strerror or exc}",
                f"fix (as root): {gs.install_line(path, owner)}",
                f"then: {gs.login_fix(config, daemon_user, hint)}",
            )
            return 2
        print(f"created {path} (0700)")
    problems = gs.dir_problems(
        path, owner_uid=uid, owner_name=daemon_user if server else name, server=server
    )
    mode_only = [p for p in problems if p[1].startswith("chmod ")]
    if problems and problems == mode_only:
        os.chmod(path, 0o700)
        print(f"set {path} to mode 0700")
        return None
    if problems:
        for problem, fix in problems:
            _err(problem, f"fix: {fix}")
        return 2
    return None


def _login(
    args: argparse.Namespace,
    config: Config,
    hint: str,
    run_interactive: Interactive,
    isatty: Callable[[], bool],
    runner: Runner,
) -> int:
    if not isatty():
        _err(
            "github login needs a terminal: gh asks you to finish in a browser "
            "or with a one-time code. Run it from an interactive shell (SSH works)."
        )
        return 2
    path, configured = gs.gh_dir(config)
    daemon_user = args.daemon_user
    if (refused := _wrong_user(config, daemon_user, hint, "login", path)) is not None:
        return refused
    if (bad := _prepare_dir(config, path, daemon_user, hint)) is not None:
        return bad
    for problem, fix in gs.env_problems(os.environ):
        _err(f"warning: {problem}; not passed to gh", f"  fix: {fix}")
    auth = gs.gh_auth_for(config, path)
    env = {k: os.environ[k] for k in CODEX_PASS_THROUGH if k in os.environ}
    env.update(GH_CONFIG_DIR=str(path), GH_NO_UPDATE_NOTIFIER="1")
    print(
        f"Signing the daemon in to GitHub (gh config dir {path}). gh offers a "
        "browser or a one-time code; both work over SSH. If gh asks to "
        "authenticate Git with your GitHub credentials, answer No: that edits "
        "this user's ~/.gitconfig, and Switchboard's git brings its own helper.",
        flush=True,
    )
    code = run_interactive([auth.gh, *gs.LOGIN_ARGS], env)
    if code == 130:
        _err("interrupted; nothing was verified or written")
        return 130
    if code != 0:
        _err(f"gh auth login exited with {code}; nothing was verified or written")
        return 1
    status = asyncio.run(gs.probe(auth, runner))
    if not status.signed_in:
        _err(
            f"gh login could not be verified: {status.reason}",
            f"fix: {gs.login_fix(config, daemon_user, hint)}",
        )
        return 1
    print(f"signed in as {status.login or '(login name unknown)'}")
    if configured:
        return 0
    return _record(config, path)


def _record(config: Config, path: Path) -> int:
    """Add gh_config_dir to switchboard.yaml, or print the line to add."""
    line = gs.setting_line("gh_config_dir", str(path))
    cfg_dir = config.config_dir
    target = (cfg_dir / "switchboard.yaml") if cfg_dir is not None else None
    restart = "restart the daemon (if it runs) so it uses it"
    if target is None or not gs.writable(target):
        name, _ = gs.current_user()
        where = target or "switchboard.yaml"
        print(
            f"{where} is not writable by {name} (on a server root owns "
            f"/etc/switchboard). Add this line to it as root, then {restart}:\n"
            f"  {line}"
        )
        return 0
    # Validated before anything is written: the daemon must still start.
    try:
        from switchboard.runtimes.home_confine import home_confinement

        settings = config.settings.model_copy(update={"gh_config_dir": path})
        home_confinement(config.model_copy(update={"settings": settings}))
    except ValueError as exc:
        first = str(exc).splitlines()[0][:300]
        _err(f"not added to {target}: the daemon would refuse it ({first})")
        return 1
    try:
        backup = gs.append_setting(target, "gh_config_dir", str(path))
    except gs.SetupError as exc:
        print(f"could not add it to {target} ({exc}). Add this line by hand, "
              f"then {restart}:\n  {line}")  # fmt: skip
        return 0
    try:
        reread = load_config(cfg_dir).settings.gh_config_dir
    except Exception as exc:  # validated above; report, never hide it
        _err(f"{target} no longer loads ({type(exc).__name__}); backup: {backup}")
        return 1
    if reread != path:
        _err(f"{target} does not read back gh_config_dir {path}; backup: {backup}")
        return 1
    print(f"added `{line}` to {target} (backup: {backup.name}); {restart}")
    return 0


def _status(args: argparse.Namespace, config: Config, hint: str, runner: Runner) -> int:
    path, configured = gs.gh_dir(config)
    daemon_user = args.daemon_user
    server = bool(config.settings.worker_user)
    owner, owner_uid = _owner(config, daemon_user)
    problems: list[tuple[str, str]] = []
    name, uid = gs.current_user()
    if server and (uid == 0 or name != daemon_user):
        problems.append(
            (
                f"running as {name}: the daemon user {daemon_user} reads this login",
                _as_daemon(daemon_user, "status", hint),
            )
        )
    exists = os.path.lexists(path)
    if exists:
        status = asyncio.run(gs.probe(gs.gh_auth_for(config, path), runner))
    else:
        status = gs.GhStatus(False, reason=f"{path} does not exist")
    if owner_uid is not None and exists:  # missing: "not signed in" says it
        problems += gs.dir_problems(
            path, owner_uid=owner_uid, owner_name=owner, server=server
        )
    problems += gs.env_problems(os.environ)
    if status.signed_in:
        print(f"github: signed in as {status.login or '(login name unknown)'}")
    else:
        print(f"github: not signed in ({status.reason})")
    where = "gh_config_dir" if configured else "default; not in switchboard.yaml yet"
    print(f"directory: {path} ({where})")
    if status.scopes:
        print(f"scopes: {', '.join(status.scopes)}")
    if status.signed_in and not configured:
        line = gs.setting_line("gh_config_dir", str(path))
        problems.append(
            ("switchboard.yaml does not name this directory: the daemon does not "
             "use it", f"run github login again, or add `{line}`")
        )  # fmt: skip
    if not status.signed_in:
        problems.append(("not signed in", gs.login_fix(config, daemon_user, hint)))
    for problem, fix in problems:
        print(f"problem: {problem}")
        print(f"  fix: {fix}")
    return 0 if status.signed_in else 1


def _logout(args: argparse.Namespace, config: Config, hint: str, runner: Runner) -> int:
    path, _ = gs.gh_dir(config)
    if not args.yes:
        _err(
            f"this signs the daemon out of GitHub (gh auth logout in {path}): "
            "repo add and the dashboard's picker stop working until the next "
            "github login. Run it again with --yes."
        )
        return 2
    if (
        refused := _wrong_user(config, args.daemon_user, hint, "logout", path)
    ) is not None:
        return refused
    if not os.path.lexists(path):
        print(f"not signed in ({path} does not exist); nothing to do")
        return 0
    auth = gs.gh_auth_for(config, path)
    status = asyncio.run(gs.probe(auth, runner))
    if not status.signed_in:
        print("not signed in; nothing to do")
        return 0
    argv = [auth.gh, "auth", "logout", "--hostname", GH_HOST]
    if status.login:
        argv += ["--user", status.login]
    env = {k: os.environ[k] for k in CODEX_PASS_THROUGH if k in os.environ}
    res = asyncio.run(runner(argv, auth.env(env), gs.PROBE_TIMEOUT))
    if res.timed_out or res.code != 0:
        why = "timed out" if res.timed_out else f"exit {res.code}"
        _err(f"gh auth logout failed ({why}); still signed in")
        return 1
    print(f"signed out of {GH_HOST} ({status.login or 'unknown'}); {path} is kept")
    return 0


# P2b Task 8
def _issues_status(
    args: argparse.Namespace, config: Config, hint: str, runner: Runner
) -> int:
    """The doctor lines for GitHub issues, then the database's: exit 0 when
    nothing fails, 1 otherwise. Server mode: only the daemon user (exit 2,
    before any gh call), as `github status`."""
    path, _ = gs.gh_dir(config)
    if (
        refused := _wrong_user(config, args.daemon_user, hint, "issues status", path)
    ) is not None:
        return refused
    from switchboard.core.github import github_auth
    from switchboard.github_issues import status as gi_status
    from switchboard.github_issues.api import IssuesApi
    from switchboard.prwatch import cli as pr_cli

    api = None
    auth = github_auth(config)
    if config.settings.github_issues.enabled and auth is not None:
        api = IssuesApi(auth, runner)
    lines = asyncio.run(gi_status.check_lines(config, api))
    if config.settings.github_issues.enabled:
        core = pr_cli.open_core(config)  # the state db, as `switchboard pr`
        if isinstance(core, str):
            lines.append(
                gi_status.Line(
                    "github issues last poll",
                    "warn",
                    gi_status.fix_line(core, "start the daemon once"),
                )
            )
        else:
            try:
                lines += gi_status.state_lines(core)
            finally:
                core.conn.close()
    for line in lines:
        print(f"{line.level.upper():<4} {line.name}: {line.detail}")
    return 1 if any(x.level == "fail" for x in lines) else 0


# end P2b Task 8
