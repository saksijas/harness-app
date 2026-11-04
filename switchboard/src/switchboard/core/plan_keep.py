"""Keep a plan-mode run's `.switchboard/plan.md` when its worktree goes.

A plan-mode run writes its design and plan to `<worktree>/.switchboard/plan.md`
(uncommitted). Releasing the worktree deletes it, so before any removal the
file is copied to `<state>/plans/<task_id>/plan-<UTC stamp>.md` and kept for
good (nothing here deletes a copy).

The file is agent-written, so untrusted: it is only ever read as bytes and
shown as text, never executed or interpreted. The read refuses a symlink at
any step (worktree, `.switchboard`, `plan.md`), anything that is not a regular
file, and a file with other hard links; it stops at 1 MiB and appends a
marker. The copy is created exclusively with mode 0600. `keep_plan` never
raises: a failed save is logged and the removal goes on."""

import logging
import os
import re
import stat
import uuid  # 031 Task 3 correction 2
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from switchboard.core.service import Core

log = logging.getLogger(__name__)

PLAN_DIR = ".switchboard"
PLAN_FILE = "plan.md"
MAX_PLAN_BYTES = 1024 * 1024
TRUNCATION_MARKER = b"\n\n[switchboard: plan truncated at 1 MiB]\n"
SAVED_NAME = re.compile(r"^plan-\d{8}T\d{6}Z(-\d{1,3})?\.md$")
_TASK_ID = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$")


class PlanRefused(Exception):
    """The plan file is not safe to read (symlink, not a regular file, ...)."""


@dataclass(frozen=True)
class SavedPlan:
    name: str
    size: int


def _open_dir(name: str, dir_fd: int | None) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    return os.open(name, flags, dir_fd=dir_fd)


def read_plan(worktree: Path) -> bytes | None:
    """The worktree's plan.md (at most MAX_PLAN_BYTES, then the marker), or
    None when there is none. Raises PlanRefused for a symlink, a non-regular
    file or a hard-linked file."""
    fds: list[int] = []
    try:
        try:
            root = _open_dir(str(worktree), None)
            fds.append(root)
            sub = _open_dir(PLAN_DIR, root)
            fds.append(sub)
            fd = os.open(
                PLAN_FILE,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=sub,
            )
            fds.append(fd)
        except FileNotFoundError:
            return None
        except OSError as exc:  # ELOOP (symlink), ENOTDIR, ...
            raise PlanRefused(f"cannot open {PLAN_DIR}/{PLAN_FILE}: {exc}") from exc
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PlanRefused(f"{PLAN_DIR}/{PLAN_FILE} is not a regular file")
        if st.st_nlink > 1:
            raise PlanRefused(f"{PLAN_DIR}/{PLAN_FILE} has other hard links")
        data = b""
        while len(data) <= MAX_PLAN_BYTES:
            chunk = os.read(fd, MAX_PLAN_BYTES + 1 - len(data))
            if not chunk:
                break
            data += chunk
        if len(data) > MAX_PLAN_BYTES:
            data = data[:MAX_PLAN_BYTES] + TRUNCATION_MARKER
        return data
    finally:
        for f in fds:
            os.close(f)


def task_plans_dir(state_dir: Path, task_id: str) -> Path:
    if not _TASK_ID.fullmatch(task_id) or ".." in task_id:
        raise ValueError(f"unsafe task id: {task_id!r}")
    return state_dir / "plans" / task_id


