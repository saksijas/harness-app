"""Files the operator attaches in the dashboard chat (attachments Task 1).

Core keeps every file at `<attachments_dir>/<id>/<safe name>`
(`Settings.attachments_dir`, `worktree_root/_attachments`): directories
0750 and files 0640, so worker_user (group `sbwork` by the worktree root's
setgid) can read them and never write them. A row in `attachments` records
each file's size, sha256, media type and kind; a NULL `message_id` is a
staged upload, not sent yet, swept after `STAGED_TTL`.

Rules this module keeps:
- The upload is streamed to `<id>/.part` (O_EXCL, O_NOFOLLOW), hashed and
  counted as it goes; past `MAX_BYTES` it stops and removes what it wrote,
  whatever the request's Content-Length said.
- Kinds come from the bytes: png, jpeg, gif and webp magic is `image`,
  `%PDF-` is `pdf`, UTF-8 with no NUL in the first 64 KB is `text`, the rest
  is `binary`. The client's declared type is never trusted for an image: a
  file that claims to be one and is not is `binary`.
- A stored file is read only through `read_verified`: no symlink, a regular
  file with one link, and the size and sha256 its row records.
- Blocking file IO runs in `asyncio.to_thread`; SQLite stays on the loop.
"""

import asyncio
import codecs
import contextlib
import hashlib
import mimetypes
import os
import re
import shutil
import stat
import unicodedata
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from switchboard.core.models import Attachment
from switchboard.core.store import iso, new_id

if TYPE_CHECKING:
    from switchboard.core.service import Core

MAX_BYTES = 20 * 1024 * 1024
MAX_PER_MESSAGE = 10
STAGED_TTL = timedelta(hours=24)
NAME_LIMIT = 120
# A name's UTF-8 bytes: a filesystem component is at most 255 bytes, and the
# workspace copy adds the 15-byte `<id>-` prefix (correction p2).
NAME_BYTES = 200
SNIFF_BYTES = 64 * 1024
OCTET = "application/octet-stream"
# The only types ever served inline (web/attachments_api.py).
RASTER = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
ID_RE = re.compile(r"^a_[0-9a-f]{12}$")
PART = ".part"
# The refusals' words; the dashboard shows the same ones (lib/attachments.ts).
TOO_LARGE = f"A file can be at most {MAX_BYTES // (1024 * 1024)} MB."
TOO_MANY = f"A message can carry at most {MAX_PER_MESSAGE} files."

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
_READ_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
# Built-in defaults only: the host's mime.types never changes a stored type.
_TYPES = mimetypes.MimeTypes()
_TEXTUAL = frozenset(
    {
        "application/json",
        "application/xml",
        "application/yaml",
        "application/x-yaml",
        "application/toml",
        "application/javascript",
        "application/x-sh",
        "application/sql",
    }
)


class TooLarge(Exception):
    """The upload passed MAX_BYTES; nothing of it was kept."""


class Unverified(Exception):
    """The stored file is missing, not a plain file, or not the bytes its row
    records (the message is the reason)."""


@dataclass(frozen=True)
class Stored:
    id: str
    name: str
    media_type: str
    kind: str
    size: int
    sha256: str


def _cut(text: str, size: int) -> str:
    """The longest start of `text` of at most `size` UTF-8 bytes (never half
    a character)."""
    return text.encode()[:size].decode("utf-8", "ignore")


def safe_name(raw: str) -> str:
    """The basename of `raw` without control or format characters, path
    separators (`/ \\ :`) or leading dots, at most NAME_LIMIT characters and
    NAME_BYTES UTF-8 bytes (the extension kept); `file` when nothing is left."""
    base = re.split(r"[/\\:]", raw)[-1]
    base = "".join(c for c in base if not unicodedata.category(c).startswith("C"))
    base = base.strip().lstrip(".").strip()
    if len(base) > NAME_LIMIT:
        stem, dot, ext = base.rpartition(".")
        if dot and 0 < len(ext) <= 20 and stem:
            base = stem[: NAME_LIMIT - len(ext) - 1].rstrip() + "." + ext
        else:
            base = base[:NAME_LIMIT]
    if len(base.encode()) > NAME_BYTES:
        stem, dot, ext = base.rpartition(".")
        if dot and stem and 0 < len(ext.encode()) <= 20:
            base = _cut(stem, NAME_BYTES - len(ext.encode()) - 1).rstrip() + "." + ext
        else:
            base = _cut(base, NAME_BYTES)
    return base or "file"


def _utf8(head: bytes, complete: bool) -> bool:
    try:
        codecs.getincrementaldecoder("utf-8")().decode(head, final=complete)
    except UnicodeDecodeError:
        return False
    return True


