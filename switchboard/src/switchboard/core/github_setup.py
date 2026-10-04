"""The daemon's GitHub login, made easy (M3c github login).

Shared by `switchboard github login|status|logout` (github_cli.py), the
dashboard's `GET /api/github` (web/github_status.py) and doctor's fix line.

- The directory: `gh_config_dir` when set, else the default: server mode
  (worker_user set) SERVER_GH_DIR, laptop `<state dir>/gh` (the directory
  of db_path, which laptop home confinement already denies). Never
  ~/.config/gh.
- `probe` asks `gh auth status` (and, when its text names no account, `gh
  api user`) through the injectable runner with the pinned GitHubAuth env.
  Only the login name (validated) and the scope names (validated) come back:
  gh's output can carry the token and is never returned or printed.
- `append_setting` adds one top-level `key: value` line to switchboard.yaml,
  keeping every byte before it: validated by parsing the new text back (the
  old mapping plus the key) and by building Settings from it, then a backup
  `switchboard.yaml.bak-<UTC stamp>` (kept, never deleted) and an atomic
  replace (temp file in the same directory, fsync, os.replace) with the old
  file's mode.
"""

import contextlib
import json
import os
import pwd
import re
import shlex
import stat
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from switchboard.config import Config, Settings
from switchboard.core.github import (
    GH_BASE_ENVS,
    GH_HOST,
    TOKEN_ENVS,
    GitHubAuth,
    GitHubError,
    Runner,
    gh_json,
    run_cmd,
)

# Read at call time (tests point it at a temp dir: they cannot create /srv).
SERVER_GH_DIR = Path("/srv/switchboard/gh")
LOGIN_ARGS = (
    "auth",
    "login",
    "--hostname",
    GH_HOST,
    "--git-protocol",
    "https",
    "--insecure-storage",
)
PROBE_TIMEOUT = 20.0
# Names in the operator's environment that gh would take over the pinned dir.
ENV_NAMES = (*TOKEN_ENVS, "GH_CONFIG_DIR")
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_SCOPE = re.compile(r"[a-z][a-z0-9_:]{0,40}")
_ACCOUNT = re.compile(r"Logged in to \S+ (?:account|as) ([A-Za-z0-9-]{1,39})\b")


class SetupError(Exception):
    pass


def current_user() -> tuple[str, int]:
    """(name, uid) of the effective user; tests replace it."""
    uid = os.geteuid()
    try:
        return pwd.getpwuid(uid).pw_name, uid
    except KeyError:
        return str(uid), uid


def gh_dir(config: Config) -> tuple[Path, bool]:
    """(the gh config dir, whether switchboard.yaml names it)."""
    s = config.settings
    if s.gh_config_dir is not None:
        return s.gh_config_dir, True
    if s.worker_user:
        return SERVER_GH_DIR, False
    return s.db_path.parent.absolute() / "gh", False


def gh_auth_for(config: Config, path: Path) -> GitHubAuth:
    return GitHubAuth(str(config.settings.gh_cli or "gh"), path)


def switchboard_exe() -> str:
    """The running `switchboard` executable (absolute) when that is what
    runs, so a printed line runs as written under sudo; else `switchboard`."""
    argv0 = sys.argv[0] if sys.argv else ""
    if os.path.basename(argv0) == "switchboard" and os.sep in argv0:
        return shlex.quote(os.path.abspath(argv0))
    return "switchboard"


def config_flag(config_hint: str | None) -> str:
    return f" --config {shlex.quote(config_hint)}" if config_hint else ""


def login_fix(config: Config, daemon_user: str, config_hint: str | None) -> str:
    """The command that signs the daemon in: as the daemon user on a server."""
    cmd = f"{switchboard_exe()} github login{config_flag(config_hint)}"
    if config.settings.worker_user:
        return f"sudo -u {shlex.quote(daemon_user)} {cmd}"
    return cmd


def install_line(path: Path, daemon_user: str) -> str:
    user = shlex.quote(daemon_user)
    return f"install -d -o {user} -g {user} -m 0700 {shlex.quote(str(path))}"


def dir_problems(
    path: Path, *, owner_uid: int, owner_name: str, server: bool
) -> list[tuple[str, str]]:
    """(problem, fix) for the gh dir: missing, not a directory, mode not
    0700, owned by someone other than owner_uid. Nothing is changed."""
    q = shlex.quote(str(path))
    try:
        info = os.stat(path)
    except FileNotFoundError:
        fix = (
            install_line(path, owner_name)
            if server
            else f"{switchboard_exe()} github login"
        )
        return [(f"{path} does not exist", fix)]
    except OSError as exc:
        why = f"cannot stat {path}: {exc.strerror or exc}"
        return [(why, f"run this as {owner_name}, the user that owns it")]
    problems: list[tuple[str, str]] = []
    if not stat.S_ISDIR(info.st_mode):
        fix = f"move it aside, then {install_line(path, owner_name)}"
        return [(f"{path} is not a directory", fix)]
    if info.st_mode & 0o077:
        loose = f"{path} has mode {info.st_mode & 0o777:o} (want 700)"
        problems.append((loose, f"chmod 700 {q}"))
    if info.st_uid != owner_uid:
        user = shlex.quote(owner_name)
        problems.append(
            (f"{path} is owned by uid {info.st_uid}, not {owner_name}",
             f"chown -R {user}:{user} {q}")
        )  # fmt: skip
    return problems


def env_problems(environ: Mapping[str, str]) -> list[tuple[str, str]]:
    """A GitHub token (or GH_CONFIG_DIR) in the operator's environment: the
    commands here never pass it on, but the daemon must not have it."""
    names = [n for n in ENV_NAMES if environ.get(n)]
    if not names:
        return []
    return [
        (
            f"{', '.join(names)} is set in this environment (ignored here; the "
            "pinned gh config dir is the only credential, and the daemon's "
            "unit and env file must not set it)",
            "unset " + " ".join(names),
        )
    ]


