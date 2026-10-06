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

M5 final fix A (final security review M2-M4, product review P1-2):
- On a laptop (no worker_user) agents run as the operator and their
  sandboxed Bash reads everything outside $HOME plus the allow list
  `home_confine.home_confinement` builds inside it (`home_read_allow`, the
  default toolchain dirs, worktree_root, the repos). --out must be under
  $HOME and outside that list, checked as if home confinement were on (so
  the place is private once it is). `plugin_dir` is an agent place in both
  modes. Paths are compared case-folded on a case-insensitive volume.
- --out may not be inside the state dir (the backup would copy itself), and
  the walk never enters --out or the new backup either way.
- --out's parent, and --out when it exists, must belong to this user or
  root. --out is made with mkdir (never follows a symlink), then opened
  O_NOFOLLOW and checked by its fd; the backup directory is made relative
  to that fd. A symlink swapped in after the check is refused.
- `backup --help` says how to restore; a backup ends with one line saying
  so.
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
from switchboard.runtimes.home_confine import (  # M5 final fix A
    case_insensitive,
    home_confinement,
)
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
    # M5 final fix A
    "--out may not be in the state dir (a backup would copy itself) or the\n"
    "plugin dir, and it and its parent must be yours (or root's). On a\n"
    "laptop it must be under $HOME and outside what sandboxed agents may\n"
    "read there (home_read_allow, the toolchain dirs such as ~/.cargo, the\n"
    "worktrees and repos), e.g. ~/switchboard-backups.\n\n"
    # end M5 final fix A
    "exit codes: 0 taken; 1 failed half-way (the partial directory is kept,\n"
    "without manifest.json); 2 refused (nothing written)."
)
# M5 final fix A (P1-2): how to restore, in the command itself.
EPILOG = (
    "manifest.json lists every file with its bytes, sha256 and order, the\n"
    "order it was copied in: order 1 is the graph saves file, 2 is Core's\n"
    "database, then publication/ and repos.yaml. The saves are copied first,\n"
    "so the copy of Core is never older than the copy of the saves (Core is\n"
    "authoritative); restore both databases from the same backup. Status\n"
    '"absent": there was no saves file.\n\n'
    'to restore (deploy/README.md, "Restoring from a backup (M5)"):\n'
    "  1. stop the daemon (server: sudo systemctl stop switchboard; laptop:\n"
    "     stop switchboard serve).\n"
    "  2. move aside, never delete, these files in the state dir (db_path's\n"
    "     directory): switchboard.db, switchboard.db-wal, switchboard.db-shm,\n"
    "     graph-saves.sqlite, graph-saves.sqlite-wal, graph-saves.sqlite-shm\n"
    "     (e.g. mv switchboard.db switchboard.db.before-restore).\n"
    "  3. copy both databases back from the backup into the state dir at\n"
    "     0600, owned by the daemon user, e.g.\n"
    "     sudo install -m 0600 -o <user> -g <group> BACKUP/switchboard.db STATE/\n"
    "     sudo install -m 0600 -o <user> -g <group> BACKUP/graph-saves.sqlite STATE/\n"
    '     (no saves file when the manifest says "absent").\n'
    "  4. start the daemon (server: sudo systemctl start switchboard).\n"
    "  5. run switchboard doctor (server: sudo -u <user> switchboard doctor).\n"
    "The names are the defaults; manifest.json names the files this install\n"
    "uses."
)
RESTORE_LINE = "to restore: see switchboard backup --help"
# end M5 final fix A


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
        epilog=EPILOG,  # M5 final fix A
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add_config_argument(p)
    p.add_argument(
        "--out",
        type=Path,
        required=True,
        # M5 final fix A: owners too
        help="the directory to put the backup directory in (created 0700 "
        "when missing; it and its parent must be yours or root's and not "
        "group- or world-writable)",
        # end M5 final fix A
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
    print(RESTORE_LINE)  # M5 final fix A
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
        # M5 final fix A: never --out or this backup (defence in depth)
        for name, skipped in _allowlisted(config, state, skip=(target, backup)):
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
    # M5 final fix A: every run loads its plugins from here
    if settings.plugin_dir is not None:
        places.append(("plugin_dir", settings.plugin_dir))
    # end M5 final fix A
    return places


# M5 final fix A
def _inside(real: Path, place: Path, fold: bool) -> bool:
    """`real` (a resolved path) is `place` or under it, `place` resolved
    too; compared case-folded on a case-insensitive volume (`~/WT` is
    `~/wt` there)."""
    where = Path(os.path.realpath(place)).parts
    parts = real.parts
    if fold:
        where = tuple(p.casefold() for p in where)
        parts = tuple(p.casefold() for p in parts)
    return parts[: len(where)] == where


def _check_laptop(config: Config, out: Path, real: Path, fold: bool) -> None:
    """Laptop mode (no worker_user): agents run as the operator, and their
    sandboxed Bash reads everything outside $HOME plus home_confine's allow
    list inside it. Checked as if home confinement were on (sandbox enabled,
    `home_confinement: auto`), so the place is private once it is."""
    home = Path.home().absolute()
    fix = (
        f"fix: pick a directory under {home} that no agent reads, e.g."
        f" {home / 'switchboard-backups'}"
    )
    if not _inside(real, home, fold):
        raise BackupRefused(
            f"--out {out} is outside $HOME ({home}); on a laptop every agent's"
            f" sandboxed Bash can read outside $HOME, and a backup holds secrets;"
            f" {fix}"
        )
    s = config.settings
    on = s.model_copy(
        update={
            "home_confinement": "auto",
            "sandbox": s.sandbox.model_copy(update={"enabled": True}),
        }
    )
    try:
        policy = home_confinement(config.model_copy(update={"settings": on}), home)
    except ValueError as exc:
        raise BackupRefused(
            f"cannot tell where sandboxed agents may read ({exc}); fix: correct"
            " switchboard.yaml (switchboard doctor shows the problem)"
        ) from None
    for place in policy.allow if policy is not None else ():
        if _inside(real, place, fold):
            raise BackupRefused(
                f"--out {out} is inside {place}, which every agent's sandboxed"
                " Bash may read (the sandbox read allowlist: home_read_allow,"
                " toolchain dirs, worktrees, repos); a backup holds secrets;"
                f" {fix}"
            )


# end M5 final fix A


def _check_out(config: Config, out: Path) -> Path:
    real = Path(os.path.realpath(out))
    # M5 final fix A: never in what a backup copies (M3); folded compares
    fold = case_insensitive(real)
    state = config.settings.db_path.parent
    if _inside(real, state, fold):
        raise BackupRefused(
            f"--out {out} is inside the state dir {state}, which a backup"
            f" copies (it would copy itself); fix: pick a directory outside {state}"
        )
    # end M5 final fix A
    for label, place in _agent_places(config):
        if _inside(real, place, fold):  # M5 final fix A: case-folded
            raise BackupRefused(
                f"--out {out} is inside {label} ({place}), which an agent can"
                " read; a backup holds secrets; fix: pick a directory outside"
                " every worktree, repo, account, plugin, gh and Linear dir"
            )
    # M5 final fix A (M2): on a laptop, never where sandboxed Bash reads
    if not config.settings.worker_user:
        _check_laptop(config, out, real, fold)
    euid = os.geteuid()  # M4: owners, below
    # end M5 final fix A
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
    # M5 final fix A (M4): its owner could swap --out or read the backup
    if pst.st_uid not in (euid, 0):
        raise BackupRefused(
            f"--out's parent {parent} belongs to {_user(pst.st_uid)}, who could"
            " swap --out or read the backup; fix: pick a directory you own"
        )
    # end M5 final fix A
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
    # M5 final fix A (M4)
    if ost.st_uid not in (euid, 0):
        raise BackupRefused(
            f"--out {out} belongs to {_user(ost.st_uid)}, who could read the"
            " backup; fix: pick a directory you own"
        )
    # end M5 final fix A
    return real


# --- writing ------------------------------------------------------------------


# M5 final fix A (M4): never through a symlink. --out is made with mkdir
# (which never follows one) or must already be a real directory; either way
# it is opened O_NOFOLLOW and checked by its fd (a directory, this user's or
# root's, not group- or world-writable), and the backup directory is made
# and checked relative to that fd. A symlink swapped in after `_check_out`
# is refused with nothing written through it.
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _make_dir(target: Path, now: datetime) -> Path:
    euid = os.geteuid()
    swapped = BackupRefused(
        f"--out {target} is not a real directory of yours (a symlink swapped in"
        " after the check?); no backup was written; fix: look at it, then run"
        " the backup again"
    )
    try:
        os.mkdir(target, 0o700)
        made = True
    except FileExistsError:
        made = False
    except OSError as exc:
        raise BackupRefused(
            f"cannot create --out {target} ({exc.strerror}); fix: pick a"
            " directory you own"
        ) from None
    try:
        fd = os.open(target, _DIR_FLAGS)
    except OSError:
        raise swapped from None
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISDIR(st.st_mode)
            or st.st_uid not in ((euid,) if made else (euid, 0))
            or (not made and stat.S_IMODE(st.st_mode) & 0o022)
        ):
            raise swapped
        if made:
            os.fchmod(fd, 0o700)  # whatever the umask
        base = PREFIX + now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        n = 1
        while True:
            name = base if n == 1 else f"{base}-{n}"
            try:
                os.mkdir(name, 0o700, dir_fd=fd)
            except FileExistsError:
                n += 1
                continue
            except OSError as exc:
                raise BackupRefused(
                    f"cannot create a directory in --out {target}"
                    f" ({exc.strerror}); fix: pick a directory you own"
                ) from None
            break
        sub = os.open(name, _DIR_FLAGS, dir_fd=fd)
        try:
            if os.fstat(sub).st_uid != euid:
                raise swapped
            os.fchmod(sub, 0o700)  # whatever the umask
        finally:
            os.close(sub)
        return target / name
    finally:
        os.close(fd)