def sniff(
    head: bytes, declared: str | None, name: str = "", *, complete: bool = True
) -> tuple[str, str]:
    """(media type, kind) from the first bytes of a file. `complete`: `head`
    is the whole file (else a cut may split a UTF-8 character)."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "image"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "image"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "image"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp", "image"
    if head.startswith(b"%PDF-"):
        return "application/pdf", "pdf"
    claimed = (declared or "").split(";", 1)[0].strip().lower()
    if claimed.startswith("image/"):  # an image the bytes do not prove
        return OCTET, "binary"
    if b"\0" not in head and _utf8(head, complete):
        guess = _TYPES.guess_type(name, strict=False)[0] if name else None
        if guess and (guess.startswith("text/") or guess in _TEXTUAL):
            return guess, "text"
        return "text/plain", "text"
    return OCTET, "binary"


def human_size(size: int) -> str:
    """`512 B`, `120 KB`, `3.4 MB` (KB rounded up, so no file reads 0 KB)."""
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{-(-size // 1024)} KB"
    return f"{size / (1024 * 1024):.1f} MB"


# --- writing -----------------------------------------------------------------


def _open_root(root: Path) -> int:
    """A no-follow fd on the attachments dir, created 0750 if missing."""
    if not os.path.lexists(root):
        root.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileExistsError):
            os.mkdir(root, 0o750)
    try:
        return os.open(root, _DIR_FLAGS)
    except OSError as exc:
        raise OSError(f"{root} is not a plain directory; refusing to use it") from exc


def _make_dir(root: Path, att_id: str) -> tuple[int, int]:
    """(dir fd of `<root>/<id>`, fd of its new `.part`)."""
    rfd = _open_root(root)
    try:
        os.mkdir(att_id, 0o750, dir_fd=rfd)
        dfd = os.open(att_id, _DIR_FLAGS, dir_fd=rfd)
    finally:
        os.close(rfd)
    try:
        fd = os.open(PART, _NEW_FILE, 0o640, dir_fd=dfd)
    except BaseException:
        os.close(dfd)
        raise
    return dfd, fd


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _finish(dfd: int, fd: int, name: str) -> None:
    os.fchmod(fd, 0o640)
    os.fsync(fd)
    os.close(fd)
    os.rename(PART, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    os.fsync(dfd)


def discard(root: Path, att_id: str) -> None:
    """Remove `<root>/<id>` and everything in it (blocking; never raises for
    a dir that is already gone)."""
    if not ID_RE.fullmatch(att_id):
        raise ValueError(f"{att_id[:40]!r} is not an attachment id")
    path = root / att_id
    if os.path.islink(path):
        path.unlink()
        return
    shutil.rmtree(path, ignore_errors=True)


async def write_stream(
    root: Path,
    raw_name: str,
    chunks: AsyncIterator[bytes],
    declared: str | None = None,
) -> Stored:
    """Stream an upload into `<root>/<new id>/<safe name>`. Raises TooLarge
    past MAX_BYTES; on any failure nothing of it is left on disk."""
    att_id = new_id("a")
    name = safe_name(raw_name)
    try:
        dfd, fd = await asyncio.to_thread(_make_dir, root, att_id)
    except BaseException:
        await asyncio.shield(asyncio.to_thread(discard, root, att_id))
        raise
    digest = hashlib.sha256()
    head = bytearray()
    size = 0
    try:
        try:
            async for chunk in chunks:
                if not chunk:
                    continue
                size += len(chunk)
                if size > MAX_BYTES:
                    raise TooLarge(TOO_LARGE)
                if len(head) < SNIFF_BYTES:
                    head += chunk[: SNIFF_BYTES - len(head)]
                await asyncio.to_thread(digest.update, chunk)
                await asyncio.to_thread(_write_all, fd, chunk)
            done, fd = fd, -1
            await asyncio.to_thread(_finish, dfd, done, name)
        finally:
            if fd != -1:
                os.close(fd)
            os.close(dfd)
    except BaseException:
        await asyncio.shield(asyncio.to_thread(discard, root, att_id))
        raise
    media_type, kind = sniff(bytes(head), declared, name, complete=size <= SNIFF_BYTES)
    return Stored(att_id, name, media_type, kind, size, digest.hexdigest())


# --- reading -----------------------------------------------------------------


def read_verified(root: Path, row: Attachment) -> bytes:
    """The stored bytes of `row`, opened without following a symlink at any
    level; Unverified unless they are a regular file with one link and the
    size and sha256 the row records (blocking)."""
    if not ID_RE.fullmatch(row.id) or row.name in ("", ".", "..") or "/" in row.name:
        raise Unverified("not a stored attachment")
    fds: list[int] = []
    try:
        try:
            fds.append(os.open(root, _DIR_FLAGS))
            fds.append(os.open(row.id, _DIR_FLAGS, dir_fd=fds[-1]))
            fd = os.open(row.name, _READ_FILE, dir_fd=fds[-1])
        except FileNotFoundError as exc:
            raise Unverified("the stored file is missing") from exc
        except OSError as exc:
            raise Unverified("the stored file is not a plain file") from exc
        fds.append(fd)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise Unverified("the stored file is not a plain file")
        if st.st_size != row.size:
            raise Unverified("the stored file changed (size)")
        with os.fdopen(os.dup(fd), "rb") as f:
            data = f.read(row.size + 1)
        if len(data) != row.size or hashlib.sha256(data).hexdigest() != row.sha256:
            raise Unverified("the stored file changed (sha256)")
        return data
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _same_file(fd: int, name: str, sha256: str) -> bool:
    """Whether `name` in dir `fd` is a plain file holding `sha256`'s bytes."""
    try:
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > MAX_BYTES:
        return False
    try:
        f = os.open(name, _READ_FILE, dir_fd=fd)
    except OSError:
        return False
    with os.fdopen(f, "rb") as fh:
        return hashlib.sha256(fh.read(MAX_BYTES + 1)).hexdigest() == sha256


