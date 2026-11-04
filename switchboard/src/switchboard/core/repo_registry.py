"""Register a GitHub repo (M3c Task 9): clone as the daemon user, harden,
append to repos.yaml. Used by `switchboard repo add` and (Task 10) the API.

Order, so that nothing is overwritten or deleted and a failure leaves
repos.yaml byte-identical:

1. Validate the slug, alias and branch, and every setting the add depends on
   (repos_root, the config dir is writable, server-mode group and modes, the
   Codex repos root, laptop home confinement), and dry-run the repos.yaml
   append. All of this runs before any process starts.
2. Take the registry lock: an asyncio lock for this event loop, then an
   exclusive `flock` on `<state dir>/repo-add.lock` (another process: the CLI
   and the daemon). A second add of the same repo waits, then sees the first
   one's entry and is refused.
3. Re-read repos.yaml; refuse a taken alias, a registered path, or an
   existing `<repos_root>/<alias>` (also a dangling symlink).
4. Clone into a staging name next to it (`<alias>.cloning-<stamp>-<pid>`), so
   a clone killed with the daemon never occupies the alias. The git argv is
   GitHubAuth's (`credential.helper=` cleared, then the gh helper scoped to
   github.com, hooks and fsmonitor off, `--` before the URL), under
   CLONE_TIMEOUT, its process group killed on expiry.
5. Detect or verify the default branch, harden the staging dir (server
   mode), rename it to `<alias>`, append to repos.yaml (validated by
   reloading), reload. Hardening first: a crash mid-harden never leaves a
   half-hardened clone at the alias path (M3c Task 9 fixes).

repos.yaml here is `Config.repos_path`: `repos_file` when set (server: a
daemon-owned file, /etc/switchboard stays root-owned), else
<config dir>/repos.yaml. Its line ending (LF or CRLF) and a UTF-8 BOM are
kept.

Any failure or interruption after the clone started moves the directory to
`<alias>.failed-<stamp>` (kept; nothing here deletes anything) and records
`repo.add_failed`. Messages and events carry no token: git's stderr is
redacted and URL credentials are cut.
"""

import asyncio
import contextlib
import fcntl
import grp
import json
import logging
import os
import re
import shutil
import stat
import time
import weakref
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from switchboard.activity import redact
from switchboard.config import (
    LINEAR_TEAM_RE,  # 041
    Config,
    RepoConfig,
    ValidationConfig,  # 041
)
from switchboard.core import repo_guard, worktrees
from switchboard.core.github import GH_BASE_ENVS, GitHubAuth, Runner, run_cmd
from switchboard.core.service import Core
from switchboard.runtimes.home_confine import home_confinement

log = logging.getLogger(__name__)

CLONE_TIMEOUT = 900.0
LOCAL_GIT_TIMEOUT = 60.0
# A second add waits this long for the first (its clone has CLONE_TIMEOUT).
LOCK_WAIT = CLONE_TIMEOUT + 120.0
LOCK_POLL = 0.2
# deploy/codex-worker's REPOS_ROOT: it refuses a git pin outside it.
CODEX_REPOS_ROOT = Path("/srv/switchboard/repos")

_SLUG = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_][A-Za-z0-9._-]{0,99})"
)
_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_BRANCH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}")
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@'\"]+@")

_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


class RepoError(Exception):
    """Operator-readable; ends in a `fix:` when there is one."""

    # M3c Task 10: `conflict` - the alias or its directory is taken (API 409,
    # not 422); `recorded` - `repo.add_failed` was already written.
    conflict: bool = False
    recorded: bool = False
    # end M3c Task 10


class _Failed(RepoError):
    """Already cleaned up and recorded (the clone moved aside, the event written)."""

    recorded = True  # M3c Task 10


@dataclass
class AddProgress:
    """Filled in while `add_repo` runs, for a caller that is interrupted
    (Ctrl-C) before it returns: where a moved-aside clone was kept."""

    kept: Path | None = None


@dataclass(frozen=True)
class AddResult:
    repo: RepoConfig
    # Commands only root can run (chattr +i), printed by `repo add`.
    root_steps: tuple[str, ...]
    # 041: what was left out of the entry, and why (a linear_team that is
    # not a team key or another repo's).
    notes: tuple[str, ...] = ()


# --- validation (no process, no filesystem change) --------------------------


