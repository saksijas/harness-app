"""`switchboard linear login|status|logout` (M4L spec §3.3).

The daemon's Linear key in one command, shaped like `switchboard github
login` (github_cli.py). `login` picks the directory (`linear_config_dir`,
else the default: server /srv/switchboard/linear, laptop <state dir>/linear),
creates it 0700 for the user running it, asks for the personal API key
without echo (or reads one line from stdin with `--key-stdin`), checks its
shape, asks Linear who it belongs to, and only then stores it
(linear/auth.write_key: atomic, 0600, an existing key moved aside). It
records `linear_config_dir` in switchboard.yaml when it is missing (the
github login's append: text-preserving, backed up; when the file is not
writable the exact line is printed instead).

Server mode (worker_user set): the key file must be the daemon user's own,
so root and every other user are refused, before any prompt, with the exact
`sudo -u <daemon user>` command; a missing directory the daemon user cannot
create gets the `install -d` line for root.

The key is never printed, never taken from argv or the environment
(LINEAR_API_KEY is ignored: workers have it scrubbed and the daemon never
reads it), and never part of an error: a failed verification names only
the error's class.
"""

import argparse
import asyncio
import getpass
import os
import pwd
import shlex
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TextIO

from switchboard.config import Config, add_config_argument, load_config
from switchboard.core import github_setup as gs
from switchboard.linear import auth
from switchboard.linear.models import Viewer

Verify = Callable[[str], Awaitable[Viewer]]
Workspace = Callable[[str, str], Awaitable[Any]]  # (key, label)

PROMPT = "Linear personal API key (input hidden): "
REVOKE = (
    "revoke the key at linear.app → Settings → Security & access → Personal API keys"
)
NOT_A_KEY = (
    "that is not a Linear personal API key (create one at linear.app → "
    "Settings → Security & access → Personal API keys); nothing was written"
)

DESCRIPTIONS = {
    "login": "Store the daemon's Linear personal API key: asked without echo\n"
    "(or one line from stdin with --key-stdin), checked with Linear, written\n"
    "0600 to <linear_config_dir>/api_key (an existing key is moved aside),\n"
    "and linear_config_dir recorded in switchboard.yaml. On a server run it\n"
    "as the daemon user: sudo -u switchboard switchboard linear login.\n"
    "The key is never printed.\n\n"
    "exit codes:\n"
    "  0    signed in and stored (when switchboard.yaml is not writable,\n"
    "       the line to add is printed)\n"
    "  1    Linear did not accept the key, or it could not be stored, or\n"
    "       switchboard.yaml could not take the setting\n"
    "  2    no terminal (use --key-stdin), not a Linear personal API key,\n"
    "       the wrong user (server: the daemon user, never root), or a\n"
    "       directory problem; the fix is printed\n"
    "  130  interrupted (Ctrl-C); nothing was verified or written",
    "status": "Show whether the daemon has a Linear key: the directory and its\n"
    "problems, who the key belongs to (asked of Linear) and whether each\n"
    "repo's linear_team is in the workspace.\n\n"
    "exit codes: 0 signed in (Linear accepted the key); 1 not; 130 interrupted",
    "logout": "Move the daemon's Linear key aside (api_key.disabled-<stamp>; kept,\n"
    "never deleted). Revoke the key in Linear too. Needs --yes.\n\n"
    "exit codes:\n"
    "  0    the key was moved aside (or there was none)\n"
    "  2    no --yes, the wrong user (server: the daemon user), or a\n"
    "       directory problem\n"
    "  130  interrupted",
}
HELP = {
    "login": "store the daemon's Linear API key (asked without echo)",
    "status": "does the daemon have a working Linear key",
    "logout": "move the daemon's Linear key aside (--yes)",
}


def add_parsers(sub: argparse._SubParsersAction) -> None:
    linear = sub.add_parser("linear", help="the daemon's Linear API key")
    cmds = linear.add_subparsers(dest="linear_command", required=True)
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
        if name == "login":
            p.add_argument(
                "--key-stdin",
                action="store_true",
                help="read the key from one line of stdin (no terminal needed; "
                "never pass the key as an argument)",
            )
        if name == "logout":
            p.add_argument(
                "--yes", action="store_true", help="really move the key aside"
            )


# The calls that reach Linear (looked up at call time; tests replace them).
async def _verify(key: str) -> Viewer:
    from switchboard.linear.client import LinearClient  # Task 2

    client = LinearClient(key)
    try:
        return await client.viewer()
    finally:
        await client.aclose()


