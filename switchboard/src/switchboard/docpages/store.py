"""The doc_pages rows and files (087 T1, migration 52).

A row is one page of one doc version: `queued` -> `running` -> `ready` |
`failed` | `skipped` | `withheld`. The unique index (source_kind, source_id,
version, page) means a page is made once (R21). Every `*_tx` writer needs
`core.tx()`; reads take the connection. Nothing here talks to a model.

The files live under `Settings.doc_pages_dir`, 0700 dirs and 0600 files,
written to a `.part` file (`O_EXCL|O_NOFOLLOW`) and linked to their name once
whole (the `plan_keep.keep_plan_bytes` precedent). The row keeps the sha256,
and `read_verified` re-hashes on every read (the mockups precedent)."""

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import stat
import uuid
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from switchboard.core.store import iso, new_id

PAGES = ("briefing", "spec", "review", "questions")  # R35: the order
STATES = ("queued", "running", "ready", "failed", "skipped", "withheld")
SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_FILE = 4 * 1024 * 1024
TITLE_MAX = 200

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_READ_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class Unverified(Exception):
    """The stored page is missing, not a plain file, or not the bytes its row
    records (the message is the reason)."""


@dataclass(frozen=True)
class DocPage:
    id: str
    source_kind: str
    source_id: str
    version: str
    doc_kind: str
    repo: str
    base_sha: str
    doc_sha256: str
    title: str
    page: str
    state: str
    reason: str | None
    findings: list[dict[str, Any]]
    attempts: int
    usd: float
    file_sha256: str | None
    created_at: str
    ready_at: str | None

    @property
    def doc_id(self) -> str:
        return f"{self.source_kind}:{self.source_id}:{self.version}"


def _row(r: sqlite3.Row) -> DocPage:
    d = {f.name: r[f.name] for f in fields(DocPage)}
    try:
        found = json.loads(d["findings"]) if d["findings"] else []
    except ValueError:
        found = []
    d["findings"] = found if isinstance(found, list) else []
    return DocPage(**d)


def _in_tx(conn: sqlite3.Connection, who: str) -> None:
    if not conn.in_transaction:
        raise AssertionError(f"{who} needs core.tx()")


# --- rows ----------------------------------------------------------------------


def enqueue_tx(
    conn: sqlite3.Connection,
    *,
    source_kind: str,
    source_id: str,
    version: str,
    doc_kind: str,
    repo: str,
    base_sha: str,
    doc_sha256: str,
    title: str,
    page: str,
    now: datetime,
) -> tuple[str, bool]:
    """(id, created): a new `queued` row, or the existing row of the same
    (source, version, page) untouched."""
    _in_tx(conn, "enqueue_tx")
    if source_kind not in ("plan", "jam"):
        raise ValueError(f"unknown source_kind {source_kind!r}")
    if page not in PAGES:
        raise ValueError(f"unknown page {page!r}")
    pid = new_id("dp")
    cur = conn.execute(
        "INSERT OR IGNORE INTO doc_pages (id, source_kind, source_id, version,"
        " doc_kind, repo, base_sha, doc_sha256, title, page, state, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,'queued',?)",
        (pid, source_kind, source_id, str(version), doc_kind, repo, base_sha,
         doc_sha256, title[:TITLE_MAX], page, iso(now)),
    )  # fmt: skip
    if cur.rowcount:
        return pid, True
    row = conn.execute(
        "SELECT id FROM doc_pages WHERE source_kind = ? AND source_id = ?"
        " AND version = ? AND page = ?",
        (source_kind, source_id, str(version), page),
    ).fetchone()
    return str(row["id"]), False


def take_next(conn: sqlite3.Connection) -> DocPage | None:
    """Claim the oldest queued page: it becomes `running` with one more
    attempt. Within a version the page order is R35's; across versions, age.
    Must run inside `core.tx()` so two ticks never take the same page."""
    _in_tx(conn, "take_next")
    r = conn.execute(
        "SELECT * FROM doc_pages WHERE state = 'queued' ORDER BY created_at,"
        " CASE page WHEN 'briefing' THEN 0 WHEN 'spec' THEN 1"
        " WHEN 'review' THEN 2 ELSE 3 END, rowid LIMIT 1"
    ).fetchone()
    if r is None:
        return None
    conn.execute(
        "UPDATE doc_pages SET state = 'running', attempts = attempts + 1"
        " WHERE id = ? AND state = 'queued'",
        (r["id"],),
    )
    return get(conn, str(r["id"]))