# end M5 final fix A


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


# M5 final fix A
_OWN = "--out or this backup (a backup never copies itself)"


def _ids(paths: tuple[Path, ...]) -> set[tuple[int, int]]:
    found = set()
    for path in paths:
        try:
            st = os.lstat(path)
        except OSError:
            continue
        found.add((st.st_dev, st.st_ino))
    return found


def _is_one_of(path: Path, ids: set[tuple[int, int]]) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return (st.st_dev, st.st_ino) in ids


# end M5 final fix A


def _allowlisted(
    config: Config,
    state: Path,
    skip: tuple[Path, ...] = (),  # M5 final fix A: --out and the backup
) -> list[tuple[str, str]]:
    """(name relative to the state dir, "" or why it is skipped), sorted."""
    found: list[tuple[str, str]] = []
    own = _ids(skip)  # M5 final fix A
    pub = state / "publication"
    if os.path.lexists(pub):
        if os.path.islink(pub) or not pub.is_dir():
            found.append(("publication", "not a plain directory (never followed)"))
        # M5 final fix A
        elif _is_one_of(pub, own):
            found.append(("publication", _OWN))
        # end M5 final fix A
        else:
            for dirpath, dirnames, filenames in os.walk(pub):
                folder = Path(dirpath)
                for d in sorted(dirnames):
                    if os.path.islink(folder / d):
                        rel = _rel(folder / d, state)
                        found.append((rel, "a symlink (never followed)"))
                    # M5 final fix A
                    elif _is_one_of(folder / d, own):
                        found.append((_rel(folder / d, state), _OWN))
                    # end M5 final fix A
                dirnames[:] = sorted(
                    d
                    for d in dirnames
                    if not os.path.islink(folder / d)
                    and not _is_one_of(folder / d, own)  # M5 final fix A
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
