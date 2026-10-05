"""The daemon's Linear key file (M4L spec §3.2): the gh token's twin.

`<linear_config_dir>/api_key` holds one Linear personal API key and a
newline. The directory is 0700 and the file 0600, both owned by the daemon
user; neither may be a symlink, and the file has exactly one link. Only Core
reads it (per poll and pump), the doctor (as root, passing the daemon user's
uid) and `switchboard linear status`.

- `read_key` never raises and never puts the key in `problem`, `fix` or
  `fingerprint`: those reach doctor, the API and logs. It opens the
  directory and then the file relative to it with O_NOFOLLOW (and the file
  with O_NONBLOCK, so a FIFO cannot block the daemon) and checks what it
  opened with fstat, so a swap between check and read is caught.
- `write_key` writes a complete temp file (O_EXCL | O_NOFOLLOW, 0600, fsync)
  and renames it into place, so `api_key` is never partial. An existing key
  is moved aside first (`api_key.replaced-<stamp>`), never overwritten.
- `disable_key` (logout) moves the key to `api_key.disabled-<stamp>`.
Nothing here deletes a file (never-delete rule): a temp file a failed write
leaves behind stays, owner-only, for the operator to look at.
"""

import contextlib
import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from switchboard.config import Config

KEY_FILE = "api_key"
KEY_RE = re.compile(r"^lin_api_[A-Za-z0-9]{20,200}$")
MAX_KEY_BYTES = 256
# Read at call time (tests point it at a temp dir: they cannot create /srv).
SERVER_DIR = Path("/srv/switchboard/linear")
LOGIN = "switchboard linear login"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class KeyFileError(Exception):
    """write_key/disable_key could not do it. The text never holds the key."""


@dataclass(frozen=True)
class KeyRead:
    key: str | None
    problem: str | None
    fix: str | None
    # "off", "absent", "bad" or the first 16 hex of sha256(key): notices a
    # changed key without storing it.
    fingerprint: str
    # M4L final fixes (1): which file held the key (device, inode, mtime and
    # ctime), so the same key written again by `linear login` (a new inode
    # by rename) is a change too. None when no key was read.
    file_id: str | None = None


def fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def default_dir(config: Config) -> Path:
    """Where `linear login` puts the key when linear_config_dir is unset:
    SERVER_DIR on a server, else beside the database (the state dir, which
    laptop home confinement already denies to sandboxed commands)."""
    if config.settings.worker_user:
        return SERVER_DIR
    return config.settings.db_path.parent.absolute() / "linear"


def dir_problems(path: Path, *, owner_uid: int | None) -> list[str]:
    """What is wrong with the key directory (nothing is changed): missing,
    a symlink, not a directory, mode not 0700, owned by someone other than
    owner_uid (default: this process's effective uid)."""
    owner = os.geteuid() if owner_uid is None else owner_uid
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return [f"{path} does not exist"]
    except OSError as exc:
        return [f"cannot stat {path}: {exc.strerror or exc}"]
    if stat.S_ISLNK(info.st_mode):
        return [f"{path} is a symlink (the key directory must be a real directory)"]
    if not stat.S_ISDIR(info.st_mode):
        return [f"{path} is not a directory"]
    problems = []
    if info.st_mode & 0o077:
        problems.append(f"{path} has mode {info.st_mode & 0o777:o} (want 0700)")
    if info.st_uid != owner:
        problems.append(f"{path} is owned by uid {info.st_uid}, not uid {owner}")
    return problems


def read_key(config: Config, *, owner_uid: int | None = None) -> KeyRead:
    owner = os.geteuid() if owner_uid is None else owner_uid
    d = config.settings.linear_config_dir
    if d is None:
        return KeyRead(
            None, "Linear is off (linear_config_dir is not set)", LOGIN, "off"
        )
    try:
        dfd = os.open(d, _DIR_FLAGS)
    except FileNotFoundError:
        return KeyRead(None, f"{d} does not exist", LOGIN, "absent")
    except OSError as exc:
        why = exc.strerror or type(exc).__name__
        return KeyRead(
            None,
            f"cannot open {d} ({why}; it must be a real directory, not a symlink)",
            f"chmod 700 {d}, owned by the daemon user, then {LOGIN}",
            "bad",
        )
    try:
        st = os.fstat(dfd)
        if st.st_mode & 0o077 or st.st_uid != owner:
            return KeyRead(
                None,
                f"{d} must be mode 0700 and owned by the daemon user",
                f"chmod 700 {d}",
                "bad",
            )
        try:
            fd = os.open(
                KEY_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd
            )
        except FileNotFoundError:
            return KeyRead(None, f"no API key in {d}", LOGIN, "absent")
        except OSError as exc:
            why = exc.strerror or type(exc).__name__
            return KeyRead(
                None,
                f"cannot open the API key ({why}; a symlink is refused)",
                f"move {d / KEY_FILE} aside, then {LOGIN}",
                "bad",
            )
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
                return KeyRead(
                    None,
                    "the API key must be a regular file with one link",
                    f"move {d / KEY_FILE} aside, then {LOGIN}",
                    "bad",
                )
            if fst.st_mode & 0o077 or fst.st_uid != owner:
                return KeyRead(
                    None,
                    "the API key file must be mode 0600, daemon-owned",
                    f"chmod 600 {d / KEY_FILE}",
                    "bad",
                )
            raw = os.read(fd, MAX_KEY_BYTES + 1)
            file_id = f"{fst.st_dev}:{fst.st_ino}:{fst.st_mtime_ns}:{fst.st_ctime_ns}"
        except OSError as exc:
            why = exc.strerror or type(exc).__name__
            return KeyRead(None, f"cannot read the API key ({why})", LOGIN, "bad")
        finally:
            os.close(fd)
    finally:
        os.close(dfd)
    text = raw.decode("ascii", errors="replace")
    text = text[:-1] if text.endswith("\n") else text
    if len(raw) > MAX_KEY_BYTES or not KEY_RE.fullmatch(text):
        return KeyRead(
            None,
            "the API key file does not hold a Linear personal API key",
            LOGIN,
            "bad",
        )
    return KeyRead(text, None, None, fingerprint(text), file_id)