def parse_slug(text: str) -> tuple[str, str]:
    """`owner/name` (a trailing `.git` is dropped) or RepoError."""
    s = text.strip()
    s = s.removesuffix(".git")
    m = _SLUG.fullmatch(s)
    if m is None or m[2] in (".", ".."):
        raise RepoError(f"not a GitHub repo name: {text!r} (want owner/name)")
    return m[1], m[2]


# 041: the orchestrator's add_repo takes a link or a slug.
_GITHUB_URL = re.compile(r"https://github\.com/([^/?#\s]+)/([^/?#\s]+)(?:[/?#]\S*)?")


def parse_github_ref(text: str) -> str:
    """`https://github.com/owner/name[.git][/...]` or `owner/name` -> the
    slug `owner/name`; RepoError for any other host or form."""
    s = text.strip()
    if m := _GITHUB_URL.fullmatch(s):
        owner, name = parse_slug(f"{m[1]}/{m[2]}")
    elif "://" in s or "@" in s or ":" in s:
        raise RepoError(
            f"not a GitHub repo: {s[:200]!r}. Only https://github.com/<owner>/<name> "
            "links or owner/name are added"
        )
    else:
        owner, name = parse_slug(s)
    return f"{owner}/{name}"


# end 041


def check_alias(alias: str) -> str:
    if not _ALIAS.fullmatch(alias):
        raise RepoError(
            f"invalid alias {alias!r}: letters, digits, '.', '_' and '-', "
            "starting with a letter or digit, at most 64"
        )
    return alias


def aliases_in_use(core: Core) -> set[str]:
    """Repo aliases of tasks that are not done or cancelled: the repo list
    reload never drops or changes these (M3c Task 9 fixes)."""
    rows = core.conn.execute(
        "SELECT DISTINCT repo FROM tasks WHERE status NOT IN ('done', 'cancelled')"
    )
    return {row[0] for row in rows}


def _default_alias(name: str) -> str:
    """The repo name as the alias, or a refusal that suggests --alias."""
    if _ALIAS.fullmatch(name):
        return name
    hint = name.lstrip("_.-")[:64].rstrip(".")
    example = f" (e.g. --alias {hint})" if hint and _ALIAS.fullmatch(hint) else ""
    raise RepoError(
        f"the repo name {name[:80]!r} cannot be used as the alias: an alias has "
        "letters, digits, '.', '_' and '-', starts with a letter or digit, at "
        f"most 64. fix: pass --alias <short name>{example}"
    )


def check_branch(branch: str) -> str:
    bad = (
        not _BRANCH.fullmatch(branch)
        or ".." in branch
        or "//" in branch
        or "/." in branch
        or branch.endswith(("/", ".", ".lock"))
    )
    if bad:
        raise RepoError(f"invalid branch name {branch!r}")
    return branch


def lock_path(config: Config) -> Path:
    """The cross-process registry lock: in the daemon's own state dir."""
    return config.settings.db_path.parent / "repo-add.lock"


def _stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def _clean(text: str, limit: int = 300) -> str:
    text = redact(_URL_USERINFO.sub(r"\1***@", text))
    return " ".join(text.split())[:limit]


# --- repos.yaml -------------------------------------------------------------

_REPOS_LINE = re.compile(r"^repos:[ \t]*(#.*)?$", re.M)
# `repos: []`, and (M3c Task 9 fixes) `repos: ~` / `repos: null`: no entries.
_REPOS_EMPTY_FLOW = re.compile(
    r"^repos:[ \t]*(?:\[[ \t]*\]|~|null|Null|NULL)[ \t]*(#.*)?$", re.M
)
_FIRST_ITEM = re.compile(r"^repos:[^\n]*\n(?:[ \t]*(?:#[^\n]*)?\n)*( *)- ", re.M)


def _entry(repo: RepoConfig) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "alias": repo.alias,
        "path": str(repo.path),
        "default_branch": repo.default_branch,
    }
    # M4 Task 12: new entries carry the slug `repo add` cloned (admission
    # reads it); an entry without one gets no `github:` key.
    if repo.github:
        entry["github"] = repo.github
    # end M4 Task 12
    # 041: the orchestrator's add_repo writes these two; `repo add` neither.
    if repo.linear_team is not None:
        entry["linear_team"] = repo.linear_team
    if repo.validation is not None:
        _empty_validation(repo)
        entry["validation"] = {"commands": []}
    # end 041
    # 042 Task 1: Core sets graph mode on add (addendum A4)
    if repo.code_graph:
        entry["code_graph"] = True
    # end 042 Task 1
    return entry