async def _workspace(key: str, label: str) -> Any:
    from switchboard.linear.client import LinearClient  # Task 2

    client = LinearClient(key)
    try:
        # M4L wave-1 fixes: the configured label, not the default one.
        return await client.workspace(label=label)
    finally:
        await client.aclose()


_getpass = getpass.getpass


def run(
    args: argparse.Namespace,
    config: Config,
    config_hint: str,
    *,
    verify: Verify | None = None,
    getpass: Callable[[str], str] | None = None,
    stdin: TextIO | None = None,
    isatty: Callable[[], bool] | None = None,
    workspace: Workspace | None = None,
) -> int:
    verify = verify or _verify
    try:
        if args.linear_command == "login":
            stdin = stdin or sys.stdin
            return _login(
                args,
                config,
                config_hint,
                verify,
                getpass or _getpass,
                stdin,
                isatty or stdin.isatty,
            )
        if args.linear_command == "status":
            return _status(args, config, config_hint, verify, workspace or _workspace)
        return _logout(args, config, config_hint)
    except KeyboardInterrupt:
        _err("interrupted; nothing was verified or written")
        return 130


def _err(*lines: str) -> None:
    print("\n".join(lines), file=sys.stderr)


def _stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def _safe(text: str) -> str:
    """A name from Linear, printable (no terminal control characters)."""
    return "".join(c if c.isprintable() else "?" for c in text)[:200]


def _key_dir(config: Config) -> tuple[Path, bool]:
    """(the key dir, whether switchboard.yaml names it)."""
    d = config.settings.linear_config_dir
    return (d, True) if d is not None else (auth.default_dir(config), False)


def _as_daemon(daemon_user: str, command: str, hint: str) -> str:
    return (
        f"sudo -u {shlex.quote(daemon_user)} {gs.switchboard_exe()} linear "
        f"{command}{gs.config_flag(hint)}"
    )


def _login_fix(config: Config, daemon_user: str, hint: str) -> str:
    if config.settings.worker_user:
        return _as_daemon(daemon_user, "login", hint)
    return f"{gs.switchboard_exe()} linear login{gs.config_flag(hint)}"


def _wrong_user(
    config: Config, daemon_user: str, hint: str, command: str, path: Path
) -> int | None:
    """Server mode: refuse root and every user but the daemon user (exit 2)
    before anything runs; None when it may go on (github_cli._wrong_user)."""
    if not config.settings.worker_user:
        return None
    name, uid = gs.current_user()
    if uid != 0 and name == daemon_user:
        return None
    who = "root" if uid == 0 else name
    lines = [
        f"linear {command} must run as the daemon user {daemon_user}, not {who}: "
        "the Linear key file is the daemon's own."
    ]
    if command == "login" and not os.path.lexists(path):
        lines.append(f"fix (as root): {gs.install_line(path, daemon_user)}")
        lines.append("then: " + _as_daemon(daemon_user, command, hint))
    else:
        lines.append("fix: " + _as_daemon(daemon_user, command, hint))
    _err(*lines)
    return 2


def _owner_uid(config: Config, daemon_user: str) -> int | None:
    """Who must own the key: the daemon user on a server, you on a laptop."""
    name, uid = gs.current_user()
    if not config.settings.worker_user or name == daemon_user:
        return uid
    try:
        return pwd.getpwnam(daemon_user).pw_uid
    except KeyError:
        return None