def copy_into(
    workspace: Path,
    file_name: str,
    data: bytes,
    sha256: str,
    *,
    subdir: str = "attachments",  # 012: the gateway's "tools"
) -> bool:
    """Write `data` to `<workspace>/.switchboard/attachments/<file_name>`
    (blocking). The worker owns `.switchboard/`, so every level is opened
    relative to its parent's fd with O_NOFOLLOW (as outputs.ensure_out_dir
    does) and the file is written beside it, then renamed over. A copy that
    already holds `sha256` is left alone: False. (012) `subdir`: the
    directory under `.switchboard/` (one plain name)."""
    if file_name in ("", ".", "..") or "/" in file_name or "\0" in file_name:
        raise ValueError(f"{file_name[:40]!r} is not a single file name")
    if subdir in ("", ".", "..") or "/" in subdir or "\0" in subdir:  # 012
        raise ValueError(f"{subdir[:40]!r} is not a single directory name")
    fds = [os.open(workspace, _DIR_FLAGS)]
    try:
        for part in (".switchboard", subdir):  # 012
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, 0o775, dir_fd=fds[-1])
            try:
                fds.append(os.open(part, _DIR_FLAGS, dir_fd=fds[-1]))
            except OSError as exc:
                raise OSError(f"{part} is not a plain directory") from exc
        d = fds[-1]
        if _same_file(d, file_name, sha256):
            return False
        # Short whatever the name (correction p2): `<id>-<name>` alone must fit.
        part_name = f".{sha256[:16]}.part"
        with contextlib.suppress(FileNotFoundError):
            os.unlink(part_name, dir_fd=d)
        fd = os.open(part_name, _NEW_FILE, 0o644, dir_fd=d)
        try:
            _write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(part_name, file_name, src_dir_fd=d, dst_dir_fd=d)
        return True
    finally:
        for fd in reversed(fds):
            os.close(fd)


# --- the staged sweep ---------------------------------------------------------


def _orphans(root: Path, known: set[str], older_than: float) -> list[str]:
    """Attachment dirs with no row (a crash mid-upload, or after a staged
    row's delete committed) last touched before `older_than` (epoch seconds,
    like their mtimes)."""
    try:
        entries = list(os.scandir(root))
    except FileNotFoundError:
        return []
    out = []
    for e in entries:
        if not ID_RE.fullmatch(e.name) or e.name in known:
            continue
        with contextlib.suppress(OSError):
            if e.stat(follow_symlinks=False).st_mtime < older_than:
                out.append(e.name)
    return out


async def sweep_staged(core: "Core", root: Path, now: datetime) -> list[str]:
    """Delete staged rows (never sent) created before `now - STAGED_TTL`,
    then their dirs, and dirs left without a row for as long. Returns the
    ids removed."""
    gone = core.drop_staged_before(iso(now - STAGED_TTL))
    known = core.attachment_ids()
    # Core's clock for the files too (the wall clock in production): one
    # clock decides what is a day old.
    older = (now - STAGED_TTL).timestamp()
    orphans = await asyncio.to_thread(_orphans, root, known, older)
    for att_id in [*gone, *orphans]:
        await asyncio.to_thread(discard, root, att_id)
    return [*gone, *orphans]