def _open_dir(path: Path) -> int:
    """The key dir, opened without following a symlink and checked on the
    descriptor (0700, ours); KeyFileError otherwise."""
    if problems := dir_problems(path, owner_uid=None):
        raise KeyFileError("; ".join(problems))
    try:
        dfd = os.open(path, _DIR_FLAGS)
    except OSError as exc:
        raise KeyFileError(f"cannot open {path}: {exc.strerror or exc}") from None
    st = os.fstat(dfd)
    if st.st_mode & 0o077 or st.st_uid != os.geteuid():
        os.close(dfd)
        raise KeyFileError(f"{path} changed while it was opened")
    return dfd


def _exists(name: str, dfd: int) -> bool:
    try:
        os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _free_name(base: str, dfd: int) -> str:
    """`base`, or `base.<n>` when that is taken: a move aside never lands
    on (and so never replaces) an earlier one."""
    for n in range(1000):
        name = base if n == 0 else f"{base}.{n}"
        if not _exists(name, dfd):
            return name
    raise KeyFileError(f"too many files named {base}*")


def _move_aside(path: Path, dfd: int, suffix: str) -> Path | None:
    if not _exists(KEY_FILE, dfd):
        return None
    name = _free_name(f"{KEY_FILE}.{suffix}", dfd)
    try:
        os.rename(KEY_FILE, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    except OSError as exc:
        raise KeyFileError(
            f"cannot move {path / KEY_FILE} aside: {exc.strerror}"
        ) from None
    return path / name


def _fsync_dir(dfd: int) -> None:
    with contextlib.suppress(OSError):
        os.fsync(dfd)


def write_key(path: Path, key: str, *, stamp: str) -> Path | None:
    """Store `key` as `<path>/api_key` (see the module doc). Returns where an
    existing key was moved, if any; KeyFileError when nothing was stored."""
    if not KEY_RE.fullmatch(key):
        raise KeyFileError("that is not a Linear personal API key")
    dfd = _open_dir(path)
    try:
        tmp = None
        for n in range(1000):
            name = f"{KEY_FILE}.tmp-{stamp}" + (f".{n}" if n else "")
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
            try:
                fd = os.open(name, flags, 0o600, dir_fd=dfd)
            except FileExistsError:
                continue  # a leftover (or a planted link): kept, never written
            except OSError as exc:
                raise KeyFileError(
                    f"cannot create a file in {path}: {exc.strerror}"
                ) from None
            tmp = name
            break
        if tmp is None:
            raise KeyFileError(f"too many temp files in {path}")
        try:
            os.fchmod(fd, 0o600)  # the umask may have taken bits off; not added
            data = (key + "\n").encode()
            written = 0
            while written < len(data):
                written += os.write(fd, data[written:])
            os.fsync(fd)
        except OSError as exc:
            raise KeyFileError(
                f"could not write the key in {path}: {exc.strerror}"
            ) from None
        finally:
            os.close(fd)
        moved = _move_aside(path, dfd, f"replaced-{stamp}")
        try:
            os.rename(tmp, KEY_FILE, src_dir_fd=dfd, dst_dir_fd=dfd)
        except OSError as exc:
            raise KeyFileError(f"cannot put the key in place: {exc.strerror}") from None
        _fsync_dir(dfd)
        return moved
    finally:
        os.close(dfd)


def disable_key(path: Path, *, stamp: str) -> Path | None:
    """Logout: move `api_key` to `api_key.disabled-<stamp>` (kept). None
    when there is no key; KeyFileError when the directory is unusable."""
    try:
        dfd = os.open(path, _DIR_FLAGS)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise KeyFileError(f"cannot open {path}: {exc.strerror or exc}") from None
    try:
        # M4L wave-1 fixes (minor): the directory is checked on the
        # descriptor, as write_key does (0700, owned by this user).
        st = os.fstat(dfd)
        if st.st_mode & 0o077 or st.st_uid != os.geteuid():
            raise KeyFileError(
                f"{path} must be mode 0700 and owned by uid {os.geteuid()}"
                f" (it is {st.st_mode & 0o777:o}, uid {st.st_uid})"
            )
        moved = _move_aside(path, dfd, f"disabled-{stamp}")
        _fsync_dir(dfd)
        return moved
    finally:
        os.close(dfd)