# 041
def _empty_validation(repo: RepoConfig) -> None:
    """The only validation block an add writes is `commands: []`."""
    if repo.validation != ValidationConfig():
        raise RepoError("an added repo's validation block is written empty only")


# end 041


def _appended_text(path: Path, text: str, repo: RepoConfig) -> str:
    """The new file text, validated by parsing it back; RepoError otherwise."""
    fix_hand = f"fix: add the entry to {path} by hand, or repair the file"
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RepoError(
            f"{path} is not valid YAML ({_clean(str(exc), 200)}). {fix_hand}"
        ) from None
    data = {} if data is None else data
    if not isinstance(data, dict):
        raise RepoError(f"{path} must be a mapping with a `repos:` list. {fix_hand}")
    repos = data.get("repos")
    if repos is not None and not isinstance(repos, list):
        raise RepoError(f"`repos:` in {path} is not a list. {fix_hand}")
    old = list(repos or [])
    try:
        for entry in old:
            RepoConfig.model_validate(entry)
    except Exception as exc:
        raise RepoError(f"{path} has an invalid repo entry. {fix_hand}") from exc
    if any(isinstance(r, dict) and r.get("alias") == repo.alias for r in old):
        # M3c Task 10 fixes: a conflict (409 / repo.add_refused).
        raise _conflict(f"alias {repo.alias!r} is already registered in {path}")

    body = text if not text or text.endswith("\n") else text + "\n"
    if "repos" not in data:
        new = body + "repos:\n"
        indent = "  "
    else:
        not_last = list(data)[-1] != "repos"
        flow = _REPOS_EMPTY_FLOW.findall(text)
        block = _REPOS_LINE.findall(text)
        if not_last or len(flow) + len(block) != 1:
            raise RepoError(
                f"cannot append to {path} safely: `repos:` must be the last "
                "top-level key, as a block list (`- alias: ...`) or `repos: []`. "
                "fix: move `repos:` to the end of the file, or add the entry by hand"
            )
        if flow:
            new = _REPOS_EMPTY_FLOW.sub(
                lambda m: "repos:" + (f"  {m[1]}" if m[1] else ""), body, count=1
            )
            indent = "  "
        else:
            new = body
            m = _FIRST_ITEM.search(text)
            indent = m[1] if m else "  "
    q = json.dumps  # a JSON string is a YAML double-quoted scalar
    new += (
        f"{indent}- alias: {q(repo.alias)}\n"
        f"{indent}  path: {q(str(repo.path))}\n"
        f"{indent}  default_branch: {q(repo.default_branch)}\n"
    )
    # M4 Task 12
    if repo.github:
        new += f"{indent}  github: {q(repo.github)}\n"
    # end M4 Task 12
    # 041
    if repo.linear_team is not None:
        new += f"{indent}  linear_team: {q(repo.linear_team)}\n"
    if repo.validation is not None:
        _empty_validation(repo)
        new += f"{indent}  validation:\n{indent}    commands: []\n"
    # end 041
    if repo.code_graph:  # 042 Task 1
        new += f"{indent}  code_graph: true\n"
    try:
        check = yaml.safe_load(new)
    except yaml.YAMLError:
        check = None
    want = {**data, "repos": [*old, _entry(repo)]}
    if check != want:
        raise RepoError(
            f"refusing to write {path}: appending would not give the old entries "
            f"plus {repo.alias!r} (unusual layout). {fix_hand}"
        )
    return new


def _read_yaml_bytes(path: Path) -> bytes:
    if path.is_symlink():
        raise RepoError(
            f"{path} is a symlink; `repo add` replaces the file atomically and "
            "would break it. fix: point config at the real directory"
        )
    try:
        return path.read_bytes() if path.exists() else b""
    except OSError as exc:
        raise RepoError(f"cannot read {path}: {exc}") from exc