def set_state_tx(
    conn: sqlite3.Connection,
    page_id: str,
    state: str,
    *,
    reason: str | None = None,
    findings: list[dict[str, Any]] | None = None,
    usd_add: float = 0.0,
    file_sha256: str | None = None,
    now: datetime | None = None,
) -> None:
    """Move a page to `state`. `findings` (kind and location only, R29) and
    `reason` are replaced when given; `usd_add` accumulates; `ready_at` is set
    with `ready`."""
    _in_tx(conn, "set_state_tx")
    if state == "ready" and now is None:
        raise ValueError("a ready page needs `now` (ready_at)")
    if state not in STATES:
        raise ValueError(f"unknown state {state!r}")
    sets = ["state = ?", "usd = usd + ?"]
    args: list[Any] = [state, float(usd_add)]
    if reason is not None or state in ("queued", "running", "ready"):
        sets.append("reason = ?")
        args.append(reason)
    if findings is not None:
        sets.append("findings = ?")
        args.append(json.dumps(findings, separators=(",", ":")))
    if file_sha256 is not None:
        sets.append("file_sha256 = ?")
        args.append(file_sha256)
    if state == "ready":
        sets.append("ready_at = ?")
        args.append(iso(now))  # type: ignore[arg-type]
    args.append(page_id)
    cur = conn.execute(f"UPDATE doc_pages SET {', '.join(sets)} WHERE id = ?", args)
    if cur.rowcount != 1:
        raise KeyError(page_id)


def get(conn: sqlite3.Connection, page_id: str) -> DocPage | None:
    r = conn.execute("SELECT * FROM doc_pages WHERE id = ?", (page_id,)).fetchone()
    return _row(r) if r else None


def _ordered(rows: list[sqlite3.Row]) -> list[DocPage]:
    return sorted(
        (_row(r) for r in rows),
        key=lambda p: (p.created_at, PAGES.index(p.page)),
    )


def for_task(conn: sqlite3.Connection, task_id: str) -> list[DocPage]:
    """Every page of every version of a composed task's plan, oldest first."""
    return _ordered(
        conn.execute(
            "SELECT * FROM doc_pages WHERE source_kind = 'plan' AND source_id = ?",
            (task_id,),
        ).fetchall()
    )


def for_jam(conn: sqlite3.Connection, jam_id: str) -> list[DocPage]:
    """Every page of every output version of a jam, oldest first."""
    return _ordered(
        conn.execute(
            "SELECT * FROM doc_pages WHERE source_kind = 'jam' AND source_id IN"
            " (SELECT output_id FROM jam_outputs WHERE jam_id = ?)",
            (jam_id,),
        ).fetchall()
    )


def siblings(conn: sqlite3.Connection, row: DocPage) -> list[DocPage]:
    """The pages of the same doc version (this one included), in page order."""
    return _ordered(
        conn.execute(
            "SELECT * FROM doc_pages WHERE source_kind = ? AND source_id = ?"
            " AND version = ?",
            (row.source_kind, row.source_id, row.version),
        ).fetchall()
    )


# --- cost ----------------------------------------------------------------------


def version_usd(conn: sqlite3.Connection, row: DocPage) -> float:
    """What the doc version has cost, all its pages and retries."""
    r = conn.execute(
        "SELECT COALESCE(SUM(usd), 0) AS s FROM doc_pages WHERE source_kind = ?"
        " AND source_id = ? AND version = ?",
        (row.source_kind, row.source_id, row.version),
    ).fetchone()
    return float(r["s"])


def day_usd(conn: sqlite3.Connection, now: datetime) -> float:
    """The UTC day's cost over all doc-page calls: the `doc_pages` sessions
    `agent_sessions.short_call` registered since midnight UTC."""
    start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    r = conn.execute(
        "SELECT COALESCE(SUM(cost_usd), 0) AS s FROM agent_sessions"
        " WHERE kind = 'doc_pages' AND started_at >= ? AND started_at < ?",
        (iso(start), iso(start + timedelta(days=1))),
    ).fetchone()
    return float(r["s"])