@dataclass(frozen=True)
class GhStatus:
    signed_in: bool
    login: str | None = None
    scopes: list[str] = field(default_factory=list)
    # A short reason when not signed in or unknown (never gh's output).
    reason: str | None = None


def _base_env() -> dict[str, str]:
    return {k: os.environ[k] for k in GH_BASE_ENVS if k in os.environ}


def parse_status(text: str) -> tuple[str | None, list[str]]:
    """(login, scopes) from `gh auth status` text; everything else dropped."""
    login = None
    if m := _ACCOUNT.search(text):
        login = m[1] if _LOGIN.fullmatch(m[1]) else None
    scopes: list[str] = []
    for line in text.splitlines():
        if "Token scopes:" in line:
            raw = re.findall(r"'([^']*)'", line.split("Token scopes:", 1)[1])
            scopes = [x for x in raw if _SCOPE.fullmatch(x)][:30]
            break
    return login, scopes


async def probe(
    auth: GitHubAuth, runner: Runner = run_cmd, timeout: float = PROBE_TIMEOUT
) -> GhStatus:
    """Whether gh is signed in to github.com in auth.config_dir. Never raises
    for gh's sake; never returns gh's output."""
    res = await runner(
        [auth.gh, "auth", "status", "--hostname", GH_HOST],
        auth.env(_base_env()),
        timeout,
    )
    if res.timed_out:
        return GhStatus(False, reason=f"gh auth status timed out after {timeout:g}s")
    if res.code == 127 and not res.out:
        return GhStatus(False, reason=f"cannot run {auth.gh} (exit 127)")
    if res.code != 0:
        return GhStatus(False, reason="gh is not signed in to github.com")
    login, scopes = parse_status(res.out + "\n" + res.err)
    if login is None:
        try:
            data = await gh_json(auth, ["api", "user"], timeout, runner)
        except GitHubError:
            data = None
        name = data.get("login") if isinstance(data, dict) else None
        if isinstance(name, str) and _LOGIN.fullmatch(name):
            login = name
    return GhStatus(True, login, scopes)


# --- switchboard.yaml -------------------------------------------------------


def _stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def _reserve(base: Path) -> Path:
    """Create an empty file under a name nobody has (O_EXCL)."""
    for n in range(1000):
        candidate = base if n == 0 else base.with_name(f"{base.name}.{n}")
        try:
            os.close(os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            continue
        return candidate
    raise SetupError(f"too many files named {base.name}*")


def writable(path: Path) -> bool:
    """Whether this user can replace `path` atomically (the file and its
    directory writable; not a symlink, which a replace would break)."""
    return (
        path.is_file()
        and not path.is_symlink()
        and os.access(path, os.W_OK)
        and os.access(path.parent, os.W_OK)
    )


def setting_line(key: str, value: str) -> str:
    return f"{key}: {json.dumps(value)}"  # a JSON string is a YAML scalar


def appended_text(path: Path, raw: bytes, key: str, value: str) -> bytes:
    """The new file bytes, validated; SetupError otherwise."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SetupError(f"cannot read {path}: {exc}") from None
    bom = "﻿" if text.startswith("﻿") else ""
    body = text[len(bom) :]
    newline = "\r\n" if "\r\n" in body else "\n"
    lf = body.replace("\r\n", "\n")
    if "\r" in lf:
        raise SetupError(f"{path} mixes line endings")
    try:
        data = yaml.safe_load(lf)
    except yaml.YAMLError:
        raise SetupError(f"{path} is not valid YAML") from None
    data = {} if data is None else data
    if not isinstance(data, dict):
        raise SetupError(f"{path} is not a mapping")
    if key in data:
        raise SetupError(f"{path} already sets {key}")
    sep = "" if not lf or lf.endswith("\n") else "\n"
    new = lf + sep + setting_line(key, value) + "\n"
    try:
        check = yaml.safe_load(new)
    except yaml.YAMLError:
        check = None
    if check != {**data, key: value}:
        raise SetupError(
            f"appending to {path} would not give the old settings plus {key} "
            "(unusual layout)"
        )
    try:
        Settings(**check)
    except Exception as exc:
        first = str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__
        raise SetupError(f"{path} would not load ({first})") from None
    return (bom + new.replace("\n", newline)).encode("utf-8")


def append_setting(path: Path, key: str, value: str) -> Path:
    """Append `key: value` to switchboard.yaml (see the module doc). Returns
    the backup's path; SetupError when nothing was written."""
    if path.is_symlink():
        raise SetupError(f"{path} is a symlink; a replace would break it")
    try:
        raw = path.read_bytes()
        old = path.stat()
    except OSError as exc:
        raise SetupError(f"cannot read {path}: {exc.strerror or exc}") from None
    new = appended_text(path, raw, key, value)
    backup = _reserve(path.with_name(f"{path.name}.bak-{_stamp()}"))
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{time.monotonic_ns()}")
    try:
        backup.write_bytes(raw)
        os.chmod(backup, stat.S_IMODE(old.st_mode))
        with open(tmp, "xb") as fh:
            fh.write(new)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, stat.S_IMODE(old.st_mode))
        with contextlib.suppress(OSError):
            os.chown(tmp, -1, old.st_gid)
        os.replace(tmp, path)
    except OSError as exc:
        # A temp file left behind is the operator's to look at (never deleted).
        raise SetupError(f"could not write {path}: {exc.strerror or exc}") from None
    with contextlib.suppress(OSError):
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return backup