# M3c Task 9 fixes: CRLF and a UTF-8 BOM are kept byte for byte.
def _split_text(path: Path, raw: bytes) -> tuple[str, str, str]:
    """(BOM or "", line ending, text with LF line endings)."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RepoError(f"cannot read {path}: {exc}") from exc
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    text = text[len(bom) :]
    newline = "\r\n" if "\r\n" in text else "\n"
    lf = text.replace("\r\n", "\n")
    if "\r" in lf or (newline == "\r\n" and lf.replace("\n", "\r\n") != text):
        raise RepoError(
            f"cannot append to {path} safely: it mixes line endings (LF, CRLF "
            "or CR). fix: convert it to one line ending, or add the entry by hand"
        )
    return bom, newline, lf


def _appended_bytes(path: Path, raw: bytes, repo: RepoConfig) -> bytes:
    bom, newline, text = _split_text(path, raw)
    new = _appended_text(path, text, repo)
    return (bom + new.replace("\n", newline)).encode("utf-8")


def _reserve(base: Path) -> Path:
    """Create an empty file under a name nobody has (O_EXCL): never overwrites."""
    for n in range(1000):
        candidate = base if n == 0 else base.with_name(f"{base.name}.{n}")
        try:
            os.close(os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            continue
        return candidate
    raise RepoError(f"too many files named {base.name}*")


# end M3c Task 9 fixes


def _exclusive_name(base: Path) -> Path:
    for n in range(1000):
        candidate = base if n == 0 else base.with_name(f"{base.name}.{n}")
        if not os.path.lexists(candidate):
            return candidate
    raise RepoError(f"too many files named {base.name}*")


def append_repo_yaml(path: Path, repo: RepoConfig) -> None:
    """Append one entry to repos.yaml, keeping every byte before it.

    The new text is validated by parsing it back (old entries plus this one,
    other keys unchanged) before anything is written; a backup
    `repos.yaml.bak-<UTC stamp>` is kept (never deleted); the file is
    replaced atomically (temp file in the same dir, fsync, os.replace), with
    the old file's mode and group. Callers serialise (add_repo holds the
    registry lock). The line ending (LF/CRLF) and a BOM are kept; the backup
    is a byte copy (shutil.copy2) under a name reserved with O_EXCL."""
    new = _appended_bytes(path, _read_yaml_bytes(path), repo)
    old_stat = path.stat() if path.exists() else None
    if old_stat is not None:
        backup = _reserve(path.with_name(f"{path.name}.bak-{_stamp()}"))
        try:
            shutil.copy2(path, backup)
        except OSError as exc:
            raise RepoError(f"could not back up {path} to {backup}: {exc}") from exc
        with contextlib.suppress(OSError):
            os.chmod(backup, stat.S_IMODE(old_stat.st_mode))
    tmp = _exclusive_name(path.with_name(f".{path.name}.tmp-{os.getpid()}"))
    try:
        with open(tmp, "xb") as fh:
            fh.write(new)
            fh.flush()
            os.fsync(fh.fileno())
        if old_stat is not None:
            os.chmod(tmp, stat.S_IMODE(old_stat.st_mode))
            with contextlib.suppress(OSError):
                os.chown(tmp, -1, old_stat.st_gid)
        os.replace(tmp, path)
    except OSError as exc:
        # The temp file is left for the operator (never deleted here).
        raise RepoError(f"could not write {path}: {exc}") from exc
    with contextlib.suppress(OSError):
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


# --- hardening (server mode) ------------------------------------------------


def harden(path: Path, group: str | None) -> list[str]:
    """deploy/README.md step 6 as the daemon user, for doctor's
    `repo permissions`: `core.sharedRepository=group`; everything in
    `group`; the clone root 2750 and the checkout g+rX,g-w,o-rwx; `.git`
    g+rwX with setgid dirs (worktree commits write there); `.git/config` and
    `.git/hooks` not group-writable. Symlinks are never followed. Returns the
    two `chattr +i` commands only root can run (Linux)."""
    gid = None
    if group:
        try:
            gid = grp.getgrnam(group).gr_gid
        except KeyError:
            raise RepoError(
                f"group {group!r} does not exist. fix: groupadd it"
            ) from None
    git_dir = path / ".git"
    guarded = (git_dir / "config", git_dir / "hooks")
    try:
        worktrees._git(
            path, "config", "core.sharedRepository", "group", timeout=LOCAL_GIT_TIMEOUT
        )
    except worktrees.WorktreeError as exc:
        raise RepoError(f"git config in {path} failed: {_clean(str(exc))}") from None

    def fix(p: Path) -> None:
        st = os.lstat(p)
        if gid is not None and st.st_gid != gid:
            os.chown(p, -1, gid, follow_symlinks=False)
        if stat.S_ISLNK(st.st_mode):
            return
        is_dir = stat.S_ISDIR(st.st_mode)
        mode = stat.S_IMODE(st.st_mode)
        x = 0o010 if is_dir or mode & 0o100 else 0
        new = (mode | 0o040 | x) & ~0o027
        in_git = p == git_dir or git_dir in p.parents
        if in_git:
            new |= 0o020 | (0o2000 if is_dir else 0)
        if p == path:
            new |= 0o2000
        if any(p == g or g in p.parents for g in guarded):
            new &= ~0o020
        os.chmod(p, new)

    try:
        for base, dirs, files in os.walk(path):
            fix(Path(base))
            for name in files:
                fix(Path(base) / name)
            for name in dirs:  # os.walk does not descend into symlinked dirs
                if os.path.islink(Path(base) / name):
                    fix(Path(base) / name)
    except OSError as exc:
        raise RepoError(
            f"could not set group and modes under {path}: {exc}. fix: the daemon "
            f"user must be in group {group!r} (deploy/README.md step 2)"
        ) from exc
    return [f"chattr +i {g}" for g in guarded]


# --- add --------------------------------------------------------------------


def _event(core: Core | None, kind: str, alias: str, **data: Any) -> None:
    if core is None:
        return
    try:
        core.record_event("repo", alias, kind, **data)
    except Exception:
        log.exception("could not record %s for %s", kind, alias)


def _aside(path: Path, alias: str) -> Path | None:
    """Move a failed clone out of the way; kept, never deleted."""
    if not os.path.lexists(path):
        return None
    target = _exclusive_name(path.with_name(f"{alias}.failed-{_stamp()}"))
    try:
        os.rename(path, target)
    except OSError:
        log.exception("could not move %s aside", path)
        return None
    return target


def _same_path(a: Path, b: Path) -> bool:
    if a == b:
        return True
    with contextlib.suppress(OSError, RuntimeError):
        return a.resolve() == b.resolve()
    return False


def _preflight(
    config: Config,
    alias: str,
    *,
    linear_team: str | None = None,  # 041
    empty_validation: bool = False,  # 041
) -> tuple[Path, str | None]:
    """Every check that needs no process: (target path, server group)."""
    s = config.settings
    root = s.repos_root
    if root is None:
        raise RepoError(
            "repos_root is not set in switchboard.yaml. fix: set it (server: "
            f"{CODEX_REPOS_ROOT}, created in deploy/README.md step 2)"
        )
    if not root.is_dir():
        raise RepoError(f"repos_root {root} is not a directory. fix: create it")
    if not os.access(root, os.W_OK | os.X_OK):
        raise RepoError(
            f"the daemon user cannot write repos_root {root}. fix: chown it"
        )
    yaml_path = config.repos_path  # M3c Task 9 fixes: repos_file when set
    if yaml_path is None:
        raise RepoError("this configuration was not loaded from a directory")
    if not os.access(yaml_path.parent, os.W_OK) or (
        yaml_path.exists() and not os.access(yaml_path, os.W_OK)
    ):
        raise RepoError(
            f"the daemon user cannot write {yaml_path} (it is replaced atomically, "
            "so the directory must be writable too). fix: give the daemon user "
            "write access to both, or (server: /etc/switchboard stays root-owned) "
            "set repos_file in switchboard.yaml to a file in a daemon-owned "
            "directory, e.g. /var/lib/switchboard/repos.yaml"
        )
    path = root / alias
    group = None
    if s.worker_user:
        if not s.worker_group:
            raise RepoError(
                "worker_group is not set in switchboard.yaml (server mode). "
                "fix: set worker_group: sbwork"
            )
        try:
            gid = grp.getgrnam(s.worker_group).gr_gid
        except KeyError:
            raise RepoError(
                f"group {s.worker_group!r} does not exist. fix: deploy/README.md step 2"
            ) from None
        if gid not in {os.getgid(), *os.getgroups()}:
            raise RepoError(
                f"the daemon user is not in group {s.worker_group!r}. fix: "
                f"usermod -aG {s.worker_group} <daemon user>, then restart it"
            )
        mode = stat.S_IMODE(root.stat().st_mode)
        if mode & 0o022:
            raise RepoError(
                f"repos_root {root} is group/world-writable ({mode:04o}): workers "
                f"could swap a clone. fix: chmod 2750 {root}"
            )
        if any(a.provider == "codex" for a in config.accounts) and not _same_path(
            root, CODEX_REPOS_ROOT
        ):
            raise RepoError(
                f"repos_root is {root}, but Codex runs need their repos under "
                f"{CODEX_REPOS_ROOT} (deploy/codex-worker validates the git pin). "
                f"fix: set repos_root: {CODEX_REPOS_ROOT}"
            )
        group = s.worker_group
    try:
        home_confinement(
            config.model_copy(
                update={"repos": [*config.repos, RepoConfig(alias=alias, path=path)]}
            )
        )
    except ValueError as exc:
        raise RepoError(f"{exc}") from None
    # The append must be possible before anything is cloned.
    _appended_bytes(
        yaml_path,
        _read_yaml_bytes(yaml_path),
        # 041: with the keys the entry will carry
        RepoConfig(
            alias=alias,
            path=path,
            default_branch="main",
            linear_team=linear_team,
            validation=ValidationConfig() if empty_validation else None,
        ),
    )
    return path, group


@contextlib.asynccontextmanager
async def _registry_lock(config: Config, wait: float = LOCK_WAIT) -> Any:
    loop = asyncio.get_running_loop()
    lock = _locks.get(loop)
    if lock is None:
        lock = _locks[loop] = asyncio.Lock()
    async with lock:
        lp = lock_path(config)
        lp.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lp, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            deadline = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise RepoError(
                            "another `repo add` is still running; retry when it "
                            "has finished"
                        ) from None
                    await asyncio.sleep(LOCK_POLL)
            yield
        finally:
            os.close(fd)  # releases the flock


def _git(repo: Path, *args: str) -> str:
    return worktrees._git(repo, *args, timeout=LOCAL_GIT_TIMEOUT)


def _branch(clone: Path, wanted: str | None) -> str:
    """The default branch, with a local `refs/heads/<branch>` (worktrees branch
    from it). RepoError if it does not exist."""
    if wanted is None:
        try:
            ref = _git(clone, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        except worktrees.WorktreeError:
            raise RepoError(
                "the default branch could not be detected (empty repo?). fix: "
                "pass --default-branch"
            ) from None
        wanted = check_branch(ref.removeprefix("origin/"))
    try:
        _git(clone, "rev-parse", "--verify", "--quiet", f"refs/heads/{wanted}")
        return wanted
    except worktrees.WorktreeError:
        pass
    try:
        _git(clone, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{wanted}")
    except worktrees.WorktreeError:
        raise RepoError(
            f"default branch {wanted!r} does not exist in the clone"
        ) from None
    # --no-track: no upstream entry in .git/config (made immutable later).
    _git(clone, "branch", "--no-track", wanted, f"refs/remotes/origin/{wanted}")
    return wanted


async def add_repo(
    config: Config,
    auth: GitHubAuth,
    slug: str,
    *,
    alias: str | None = None,
    default_branch: str | None = None,
    core: Core | None = None,
    runner: Runner = run_cmd,
    environ: Mapping[str, str] | None = None,
    progress: AddProgress | None = None,
    # 041: the orchestrator's add_repo (inside its turn): a team to route,
    # `validation: {commands: []}`, a shorter clone and lock wait.
    linear_team: str | None = None,
    empty_validation: bool = False,
    clone_timeout: float = CLONE_TIMEOUT,
    lock_wait: float | None = None,
    # end 041
) -> AddResult:
    owner, name = parse_slug(slug)
    alias = check_alias(alias) if alias is not None else _default_alias(name)
    if default_branch is not None:
        check_branch(default_branch)
    full = f"{owner}/{name}"
    # 041: a team key that is not one is left out (with a note), never written
    notes: list[str] = []
    if linear_team is not None and not LINEAR_TEAM_RE.match(linear_team):
        notes.append(
            f"linear_team {linear_team[:40]!r} is not a Linear team key "
            "(letters and digits, at most 10); the repo was added without it"
        )
        linear_team = None
    # end 041
    _preflight(
        config, alias, linear_team=linear_team, empty_validation=empty_validation
    )

    in_use = aliases_in_use(core) if core is not None else None
    async with _registry_lock(config, LOCK_WAIT if lock_wait is None else lock_wait):
        config.reload_repos(in_use=in_use)
        # 041: a team another repo routes stays its own (checked under the
        # lock, on the list just re-read)
        if linear_team is not None and (
            taken := next(
                (r.alias for r in config.repos if r.linear_team == linear_team), None
            )
        ):
            notes.append(
                f"Linear team {linear_team} already routes to {taken!r}; {alias} "
                "was added without linear_team (set it in repos.yaml to move the "
                "team)"
            )
            linear_team = None
        # end 041
        # again: the file may have changed
        path, group = _preflight(
            config, alias, linear_team=linear_team, empty_validation=empty_validation
        )
        if core is not None:
            # M3c final review: the same repo under a second alias, checked
            # under the lock, so the CLI refuses it too and of a CLI and an
            # API add racing under two aliases only the first registers it.
            other = registered_slugs(core, config).get(full.lower())
            if other is not None:
                raise _conflict(
                    f"{full} is already registered (as {other!r}); nothing was changed"
                )
        for r in config.repos:
            if r.alias == alias or _same_path(r.path, path):
                raise _conflict(
                    f"{'alias ' + repr(alias) if r.alias == alias else str(path)} is "
                    f"already registered (as {r.alias!r}); nothing was changed"
                )
        if os.path.lexists(path):
            raise _conflict(
                f"{path} already exists; pick another --alias or move it away "
                "(nothing was changed)"
            )
        staging = _exclusive_name(
            path.with_name(f"{alias}.cloning-{_stamp()}-{os.getpid()}")
        )
        where = staging
        registered = False

        def failed(reason: str) -> RepoError:
            moved = _aside(where, alias)
            if progress is not None:
                progress.kept = moved
            _event(core, "repo.add_failed", alias, slug=full, reason=reason)
            kept = f" (kept at {moved})" if moved else ""
            return _Failed(f"{reason}{kept}; repos.yaml was not changed")

        _event(core, "repo.clone_started", alias, slug=full)
        env_base = os.environ if environ is None else environ
        base = {k: env_base[k] for k in GH_BASE_ENVS if k in env_base}
        argv = auth.git_argv(
            ["clone", "--", f"https://github.com/{full}.git", str(staging)]
        )
        try:
            res = await runner(argv, auth.env(base), clone_timeout)
            if res.timed_out:
                raise failed(f"clone of {full} timed out after {clone_timeout:g}s")
            if res.code != 0:
                lines = [
                    ln
                    for ln in res.err.splitlines()
                    if not ln.startswith("Cloning into")
                ]
                detail = _clean("\n".join(lines)) or f"exit {res.code}"
                raise failed(f"clone failed for {full}: {detail}")
            branch = await asyncio.to_thread(_branch, staging, default_branch)
            # 042 Task 1: graph mode, and its output never committed (A4)
            graph = config.settings.code_graph.enabled
            if graph:
                from switchboard.core import code_graph

                await asyncio.to_thread(code_graph.ensure_exclude, staging)
            # end 042 Task 1
            # M3c Task 9 fixes: harden the staging dir, then rename, then
            # append: the alias path only ever holds a hardened clone.
            steps: list[str] = []
            if group is not None:
                await asyncio.to_thread(harden, staging, group)
                steps = repo_guard.chattr_steps(path)
            if os.path.lexists(path):
                raise failed(f"{path} appeared during the clone")
            os.rename(staging, path)
            where = path
            # M4 Task 12: `github:` is the slug that was cloned.
            repo = RepoConfig(
                alias=alias,
                path=path,
                default_branch=branch,
                github=full,
                # 041
                linear_team=linear_team,
                validation=ValidationConfig() if empty_validation else None,
                # end 041
                code_graph=True if graph else None,  # 042 Task 1
            )
            # end M4 Task 12
            # Not in a thread: a cancellation must not land while the file is
            # being replaced (the clone would be moved aside under its entry).
            assert config.repos_path is not None  # checked by _preflight
            append_repo_yaml(config.repos_path, repo)
            registered = True
        except RepoError as exc:
            if registered or isinstance(exc, _Failed):
                raise
            raise failed(str(exc)) from None
        except Exception as exc:
            log.exception("repo add %s failed", full)
            raise failed(
                f"repo add failed: {_clean(str(exc)) or type(exc).__name__}"
            ) from None
        except BaseException:  # cancelled or interrupted: same cleanup, re-raised
            if not registered:
                failed("interrupted")
            raise
        config.reload_repos(force=True, in_use=in_use)
        # M4S Task 13: the fresh clone's .git/config is the laptop guard's
        # first record (`repo_add`); never fails the add.
        if core is not None:
            await worktrees.record_added_repo(core, repo, config)
        # end M4S Task 13
        # M3c Task 10 fixes: the root steps travel with the event (the API's
        # add-status shows them; RepoGuard decides whether they are pending).
        _event(
            core,
            "repo.added",
            alias,
            slug=full,
            path=str(path),
            branch=branch,
            root_steps=list(steps),
        )
        return AddResult(repo, tuple(steps), tuple(notes))  # 041: notes


# M3c Task 10: the API validates before it answers 202 and starts the clone
# in the background.
def preflight(
    config: Config,
    slug: str,
    alias: str | None,
    default_branch: str | None = None,
    core: Core | None = None,
) -> str:
    """Every check `add_repo` makes before its lock, plus the taken-alias and
    taken-path checks it repeats under the lock. Starts no process and
    changes nothing on disk. Returns the alias; RepoError otherwise, with
    `conflict = True` when the alias, its path or its directory is taken,
    or (with `core`) the repo was already added under an alias that is still
    configured. `add_repo` checks all of it again under the registry lock
    (the race guard): this only makes the common refusals synchronous."""
    owner, name = parse_slug(slug)
    # M3c Task 10 fixes: the default alias gets the --alias hint.
    alias = check_alias(alias) if alias is not None else _default_alias(name)
    if default_branch is not None:
        check_branch(default_branch)
    config.reload_repos()
    if core is not None:
        # M3c Task 10 fixes: the same repo under a second alias.
        other = registered_slugs(core, config).get(f"{owner}/{name}".lower())
        if other is not None:
            raise _conflict(
                f"{owner}/{name} is already registered (as {other!r}); "
                "nothing was changed"
            )
    root = config.settings.repos_root
    path = root / alias if root is not None else None
    for r in config.repos if path is not None else ():
        if r.alias == alias or _same_path(r.path, path):
            raise _conflict(
                f"{'alias ' + repr(alias) if r.alias == alias else str(path)} is "
                f"already registered (as {r.alias!r}); nothing was changed"
            )
    if path is not None and os.path.lexists(path):
        raise _conflict(
            f"{path} already exists; pick another alias or move it away "
            "(nothing was changed)"
        )
    _preflight(config, alias)  # settings, permissions, the repos.yaml dry run
    return alias


# M3c Task 10 fixes
def _conflict(message: str) -> RepoError:
    """A refusal because the alias, its path, its directory or the repo is
    taken: an API 409, recorded as `repo.add_refused` (never `add_failed`,
    which would make an added alias read as failed)."""
    err = RepoError(message)
    err.conflict = True
    return err


def registered_slugs(core: Core, config: Config) -> dict[str, str]:
    """Lower-cased `owner/name` -> alias, for `repo.added` events whose alias
    is still in the repo list."""
    aliases = {r.alias for r in config.repos}
    out: dict[str, str] = {}
    for row in core.conn.execute(
        "SELECT subject_id, data_json FROM events WHERE kind = 'repo.added'"
        " AND subject_type = 'repo' ORDER BY id"
    ):
        try:
            slug = json.loads(row["data_json"]).get("slug")
        except (ValueError, AttributeError):
            continue
        if isinstance(slug, str) and row["subject_id"] in aliases:
            out[slug.lower()] = row["subject_id"]
    return out


def lock_free(config: Config) -> bool:
    """Whether nobody holds the registry lock now (no `repo add` runs in any
    process). Takes the flock without waiting and releases it at once."""
    lp = lock_path(config)
    try:
        fd = os.open(lp, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return False  # cannot tell: assume someone does
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    finally:
        os.close(fd)  # releases the flock, if taken
    return True


# end M3c Task 10 fixes


# end M3c Task 10
