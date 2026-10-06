"""M5 Task 6: `switchboard backup --config <dir> --out <dir>` (spec §9.1).

Takes `<out>/switchboard-backup-<YYYYMMDDTHHMMSSZ>/` (`-2`, `-3`, ... when
the name exists; never overwritten, never pruned) while the daemon runs:

1. the graph saves file, then 2. Core's database, each with SQLite's online
   backup API from a read-only connection (never `cp`: the main file alone
   misses the WAL). Saves first, so the copy of Core is never older than the
   copy of the saves (Core is authoritative; an older save changes nothing).
   A missing saves file is recorded `absent`.
3. ALLOWLIST, the other state files: `publication/` and `repos.yaml` (when
   the repo list lives in the state dir). Regular files only; a symlink is
   never followed (S6). Nothing else: not `gh/`, `linear/`, `git/`,
   `hooks/`, `validation/` or `repo-add.lock`.
4. `manifest.json` (Manifest): versions, the LangGraph pins, and per file its
   size, sha256 and copy order.

A backup is a secret (S8): it holds Core's install secret and run messages.
The directory is 0700 and every file 0600, and `--out` may not be anywhere
an agent can read (a worktree, a repo, an account dir, the gh or Linear dir)
nor in a group- or world-writable directory. Only the state dir's owner may
run it (S4): SQLite may create `-wal`/`-shm` files next to a database it
reads, and a root-owned one would lock the daemon out. A refusal is exit 2,
one line, nothing written; a copy that fails half-way is exit 1 and is left
as is, without a manifest.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pwd
import shutil
import sqlite3
import stat
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from urllib.parse import quote

from switchboard.config import Config, add_config_argument
from switchboard.workflow.graph import deps
from switchboard.workflow.graph.saves import saves_path

# S6: after the two databases, exactly these state-dir entries; nothing else.
ALLOWLIST = ("publication", "repos.yaml")
PREFIX = "switchboard-backup-"
DESCRIPTION = (
    "Back up the daemon's state while it runs: the graph saves file, then\n"
    "Core's database (SQLite's online backup API), then publication/ and\n"
    "repos.yaml, with a manifest.json (sizes, sha256, versions). Nothing\n"
    "else: no gh token, no Linear key, no git credentials.\n\n"
    "A backup is a secret (Core's install secret, run messages): it is\n"
    "written 0700/0600 under --out, which may not be in a worktree, a repo\n"
    "or an account dir, nor in a group- or world-writable directory. Run it\n"
    "as the daemon user: sudo -u <user> switchboard backup --out DIR.\n\n"
    "exit codes: 0 taken; 1 failed half-way (the partial directory is kept,\n"
    "without manifest.json); 2 refused (nothing written)."
)


class BackupRefused(Exception):
    """One line for the operator; nothing was written."""


class BackupFailed(Exception):
    """A copy failed after the backup directory was made (it is kept)."""


@dataclass
class FileEntry:
    name: str
    order: int
    status: str  # "copied" | "absent"
    bytes: int | None = None
    sha256: str | None = None


@dataclass
class Manifest:
    switchboard_version: str
    schema_version: int | None
    langgraph_pins: dict[str, str]
    taken_at: str
    daemon_user: str
    files: list[FileEntry] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2) + "\n"


def add_parsers(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "backup",
        help="back up the daemon's state (online, allowlisted, 0700/0600)",
        description=DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add_config_argument(p)
    p.add_argument(
        "--out",
        type=Path,
        required=True,
        help="the directory to put the backup directory in (created 0700 "
        "when missing; its parent must not be group- or world-writable)",
    )


def _now() -> datetime:
    return datetime.now(UTC)


def run(args: argparse.Namespace, config: Config) -> int:
    try:
        backup = take_backup(config, args.out, now=_now())
    except BackupRefused as exc:
        print(f"switchboard backup: {exc}", file=sys.stderr)
        return 2
    except BackupFailed as exc:
        print(f"switchboard backup: {exc}", file=sys.stderr)
        return 1
    manifest = json.loads((backup / "manifest.json").read_text())
    print(backup)
    for entry in manifest["files"]:
        if entry["status"] == "absent":
            print(f"  {entry['order']}. {entry['name']}: absent")
        else:
            print(
                f"  {entry['order']}. {entry['name']}: {entry['bytes']} bytes,"
                f" sha256 {entry['sha256']}"
            )
    for entry in manifest["skipped"]:
        print(f"skipped {entry['name']}: {entry['reason']}", file=sys.stderr)
    return 0


def take_backup(config: Config, out: Path, *, now: datetime) -> Path:
    """Take one backup into a new directory under ``out`` and return it."""
    settings = config.settings
    state = settings.db_path.parent
    out = Path(os.path.abspath(Path(out).expanduser()))
    _check_owner(config, state, out)  # S4: before anything is opened
    core_db = settings.db_path
    saves = saves_path(settings)
    if not _regular(core_db):
        raise BackupRefused(
            f"no Core database at {core_db} (a regular file): nothing to back up"
        )
    saves_present = os.path.lexists(saves)
    if saves_present and not _regular(saves):
        raise BackupRefused(f"{saves} is not a regular file; nothing was written")
    target = _check_out(config, out)  # S8
    backup = _make_dir(target, now)
    manifest = Manifest(
        switchboard_version=_version(),
        schema_version=None,
        langgraph_pins=dict(deps.PINS),
        taken_at=now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        daemon_user=_user(os.geteuid()),
    )
    try:
        name = _rel(saves, state)
        if saves_present:
            _sqlite_copy(saves, _dest(backup, name))
            manifest.files.append(_entry(backup, name, 1))
        else:
            manifest.files.append(FileEntry(name=name, order=1, status="absent"))
        name = _rel(core_db, state)
        manifest.schema_version = _sqlite_copy(core_db, _dest(backup, name))
        manifest.files.append(_entry(backup, name, 2))
        for name, skipped in _allowlisted(config, state):
            if skipped:
                manifest.skipped.append({"name": name, "reason": skipped})
                continue
            if _copy_file(state / name, _dest(backup, name)):
                manifest.files.append(_entry(backup, name, len(manifest.files) + 1))
            else:
                manifest.skipped.append(
                    {"name": name, "reason": "not a regular file (never followed)"}
                )
        _write_private(backup / "manifest.json", manifest.to_json().encode())
    except (OSError, sqlite3.Error) as exc:
        raise BackupFailed(
            f"the backup in {backup} is incomplete ({exc}); it was kept, without"
            " manifest.json"
        ) from exc
    return backup


# --- refusals -----------------------------------------------------------------


def _check_owner(config: Config, state: Path, out: Path) -> None:
    try:
        st = os.stat(state)
    except FileNotFoundError:
        raise BackupRefused(
            f"no state dir at {state} (db_path's directory): nothing to back up"
        ) from None
    if st.st_uid != os.geteuid():
        owner = _user(st.st_uid)
        cfg = config.config_dir or "<config dir>"
        raise BackupRefused(
            f"{state} belongs to {owner}; run it as the daemon user: sudo -u"
            f" {owner} switchboard backup --config {cfg} --out {out}"
        )


def _agent_places(config: Config) -> list[tuple[str, Path]]:
    """Where an agent can read (S8): a backup is never put under these."""
    settings = config.settings
    places = [("worktree_root", settings.worktree_root)]
    places += [(f"repo {r.alias}", r.path) for r in config.repos]
    places += [(f"account {a.alias}", a.config_dir) for a in config.accounts]
    if settings.gh_config_dir is not None:
        places.append(("gh_config_dir", settings.gh_config_dir))
    if settings.linear_config_dir is not None:
        places.append(("linear_config_dir", settings.linear_config_dir))
    return places


def _check_out(config: Config, out: Path) -> Path:
    real = Path(os.path.realpath(out))
    for label, place in _agent_places(config):
        where = Path(os.path.realpath(place))
        if real == where or where in real.parents:
            raise BackupRefused(
                f"--out {out} is inside {label} ({place}), which an agent can"
                " read; a backup holds secrets: pick a directory outside every"
                " worktree, repo and account dir"
            )
    parent = real.parent
    try:
        pst = os.stat(parent)
    except FileNotFoundError:
        raise BackupRefused(f"--out's parent {parent} does not exist") from None
    if not stat.S_ISDIR(pst.st_mode):
        raise BackupRefused(f"--out's parent {parent} is not a directory")
    if stat.S_IMODE(pst.st_mode) & 0o022:
        raise BackupRefused(
            f"--out's parent {parent} is group- or world-writable; a backup"
            f" holds secrets: chmod go-w {parent}, or pick another --out"
        )
    try:
        ost = os.stat(real)
    except FileNotFoundError:
        return real
    if not stat.S_ISDIR(ost.st_mode):
        raise BackupRefused(f"--out {out} is not a directory")
    if stat.S_IMODE(ost.st_mode) & 0o022:
        raise BackupRefused(
            f"--out {out} is group- or world-writable; a backup holds secrets:"
            f" chmod go-w {real}, or pick another --out"
        )
    return real


# --- writing ------------------------------------------------------------------


def _make_dir(target: Path, now: datetime) -> Path:
    if not target.exists():
        os.mkdir(target, 0o700)
        os.chmod(target, 0o700)
    base = PREFIX + now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    n = 1
    while True:
        path = target / (base if n == 1 else f"{base}-{n}")
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            n += 1
            continue
        os.chmod(path, 0o700)  # whatever the umask
        return path


def _dest(backup: Path, name: str) -> Path:
    dest = backup / name
    parent = dest.parent
    missing = []
    while parent != backup and not parent.exists():
        missing.append(parent)
        parent = parent.parent
    for folder in reversed(missing):
        os.mkdir(folder, 0o700)
        os.chmod(folder, 0o700)
    return dest


def _open_private(dest: Path) -> int:
    fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)  # whatever the umask
    return fd


def _write_private(dest: Path, data: bytes) -> None:
    with os.fdopen(_open_private(dest), "wb") as f:
        f.write(data)


def _sqlite_copy(src: Path, dest: Path) -> int:
    """SQLite's online backup from a read-only connection into a new 0600
    file (one step: one read snapshot, however busy the writer); returns the
    source's schema version (PRAGMA user_version), read without opening the
    copy, which would leave SQLite side files in the backup."""
    os.close(_open_private(dest))
    source = sqlite3.connect(f"file:{quote(str(src))}?mode=ro", uri=True)
    try:
        target = sqlite3.connect(dest)
        try:
            source.backup(target)
        finally:
            target.close()
        return int(source.execute("PRAGMA user_version").fetchone()[0])
    finally:
        source.close()


def _copy_file(src: Path, dest: Path) -> bool:
    """shutil.copy2 without following a symlink or widening the mode: the
    bytes and times, into a new 0600 file. False: not a regular file."""
    try:
        fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        if os.path.islink(src):
            return False
        raise
    with os.fdopen(fd, "rb") as fin:
        st = os.fstat(fin.fileno())
        if not stat.S_ISREG(st.st_mode):
            return False
        with os.fdopen(_open_private(dest), "wb") as fout:
            shutil.copyfileobj(fin, fout)
    os.utime(dest, ns=(st.st_atime_ns, st.st_mtime_ns), follow_symlinks=False)
    return True


def _allowlisted(config: Config, state: Path) -> list[tuple[str, str]]:
    """(name relative to the state dir, "" or why it is skipped), sorted."""
    found: list[tuple[str, str]] = []
    pub = state / "publication"
    if os.path.lexists(pub):
        if os.path.islink(pub) or not pub.is_dir():
            found.append(("publication", "not a plain directory (never followed)"))
        else:
            for dirpath, dirnames, filenames in os.walk(pub):
                folder = Path(dirpath)
                for d in sorted(dirnames):
                    if os.path.islink(folder / d):
                        rel = _rel(folder / d, state)
                        found.append((rel, "a symlink (never followed)"))
                dirnames[:] = sorted(
                    d for d in dirnames if not os.path.islink(folder / d)
                )
                for f in sorted(filenames):
                    path = folder / f
                    if os.path.islink(path) or not path.is_file():
                        found.append((_rel(path, state), "not a regular file"))
                    else:
                        found.append((_rel(path, state), ""))
    repos = config.repos_path
    if repos is not None and os.path.lexists(repos):
        real_state = Path(os.path.realpath(state))
        real_repos = Path(os.path.realpath(repos))
        if real_state in real_repos.parents:  # a server's repo list, not config
            found.append((str(real_repos.relative_to(real_state)), ""))
    return found


# --- helpers ------------------------------------------------------------------


def _regular(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


def _rel(path: Path, state: Path) -> str:
    try:
        return str(Path(path).relative_to(state))
    except ValueError:
        return Path(path).name


def _entry(backup: Path, name: str, order: int) -> FileEntry:
    digest = hashlib.sha256()
    size = 0
    with open(backup / name, "rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
            size += len(chunk)
    return FileEntry(
        name=name, order=order, status="copied", bytes=size, sha256=digest.hexdigest()
    )


def _user(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def _version() -> str:
    try:
        return metadata.version("switchboard")
    except metadata.PackageNotFoundError:
        return "unknown"