# M4L wave-1 fixes (minor): the mode is set through a descriptor opened
# without following a symlink and checked with fstat, never chmod by path
# (a swap between a check and the chmod would follow the new link).
def _tighten(path: Path, uid: int) -> bool:
    """Set a real directory owned by `uid` to 0700; True when it changed it.
    A symlink, a non-directory or another owner is left alone."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        if info.st_uid != uid or not info.st_mode & 0o077:
            return False
        os.fchmod(fd, 0o700)
        return True
    finally:
        os.close(fd)


# end M4L wave-1 fixes (minor)


def _prepare_dir(config: Config, path: Path, daemon_user: str, hint: str) -> int | None:
    """Create the key dir 0700 when missing; tighten a loose mode of a real
    directory we own. Prints the problem and its fix and returns 2 when it
    cannot."""
    server = bool(config.settings.worker_user)
    name, uid = gs.current_user()
    owner = daemon_user if server else name
    if not os.path.lexists(path):
        try:
            path.mkdir(parents=not server, mode=0o700)
            _tighten(path, uid)  # the umask may have taken bits off; not added
        except OSError as exc:
            _err(
                f"cannot create {path}: {exc.strerror or exc}",
                f"fix (as root): {gs.install_line(path, owner)}",
                f"then: {_login_fix(config, daemon_user, hint)}",
            )
            return 2
        print(f"created {path} (0700)")
    problems = auth.dir_problems(path, owner_uid=uid)
    if problems and _tighten(path, uid):
        print(f"set {path} to mode 0700")
        problems = auth.dir_problems(path, owner_uid=uid)
    if problems:
        q = shlex.quote(str(path))
        for problem in problems:
            _err(problem)
        _err(
            f"fix: move {q} aside, then {gs.install_line(path, owner)}"
            if os.path.islink(path) or not path.is_dir()
            else f"fix: chown {shlex.quote(owner)} {q} && chmod 700 {q}"
        )
        return 2
    return None


def _read_input(
    key_stdin: bool,
    getpass_: Callable[[str], str],
    stdin: TextIO,
    isatty: Callable[[], bool],
) -> str | None:
    """The key as typed (stripped), or None after printing why (exit 2)."""
    if key_stdin:
        text = stdin.readline()
    elif not isatty():
        _err(
            "linear login needs a terminal to ask for the key without echo; "
            "no terminal here. Use --key-stdin to read it from stdin "
            "(never pass the key as an argument)."
        )
        return None
    else:
        try:
            text = getpass_(PROMPT)
        except EOFError:
            text = ""
    text = text.strip()
    if not text:
        _err("no key given; nothing was written")
        return None
    return text


def _login(
    args: argparse.Namespace,
    config: Config,
    hint: str,
    verify: Verify,
    getpass_: Callable[[str], str],
    stdin: TextIO,
    isatty: Callable[[], bool],
) -> int:
    path, configured = _key_dir(config)
    daemon_user = args.daemon_user
    if (refused := _wrong_user(config, daemon_user, hint, "login", path)) is not None:
        return refused
    if (bad := _prepare_dir(config, path, daemon_user, hint)) is not None:
        return bad
    key = _read_input(args.key_stdin, getpass_, stdin, isatty)
    if key is None:
        return 2
    if len(key) > auth.MAX_KEY_BYTES or not auth.KEY_RE.fullmatch(key):
        _err(NOT_A_KEY)  # the input is never echoed
        return 2
    try:
        viewer = asyncio.run(verify(key))
    except Exception as exc:  # the class name only: a message may hold the key
        name = type(exc).__name__
        if name == "LinearAuthError":
            _err(f"Linear did not accept the key ({name}); nothing was written")
        else:
            _err(f"could not check the key with Linear ({name}); nothing was written")
        return 1
    try:
        moved = auth.write_key(path, key, stamp=_stamp())
    except auth.KeyFileError as exc:
        _err(f"could not store the key: {exc}")
        return 1
    print(f"signed in to Linear as {_safe(viewer.name)} ({_safe(viewer.org_name)})")
    print(f"key stored in {path / auth.KEY_FILE} (0600)")
    if moved is not None:
        print(f"the previous key was moved to {moved} (kept; {REVOKE})")
    if configured:
        return 0
    return _record(config, path)


def _record(config: Config, path: Path) -> int:
    """Add linear_config_dir to switchboard.yaml, or print the line to add
    (github_cli._record's shape)."""
    line = gs.setting_line("linear_config_dir", str(path))
    cfg_dir = config.config_dir
    target = (cfg_dir / "switchboard.yaml") if cfg_dir is not None else None
    restart = "restart the daemon (if it runs) so Linear is on"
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

        settings = config.settings.model_copy(update={"linear_config_dir": path})
        home_confinement(config.model_copy(update={"settings": settings}))
    except ValueError as exc:
        first = str(exc).splitlines()[0][:300]
        _err(f"not added to {target}: the daemon would refuse it ({first})")
        return 1
    try:
        backup = gs.append_setting(target, "linear_config_dir", str(path))
    except gs.SetupError as exc:
        print(f"could not add it to {target} ({exc}). Add this line by hand, "
              f"then {restart}:\n  {line}")  # fmt: skip
        return 0
    try:
        reread = load_config(cfg_dir).settings.linear_config_dir
    except Exception as exc:  # validated above; report, never hide it
        _err(f"{target} no longer loads ({type(exc).__name__}); backup: {backup}")
        return 1
    if reread != path:
        _err(f"{target} does not read back linear_config_dir {path}; backup: {backup}")
        return 1
    print(f"added `{line}` to {target} (backup: {backup.name}); {restart}")
    return 0


def _mapping(config: Config, ws: Any) -> list[str]:
    teams = getattr(ws, "teams", {}) or {}
    labels = [str(x).casefold() for x in getattr(ws, "labels", ()) or ()]
    label = config.settings.linear.label
    found = "found" if label.casefold() in labels else "not found in the workspace"
    out = [f'mapping: label "{_safe(label)}" {found}']
    for repo in config.repos:
        if not repo.linear_team:
            continue
        team = _safe(repo.linear_team)
        where = "found" if repo.linear_team in teams else "not found in the workspace"
        project = (
            f" (project {_safe(repo.linear_project)})" if repo.linear_project else ""
        )
        out.append(f"mapping: {repo.alias}: team {team}{project} {where}")
    if len(out) == 1:
        out.append("mapping: no repo has linear_team set")
    return out


def _status(
    args: argparse.Namespace,
    config: Config,
    hint: str,
    verify: Verify,
    workspace: Workspace,
) -> int:
    path, configured = _key_dir(config)
    daemon_user = args.daemon_user
    server = bool(config.settings.worker_user)
    problems: list[tuple[str, str]] = []
    name, uid = gs.current_user()
    if server and (uid == 0 or name != daemon_user):
        problems.append(
            (f"running as {name}: the daemon user {daemon_user} reads this key",
             _as_daemon(daemon_user, "status", hint))
        )  # fmt: skip
    owner = _owner_uid(config, daemon_user)
    settings = config.settings.model_copy(update={"linear_config_dir": path})
    read = auth.read_key(
        config.model_copy(update={"settings": settings}), owner_uid=owner
    )
    viewer: Viewer | None = None
    reason = read.problem
    if read.key is not None:
        try:
            viewer = asyncio.run(verify(read.key))
        except Exception as exc:  # the class name only
            cls = type(exc).__name__
            reason = (
                f"Linear did not accept the key ({cls})"
                if cls == "LinearAuthError"
                else f"could not reach Linear ({cls})"
            )
    print(f"linear: {'on' if configured else 'off (linear_config_dir is not set)'}")
    if viewer is not None:
        who = f"{_safe(viewer.name)} ({_safe(viewer.org_name)})"
        print(f"linear: signed in to Linear as {who}")
    else:
        print(f"linear: not signed in ({reason})")
    where = (
        "linear_config_dir" if configured else "default; not in switchboard.yaml yet"
    )
    print(f"directory: {path} ({where})")
    if read.key is None and read.fix and read.fix != auth.LOGIN:
        problems.append((read.problem or "the key cannot be read", read.fix))
    if viewer is not None:
        try:
            ws = asyncio.run(workspace(read.key or "", config.settings.linear.label))
        except Exception as exc:  # Task 2 absent or Linear unreachable
            print(f"mapping: not checked ({type(exc).__name__})")
        else:
            for line in _mapping(config, ws):
                print(line)
        if not configured:
            line = gs.setting_line("linear_config_dir", str(path))
            problems.append(
                ("switchboard.yaml does not name this directory: the daemon does "
                 "not use it", f"run linear login again, or add `{line}`")
            )  # fmt: skip
    else:
        problems.append(("not signed in", _login_fix(config, daemon_user, hint)))
    for problem, fix in problems:
        print(f"problem: {problem}")
        print(f"  fix: {fix}")
    return 0 if viewer is not None else 1


def _logout(args: argparse.Namespace, config: Config, hint: str) -> int:
    path, _ = _key_dir(config)
    if not args.yes:
        _err(
            f"this moves the daemon's Linear key aside ({path / auth.KEY_FILE}): "
            "Linear intake and write-back stop until the next linear login. "
            "Run it again with --yes."
        )
        return 2
    if (
        refused := _wrong_user(config, args.daemon_user, hint, "logout", path)
    ) is not None:
        return refused
    try:
        moved = auth.disable_key(path, stamp=_stamp())
    except auth.KeyFileError as exc:
        _err(f"could not move the key aside: {exc}")
        return 2
    if moved is None:
        print(f"no Linear key in {path}; nothing to do")
        return 0
    print(f"moved the Linear key to {moved} (kept, never deleted)")
    print(REVOKE)
    return 0