# --- files ---------------------------------------------------------------------


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _mkdirs(root: Path, rel: Path) -> int:
    """Open `root/rel` as a directory fd, creating each level 0700 and never
    following a symlink. The caller closes the fd."""
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(root, _DIR_FLAGS)
    try:
        for part in rel.parts:
            if not SAFE.fullmatch(part):
                raise ValueError(f"unsafe path part {part!r}")
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, 0o700, dir_fd=fd)
            nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def write_page(directory: Path, name: str, data: bytes) -> str:
    """Write `data` as `directory/name` (0600) and return its sha256. A
    missing `directory` is made 0700 (`write_page_for` makes every level).
    The bytes go to a hidden `.part` file first and are linked to `name` only
    once whole, so a failed write leaves nothing."""
    if not SAFE.fullmatch(name):
        raise ValueError(f"unsafe file name {name!r}")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    dfd = os.open(directory, _DIR_FLAGS)
    part = f".{name}.{uuid.uuid4().hex[:8]}.part"
    try:
        fd = os.open(
            part,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=dfd,
        )
        try:
            try:
                _write_all(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            # atomic; a regenerated page replaces the old one
            os.replace(part, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(part, dir_fd=dfd)
    finally:
        os.close(dfd)
    return _sha(data)


def page_dir(conn: sqlite3.Connection, root: Path, row: DocPage) -> Path:
    """Where the row's files live: `plan/<task_id>/<stamp>/` or
    `jam/<jam_id>/<output_id>/v<n>/`. Built from the row, never from a
    request; every part is checked."""
    if row.source_kind == "plan":
        parts = ("plan", row.source_id, row.version)
    else:
        j = conn.execute(
            "SELECT jam_id FROM jam_outputs WHERE output_id = ? LIMIT 1",
            (row.source_id,),
        ).fetchone()
        if j is None:
            raise Unverified("the jam output is gone")
        parts = ("jam", str(j["jam_id"]), row.source_id, f"v{row.version}")
    for p in parts:
        if not SAFE.fullmatch(p):
            raise Unverified("the page has an unsafe path")
    return root.joinpath(*parts)


def write_page_for(
    conn: sqlite3.Connection, root: Path, row: DocPage, name: str, data: bytes
) -> str:
    """`write_page` into the row's own directory, every level 0700."""
    target = page_dir(conn, root, row)
    fd = _mkdirs(root, target.relative_to(root))
    os.close(fd)
    return write_page(target, name, data)


def read_verified(
    conn: sqlite3.Connection,
    root: Path,
    row: DocPage,
    name: str | None = None,
    *,
    sha256: str | None = None,
) -> bytes:
    """The stored bytes of `row`'s page (`<page>.html`, or `name` checked
    against `sha256`), opened without following a symlink, a regular file with
    one link, re-hashed. Unverified otherwise (blocking)."""
    want = sha256 if name else row.file_sha256
    name = name or f"{row.page}.html"
    if not SAFE.fullmatch(name):
        raise Unverified("unsafe file name")
    if want is None or not re.fullmatch(r"[0-9a-f]{64}", want):
        raise Unverified("this page has no stored copy")
    directory = page_dir(conn, root, row)
    try:
        dfd = os.open(directory, _DIR_FLAGS)
    except FileNotFoundError as exc:
        raise Unverified("the stored copy is missing") from exc
    except OSError as exc:
        raise Unverified("the store is not a plain directory") from exc
    try:
        try:
            fd = os.open(name, _READ_FILE, dir_fd=dfd)
        except FileNotFoundError as exc:
            raise Unverified("the stored copy is missing") from exc
        except OSError as exc:
            raise Unverified("the stored copy is not a plain file") from exc
    finally:
        os.close(dfd)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise Unverified("the stored copy is not a plain file")
        if st.st_size > MAX_FILE:
            raise Unverified("the stored copy is too large")
        data = f.read(MAX_FILE + 1)
    if _sha(data) != want:
        raise Unverified("the stored copy changed (sha256)")
    return data