def _write_copy(directory: Path, stamp: str, data: bytes) -> Path:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    for n in range(1, 1000):
        suffix = "" if n == 1 else f"-{n}"
        path = directory / f"plan-{stamp}{suffix}.md"
        try:
            fd = os.open(
                path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
        except FileExistsError:
            continue
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        return path
    raise OSError(f"no free plan name in {directory}")


def keep_plan(
    state_dir: Path,
    task_id: str,
    worktree: Path,
    now: datetime,
    journal: Callable[[str, int], None] | None = None,
    notes_journal: Callable[[int, int], None] | None = None,  # Orch. control
) -> Path | None:
    """Copy `<worktree>/.switchboard/plan.md` into the state dir; the path of
    the copy, or None (no file, or it was refused/failed: logged). Never
    raises, so the caller's worktree removal always goes ahead.
    Orchestrator control: the worktree's other notes are kept too
    (`keep_notes`), whatever happens to plan.md."""
    # Orchestrator control
    kept, size = keep_notes(state_dir, task_id, worktree, now)
    if kept and notes_journal is not None:
        try:
            notes_journal(kept, size)
        except Exception:
            log.exception("task %s: recording task.notes_saved failed", task_id)
    # end Orchestrator control
    try:
        data = read_plan(worktree)
        if data is None:
            return None
        stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        path = _write_copy(task_plans_dir(state_dir, task_id), stamp, data)
    except Exception as exc:  # PlanRefused, OSError, ValueError, ...
        log.warning("task %s: plan.md in %s not kept: %s", task_id, worktree, exc)
        return None
    if journal is not None:
        try:
            journal(str(path), len(data))
        except Exception:
            log.exception("task %s: recording task.plan_saved failed", task_id)
    return path


def keep_plan_for_task(
    core: "Core", state_dir: Path, task_id: str, worktree: Path
) -> Path | None:
    """`keep_plan` for a task, journalling `task.plan_saved` (path, bytes)."""
    return keep_plan(
        state_dir,
        task_id,
        worktree,
        core.clock(),
        lambda path, size: core.record_task_event(
            task_id, "task.plan_saved", path=path, bytes=size
        ),
        # Orchestrator control
        lambda count, size: core.record_task_event(
            task_id, "task.notes_saved", count=count, bytes=size
        ),
    )


# 031 Task 3 (B-R31): a composed task's plan, copied from the commit its
# approval names, so `read_task_notes` lists it after a cancel.
def keep_plan_bytes(state_dir: Path, task_id: str, data: bytes, now: datetime) -> Path:
    """Copy `data` into the task's plans dir, named per SAVED_NAME (cut at
    MAX_PLAN_BYTES, then the marker, as read_plan). Raises on failure: the
    caller's transaction rolls back. Correction 2 (vd_8f8cf6b8d60c/p2): the
    bytes go to a hidden file first, linked to its name only once whole, so
    a failed write leaves nothing in the dir."""
    if len(data) > MAX_PLAN_BYTES:
        data = data[:MAX_PLAN_BYTES] + TRUNCATION_MARKER
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    directory = task_plans_dir(state_dir, task_id)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    part = directory / f".plan-{stamp}.{uuid.uuid4().hex[:8]}.part"
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        try:
            _write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        for n in range(1, 1000):
            path = directory / f"plan-{stamp}{'' if n == 1 else f'-{n}'}.md"
            try:
                os.link(part, path)
            except FileExistsError:
                continue
            return path
        raise OSError(f"no free plan name in {directory}")
    finally:
        part.unlink(missing_ok=True)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


# end 031 Task 3


def list_plans(state_dir: Path, task_id: str) -> list[SavedPlan]:
    try:
        directory = task_plans_dir(state_dir, task_id)
        names = sorted(os.listdir(directory))
    except (OSError, ValueError):
        return []
    out: list[SavedPlan] = []
    for name in names:
        if not SAVED_NAME.fullmatch(name):
            continue
        try:
            st = os.lstat(directory / name)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            out.append(SavedPlan(name, st.st_size))
    return out


def read_saved(state_dir: Path, task_id: str, name: str) -> str | None:
    """The saved copy's text, or None for an unknown name (a traversal
    attempt never matches SAVED_NAME)."""
    raw = read_saved_bytes(state_dir, task_id, name)  # plan view
    return None if raw is None else raw.decode("utf-8", errors="replace")


# plan view: the bytes, for the dashboard's check against the recorded blob
def read_saved_bytes(state_dir: Path, task_id: str, name: str) -> bytes | None:
    """read_saved's bytes (no decoding), or None."""
    if not SAVED_NAME.fullmatch(name):
        return None
    try:
        path = task_plans_dir(state_dir, task_id) / name
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except (OSError, ValueError):
        return None
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            return None
        return f.read(MAX_PLAN_BYTES + len(TRUNCATION_MARKER))


# end plan view


# Orchestrator control
# A task's notes for `read_task_notes` (core/task_notes.py): the worktree's
# `.switchboard/*.md` and `.switchboard/out/<step>/<file>`, copied into
# `<state>/notes/<task_id>/<UTC stamp>[-n]/` before the worktree goes, with
# read_plan's rules (no symlink anywhere, regular files with one link only,
# 0600 copies, nothing ever deleted) and caps per stamp.
NOTES_DIR = "notes"
OUT_DIR = "out"
MAX_NOTE_BYTES = MAX_PLAN_BYTES
NOTE_MARKER = b"\n\n[switchboard: note truncated at 1 MiB]\n"
MAX_NOTE_FILES = 50
MAX_NOTES_BYTES = 5 * 1024 * 1024
NOTE_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
STAMP_NAME = re.compile(r"^\d{8}T\d{6}Z(-\d{1,3})?$")


def _read_note(
    dir_fd: int, name: str, limit: int, *, marker: bytes = NOTE_MARKER
) -> bytes | None:
    """A regular, singly linked file under `dir_fd` (at most `limit` bytes,
    then `marker`); None when it is refused or unreadable."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            return None
        data = b""
        while len(data) <= limit:
            chunk = os.read(fd, limit + 1 - len(data))
            if not chunk:
                break
            data += chunk
        if len(data) > limit:
            data = data[:limit] + marker
        return data
    finally:
        os.close(fd)


def _subdirs(dir_fd: int) -> list[tuple[str, int]]:
    """(name, fd) of each real directory under `dir_fd` (never a symlink)."""
    out = []
    for name in sorted(os.listdir(dir_fd)):
        if not NOTE_NAME.fullmatch(name):
            continue
        try:
            out.append((name, _open_dir(name, dir_fd)))
        except OSError:
            continue
    return out


def read_notes(worktree: Path) -> list[tuple[str, bytes]]:
    """The worktree's notes as (relative path, bytes), in a fixed order,
    within the caps. Raises OSError when `.switchboard` cannot be opened
    safely (missing: an empty list)."""
    fds: list[int] = []
    got: list[tuple[str, bytes]] = []
    total = 0

    def take(dir_fd: int, rel: str, name: str) -> None:
        nonlocal total
        if len(got) >= MAX_NOTE_FILES or total >= MAX_NOTES_BYTES:
            return
        data = _read_note(dir_fd, name, min(MAX_NOTE_BYTES, MAX_NOTES_BYTES - total))
        if data is not None:
            got.append((rel, data))
            total += len(data)

    try:
        try:
            root = _open_dir(str(worktree), None)
            fds.append(root)
            sub = _open_dir(PLAN_DIR, root)
            fds.append(sub)
        except FileNotFoundError:
            return []
        for name in sorted(os.listdir(sub)):
            if name.endswith(".md") and NOTE_NAME.fullmatch(name):
                take(sub, name, name)
        try:
            out = _open_dir(OUT_DIR, sub)
        except OSError:
            return got
        fds.append(out)
        for step, step_fd in _subdirs(out):
            fds.append(step_fd)
            for name in sorted(os.listdir(step_fd)):
                if NOTE_NAME.fullmatch(name):
                    take(step_fd, f"{OUT_DIR}/{step}/{name}", name)
        return got
    finally:
        for f in fds:
            os.close(f)


def task_notes_dir(state_dir: Path, task_id: str) -> Path:
    if not _TASK_ID.fullmatch(task_id) or ".." in task_id:
        raise ValueError(f"unsafe task id: {task_id!r}")
    return state_dir / NOTES_DIR / task_id


def _stamp_dir(directory: Path, stamp: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    for n in range(1, 1000):
        path = directory / (stamp if n == 1 else f"{stamp}-{n}")
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            continue
        return path
    raise OSError(f"no free notes stamp in {directory}")


def keep_notes(
    state_dir: Path, task_id: str, worktree: Path, now: datetime
) -> tuple[int, int]:
    """Copy the worktree's notes into the state dir: (files, bytes) kept.
    Never raises (a refused or failed copy is logged)."""
    try:
        notes = read_notes(worktree)
        if not notes:
            return 0, 0
        stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        target = _stamp_dir(task_notes_dir(state_dir, task_id), stamp)
        size = 0
        for rel, data in notes:
            path = target / rel
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(
                path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
            with os.fdopen(fd, "wb") as out:
                out.write(data)
            size += len(data)
        return len(notes), size
    except Exception as exc:
        log.warning("task %s: notes in %s not kept: %s", task_id, worktree, exc)
        return 0, 0


@dataclass(frozen=True)
class KeptNote:
    stamp: str
    rel: str
    size: int


def list_notes(state_dir: Path, task_id: str) -> list[KeptNote]:
    """Every kept note of the task (stamp order, then path), by walking the
    notes dir without following a symlink."""
    try:
        root = task_notes_dir(state_dir, task_id)
        stamps = sorted(
            (n for n in os.listdir(root) if STAMP_NAME.fullmatch(n)),
            key=lambda n: (n[:16], int(n[17:] or 1)),  # -10 after -2
        )
    except (OSError, ValueError):
        return []
    out: list[KeptNote] = []
    for stamp in stamps:
        base = root / stamp
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            dirnames.sort()
            for name in sorted(filenames):
                path = Path(dirpath) / name
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    out.append(KeptNote(stamp, str(path.relative_to(base)), st.st_size))
    return out


def read_kept(state_dir: Path, task_id: str, stamp: str, rel: str) -> bytes | None:
    """A kept note's bytes; None for anything `list_notes` would not list."""
    if not STAMP_NAME.fullmatch(stamp):
        return None
    parts = rel.split("/")
    if not parts or not all(NOTE_NAME.fullmatch(p) for p in parts):
        return None
    try:
        fd = _open_dir(str(task_notes_dir(state_dir, task_id)), None)
    except (OSError, ValueError):
        return None
    fds = [fd]
    try:
        cur = _open_dir(stamp, fd)
        fds.append(cur)
        for part in parts[:-1]:
            cur = _open_dir(part, cur)
            fds.append(cur)
        # a copy is at most MAX_NOTE_BYTES plus its marker: read it whole
        cap = MAX_NOTE_BYTES + len(NOTE_MARKER)
        return _read_note(cur, parts[-1], cap, marker=b"")
    except OSError:
        return None
    finally:
        for f in fds:
            os.close(f)


# end Orchestrator control
