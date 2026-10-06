"""The graph saves file (LangGraph's checkpoints; M5 spec §3): its own SQLite
file in the state dir, its own aiosqlite connection, a strict serializer.
Never authoritative (spec §4): losing it costs a replay from Core, never an
effect. "Checkpoint" in Switchboard is M4R's restart checkpoint; not this.

Pinned facts (Task 1's contract test, failure modes 13 and 14, with
langgraph-checkpoint 4.0.1, langgraph-checkpoint-sqlite 3.0.3 and
langchain-core 1.6.7):
- the library's ``json`` branch revives ``lc: 1`` rows into real langchain
  objects, so the strict serializer refuses every tag the saver never writes;
- ``AsyncSqliteSaver`` holds two serializers, ``serde`` and its own
  ``jsonplus_serde``; both are replaced, and a saver holding any other
  serializer is refused. Metadata is read with plain ``json.loads`` (no
  reviver), so a forged ``{"lc": …}`` metadata row stays a dict;
- ``compile()`` uses a shallow copy of the saver whose serializer is a
  ``copy.copy`` with a widened msgpack allowlist (langchain's message classes,
  already on the library's safe list, and the state schema's types). The copy
  keeps the strict class, shares ``jsonplus_serde`` and the saver's lock.
"""

from __future__ import annotations

import contextlib
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

from switchboard.workflow.graph import deps

ALLOWED_TAGS = frozenset({"null", "bytes", "bytearray", "msgpack"})
# Task 1 failure mode 14: every serializer attribute the pinned saver holds.
SERDE_ATTRS = ("serde", "jsonplus_serde")
_STRICT: Any = None


class SaveFileProblem(RuntimeError):
    pass


def _strict_class() -> Any:
    global _STRICT
    if _STRICT is None:
        deps.require_langgraph()
        from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

        class StrictSerializer(JsonPlusSerializer):
            """S1: no pickle, no ``json`` rows; a subclass, so the copy
            ``compile()`` makes is strict too."""

            def loads_typed(self, data: tuple[str, bytes]) -> Any:
                if data[0] not in ALLOWED_TAGS:
                    raise SaveFileProblem(
                        f"a graph save with type tag {data[0]!r} was refused"
                    )
                return super().loads_typed(data)

        _STRICT = StrictSerializer
    return _STRICT


def strict_serde() -> Any:
    """S1: no pickle, the library's msgpack allowlist, and no type tag the
    saver never writes (a ``json`` row would revive langchain objects)."""
    return _strict_class()(
        pickle_fallback=False, allowed_json_modules=None, allowed_msgpack_modules=None
    )


def saves_path(settings: Any) -> Path:
    configured = settings.delivery.graph_saves
    return configured or settings.db_path.parent / "graph-saves.sqlite"


def _fix(path: Path) -> str:
    return f"fix: stop the daemon, move {path} aside (threads restart from Core), start"


def _check_parent(path: Path) -> None:
    """S5: the parent is a plain directory the daemon owns and nobody else can
    write, so the file cannot be swapped between the check and the open."""
    parent = path.parent
    try:
        st = os.lstat(parent)
    except FileNotFoundError:
        raise SaveFileProblem(
            f"{parent} does not exist;"
            " fix: start the daemon once to create the state dir"
        ) from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise SaveFileProblem(
            f"{parent} is not a plain directory; fix: point delivery.graph_saves"
            " at a file in the state dir"
        )
    if st.st_uid != os.geteuid():
        raise SaveFileProblem(
            f"{parent} is not owned by the daemon user;"
            " fix: chown it to the daemon user"
        )
    if stat.S_IMODE(st.st_mode) & 0o022:
        raise SaveFileProblem(
            f"{parent} is group- or world-writable; fix: chmod go-w {parent}"
        )


def _check_file(path: Path) -> None:
    _check_parent(path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise SaveFileProblem(f"{path} is a symlink; {_fix(path)}")
    if not stat.S_ISREG(st.st_mode):
        raise SaveFileProblem(f"{path} is not a regular file; {_fix(path)}")
    if st.st_uid != os.geteuid():
        raise SaveFileProblem(f"{path} is not owned by the daemon user; {_fix(path)}")
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o077:
        raise SaveFileProblem(
            f"{path} is readable by others ({oct(mode)}); fix: chmod 600 {path}"
        )
    for suffix in ("-wal", "-shm", "-journal"):  # S4: SQLite's side files
        side = path.with_name(path.name + suffix)
        try:
            sst = os.lstat(side)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(sst.st_mode) or sst.st_uid != os.geteuid():
            raise SaveFileProblem(
                f"{side} is not a regular file owned by the daemon user; {_fix(path)}"
            )


def _make_strict(saver: Any) -> None:
    """S1: every serializer the saver holds is the strict one."""
    strict = _strict_class()
    for attr in SERDE_ATTRS:
        if hasattr(saver, attr) and not isinstance(getattr(saver, attr), strict):
            setattr(saver, attr, strict_serde())
    loose = sorted(
        name
        for name, value in getattr(saver, "__dict__", {}).items()
        if hasattr(value, "loads_typed") and not isinstance(value, strict)
    )
    if loose:
        raise SaveFileProblem(
            f"the graph saver holds a serializer that is not the strict one"
            f" ({', '.join(loose)}); the pinned langgraph-checkpoint-sqlite"
            " changed: re-run the LangGraph contract tests before upgrading"
        )


class SaveStore:
    def __init__(self, path: Path, conn: Any, saver: Any) -> None:
        self.path, self.conn, self.saver = path, conn, saver

    @classmethod
    async def open(
        cls, path: Path, *, saver_factory: Callable[..., Any] | None = None
    ) -> SaveStore:
        """Check the file and its parent (S5), then open it on its own
        connection. ``saver_factory(conn, serde=…)`` defaults to
        ``AsyncSqliteSaver``; tests pass a subclass (Task 10)."""
        deps.require_langgraph()
        import aiosqlite
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        path = Path(path)
        _check_file(path)
        conn = None
        try:
            conn = await aiosqlite.connect(path)
            await conn.execute("PRAGMA journal_mode=WAL")
            await conn.execute("PRAGMA busy_timeout=5000")
            saver = (saver_factory or AsyncSqliteSaver)(conn, serde=strict_serde())
            _make_strict(saver)
            await saver.setup()
        except SaveFileProblem:
            if conn is not None:
                await conn.close()
            raise
        except Exception as exc:
            if conn is not None:
                await conn.close()
            raise SaveFileProblem(
                f"{path} cannot be opened as a graph saves store ({exc}); {_fix(path)}"
            ) from exc
        return cls(path, conn, saver)

    async def close(self) -> None:
        await self.conn.close()

    async def quick_check(self) -> str:
        async with self.conn.execute("PRAGMA quick_check") as cur:
            rows = await cur.fetchall()
        return "; ".join(str(r[0]) for r in rows) or "no answer"

    def size(self) -> int:
        wal = self.path.with_name(self.path.name + "-wal")
        return self.path.stat().st_size + (wal.stat().st_size if wal.exists() else 0)

    async def backup_to(self, dest: Path) -> None:
        """SQLite's online backup API (never ``cp``: the main file alone misses
        the WAL). ``dest`` is created 0600 (S8) and never overwritten. The
        saver's lock keeps the copy between two saves: a save is a write
        transaction on this same connection."""
        import aiosqlite

        fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        lock = getattr(self.saver, "lock", None) or contextlib.nullcontext()
        async with aiosqlite.connect(dest) as target, lock:
            await self.conn.backup(target)
