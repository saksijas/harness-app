"""M5 Task 4: the graph saves store (spec §3, S1, S4, S5, S8). The file holds
LangGraph's saves; it is never authoritative, so losing it costs a replay from
Core, never an effect. Tested against the pins in deps.PINS (langgraph-checkpoint
4.0.1, langgraph-checkpoint-sqlite 3.0.3, langchain-core 1.6.7, aiosqlite 0.22.1).

Failure modes (written before the code; each is pinned by a test below):
1. the file is not created 0600 in the state dir, or Core's connection touches
   it (or the store touches Core's file);
2. a symlink at the path (live or dangling), a directory, a file owned by
   another user, mode 0644, or a symlinked ``-wal`` side file is opened anyway,
   or anything is opened before the refusal;
3. (S5) a parent that is a symlink, owned by another user, or group- or
   world-writable is accepted, or ``aiosqlite.connect`` runs or the file is
   created before the refusal;
4. a corrupt file opens, is changed, or fails without saying how to fix it;
5. ``quick_check`` does not say ``ok`` on a healthy store, or ``size`` leaves
   out the WAL;
6. ``backup_to`` while another connection is mid-transaction, or while the
   graph is writing through the store's own connection, gives an inconsistent
   copy, misses WAL content, waits on the writer, or overwrites an existing file;
   and a plain ``shutil.copy`` of the main file looks like a backup (it misses
   the WAL: why ``cp`` is not a backup);
7. a Core write transaction (``BEGIN IMMEDIATE`` on ``switchboard.db``) blocks
   a save, or a held saves-file transaction blocks Core;
8. ``saver_factory`` cannot wrap the real saver (Task 10's crashing saver), or
   the wrapper is lost when a graph is compiled;
9. (S1) ``strict_serde`` accepts a ``json``, ``pickle`` or unknown tag, revives
   a langchain object (Task 1 FM13: langchain-core 1.6.7 revives ``lc: 1``
   rows), or refuses LangGraph's own ``Interrupt``/``Command``;
10. (S1) a save row rewritten with a ``json`` tag in the saver's own tables
    loads (through the saver or a compiled graph) or constructs an object;
11. (S1, Task 1 FM14) a serializer the saver holds is not the strict one after
    ``open`` or after ``compile()`` (which may copy the saver and its
    serializer to widen the msgpack allowlist with langchain message classes),
    a saver holding an unknown serializer is opened, a forged ``{"lc": …}``
    metadata row is revived, or a forged msgpack row naming a callable outside
    the library's safe list runs it (through the saver or the compiled copy);
12. importing the module imports LangGraph (imports stay lazy).
"""

import asyncio
import json
import os
import pickle
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import TypedDict

import aiosqlite
import pytest

from switchboard.config import Settings
from switchboard.core import store as core_store
from switchboard.workflow.graph import deps

deps.require_langgraph()

import ormsgpack  # noqa: E402
from langchain_core.load.load import Reviver  # noqa: E402
from langchain_core.messages import HumanMessage  # noqa: E402
from langgraph.checkpoint.serde.jsonplus import (  # noqa: E402
    EXT_CONSTRUCTOR_POS_ARGS,
    JsonPlusSerializer,
)
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402
from langgraph.types import Command, Interrupt, interrupt  # noqa: E402

from switchboard.workflow.graph import saves  # noqa: E402
from switchboard.workflow.graph.saves import (  # noqa: E402
    ALLOWED_TAGS,
    SaveFileProblem,
    SaveStore,
    saves_path,
    strict_serde,
)

CFG = {"configurable": {"thread_id": "t"}}
LC1 = {
    "lc": 1,
    "type": "constructor",
    "id": ["langchain_core", "messages", "HumanMessage"],
    "kwargs": {"content": "x"},
}


class S(TypedDict, total=False):
    n: int
    seen: str


def _cfg(thread: str) -> dict:
    return {"configurable": {"thread_id": thread}}


def _graph(saver, *, pause: bool = False):
    async def a(state):
        return {"n": state.get("n", 0) + 1}

    async def b(state):
        if pause:
            got = interrupt({"key": ["k"]})
            return {"seen": got["cause"]}
        return {"seen": "done"}

    g = StateGraph(S)
    g.add_node("a", a)
    g.add_node("b", b)
    g.add_edge(START, "a")
    g.add_edge("a", "b")
    g.add_edge("b", END)
    return g.compile(checkpointer=saver)


def _state(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    state.mkdir()
    state.chmod(0o700)
    return state


def _settings(tmp_path: Path, **delivery) -> Settings:
    return Settings(
        db_path=tmp_path / "state" / "switchboard.db",
        worktree_root=tmp_path / "wt",
        tailscale_login="me@example.com",
        delivery=delivery,
    )


def _rows(path: Path, table: str = "checkpoints") -> int:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    except sqlite3.OperationalError:  # no such table: it lives only in the WAL
        return 0
    finally:
        conn.close()


def _sql(path: Path, sql: str, params: tuple = ()) -> None:
    """Raw SQL on the saves file from outside the saver (a forged row)."""
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute(sql, params)
    finally:
        conn.close()


def _tables(path: Path) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        return {r[0] for r in rows}
    finally:
        conn.close()


async def _ids(saver) -> list[tuple[str, str]]:
    return sorted(
        [
            (
                t.config["configurable"]["thread_id"],
                t.config["configurable"]["checkpoint_id"],
            )
            async for t in saver.alist(None)
        ]
    )


def _foreign_owner(monkeypatch, target: Path) -> None:
    """``os.lstat`` reports ``target`` as owned by another user."""
    real = os.lstat

    def fake(p, *args, **kwargs):
        st = real(p, *args, **kwargs)
        if isinstance(p, (str, os.PathLike)) and Path(p) == target:
            fields = list(st[:10])
            fields[4] = os.geteuid() + 1  # st_uid
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(os, "lstat", fake)


@pytest.fixture
def connects(monkeypatch):
    """Every ``aiosqlite.connect`` made while the test runs."""
    calls: list[str] = []
    real = aiosqlite.connect

    def spy(database, *args, **kwargs):
        calls.append(str(database))
        return real(database, *args, **kwargs)

    monkeypatch.setattr(aiosqlite, "connect", spy)
    return calls


@pytest.fixture
def revived(monkeypatch):
    """Every value langchain-core's ``Reviver`` was asked to revive."""
    calls: list[dict] = []
    real = Reviver.__call__

    def spy(self, value):
        calls.append(value)
        return real(self, value)

    monkeypatch.setattr(Reviver, "__call__", spy)
    return calls


# --- 1: where the file lives and who touches it ---------------------------------


def test_saves_path_is_in_the_state_dir_unless_configured(tmp_path):
    settings = _settings(tmp_path)
    assert saves_path(settings) == tmp_path / "state" / "graph-saves.sqlite"
    assert saves_path(settings) != settings.db_path
    custom = tmp_path / "state" / "graph" / "saves.sqlite"
    assert saves_path(_settings(tmp_path, graph_saves=custom)) == custom


async def test_a_new_store_is_0600_in_the_state_dir_and_separate_from_core(
    tmp_path, connects
):
    state = _state(tmp_path)
    settings = _settings(tmp_path)
    core = core_store.connect(settings.db_path)  # Core's own connection
    path = saves_path(settings)
    store = await SaveStore.open(path)
    try:
        assert store.path == path
        await _graph(store.saver).ainvoke({"n": 0}, CFG, durability="sync")
        assert os.stat(path).st_mode & 0o777 == 0o600
        wal = state / "graph-saves.sqlite-wal"
        assert wal.exists() and os.stat(wal).st_mode & 0o777 == 0o600
        assert connects == [str(path)]  # the store opened its file, nothing else
        # H1: SQLite 3.53 lists the connection's own (fileless) temp schema
        # once ALTER TABLE ... RENAME has run (migration 26); it is no attach
        attached = [
            Path(r[2]).resolve()
            for r in core.execute("PRAGMA database_list")
            if r[1] != "temp"
        ]
        assert attached == [settings.db_path.resolve()]
        core_tables = {
            r[0]
            for r in core.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert not core_tables & {"checkpoints", "writes"}
        assert _tables(path) == {"checkpoints", "writes"}
    finally:
        await store.close()
        core.close()


# --- 2 and 3: the file and its parent are checked before anything opens ------


@pytest.mark.parametrize(
    "kind",
    [
        "symlink",
        "dangling-symlink",
        "directory",
        "foreign-owner",
        "mode-0644",
        "wal-symlink",
    ],
)
async def test_a_bad_file_at_the_path_is_refused_and_nothing_opens(
    tmp_path, monkeypatch, connects, kind
):
    state = _state(tmp_path)
    path = state / "graph-saves.sqlite"
    elsewhere = tmp_path / "elsewhere.sqlite"
    elsewhere.write_bytes(b"not yours")
    if kind == "symlink":
        path.symlink_to(elsewhere)
    elif kind == "dangling-symlink":
        path.symlink_to(tmp_path / "missing.sqlite")
    elif kind == "directory":
        path.mkdir()
    elif kind == "foreign-owner":
        path.touch(mode=0o600)
        _foreign_owner(monkeypatch, path)
    elif kind == "mode-0644":
        path.touch()
        path.chmod(0o644)
    elif kind == "wal-symlink":
        path.touch(mode=0o600)
        (state / "graph-saves.sqlite-wal").symlink_to(elsewhere)
    with pytest.raises(SaveFileProblem) as exc:
        await SaveStore.open(path)
    assert str(path) in str(exc.value) and "fix:" in str(exc.value)
    assert connects == []
    assert elsewhere.read_bytes() == b"not yours"
    assert not (tmp_path / "missing.sqlite").exists()


@pytest.mark.parametrize(
    "kind", ["symlink", "foreign-owner", "group-writable", "world-writable"]
)
async def test_a_loose_parent_is_refused_before_any_connect(
    tmp_path, monkeypatch, connects, kind
):
    real = _state(tmp_path)
    parent = real
    if kind == "symlink":
        parent = tmp_path / "linked-state"
        parent.symlink_to(real)
    elif kind == "foreign-owner":
        _foreign_owner(monkeypatch, real)
    elif kind == "group-writable":
        real.chmod(0o770)
    elif kind == "world-writable":
        real.chmod(0o703)
    with pytest.raises(SaveFileProblem) as exc:
        await SaveStore.open(parent / "graph-saves.sqlite")
    assert str(parent) in str(exc.value)
    assert connects == []
    assert list(real.iterdir()) == []  # nothing created either


# --- 4 and 5: integrity -------------------------------------------------------


async def test_a_corrupt_file_cannot_be_opened_is_left_as_is_and_says_how_to_fix(
    tmp_path,
):
    state = _state(tmp_path)
    path = state / "graph-saves.sqlite"
    junk = os.urandom(8192)
    path.write_bytes(junk)
    path.chmod(0o600)
    with pytest.raises(SaveFileProblem) as exc:
        await SaveStore.open(path)
    msg = str(exc.value)
    assert f"{path} cannot be opened" in msg
    assert (
        "fix: stop the daemon, move" in msg and "aside" in msg and msg.endswith("start")
    )
    assert path.read_bytes() == junk  # never changed, never removed


async def test_quick_check_is_ok_and_size_counts_the_wal(tmp_path):
    state = _state(tmp_path)
    store = await SaveStore.open(state / "graph-saves.sqlite")
    try:
        await _graph(store.saver).ainvoke({"n": 0}, CFG, durability="sync")
        assert await store.quick_check() == "ok"
        main = os.stat(store.path).st_size
        wal = os.stat(state / "graph-saves.sqlite-wal").st_size
        assert wal > 0 and store.size() == main + wal
    finally:
        await store.close()


# --- 6: online backup ---------------------------------------------------------


async def test_backup_during_another_connections_transaction_is_consistent(
    tmp_path,
):
    state = _state(tmp_path)
    store = await SaveStore.open(state / "graph-saves.sqlite")
    backups = tmp_path / "backups"
    backups.mkdir(mode=0o700)
    try:
        app = _graph(store.saver)
        for i in range(4):  # 4 threads, 4 saves each (input, start, a, b)
            await app.ainvoke({"n": 0}, _cfg(f"t{i}"), durability="sync")
        before = await _ids(store.saver)
        assert len(before) >= 10
        assert os.stat(state / "graph-saves.sqlite-wal").st_size > 0

        # why `cp` is not a backup: the main file alone misses the WAL
        cp = tmp_path / "cp.sqlite"
        shutil.copy(store.path, cp)
        assert _rows(cp) < len(before)

        writer = sqlite3.connect(store.path, isolation_level=None)
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(
                "INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id,"
                " parent_checkpoint_id, type, checkpoint, metadata)"
                " SELECT 'other', checkpoint_ns, 'uncommitted', NULL, type,"
                " checkpoint, metadata FROM checkpoints LIMIT 1"
            )
            dest = backups / "graph-saves.sqlite"
            await asyncio.wait_for(
                store.backup_to(dest), 2
            )  # never waits on the writer
            writer.execute("COMMIT")
        finally:
            writer.close()
        assert _rows(store.path) == len(before) + 1
        assert os.stat(dest).st_mode & 0o777 == 0o600  # S8: backups are secrets
        copy = await SaveStore.open(dest)
        try:
            assert await copy.quick_check() == "ok"
            assert await _ids(copy.saver) == before  # WAL included, uncommitted not
        finally:
            await copy.close()
    finally:
        await store.close()


async def test_backup_racing_graph_writes_on_the_same_connection_is_consistent(
    tmp_path,
):
    state = _state(tmp_path)
    store = await SaveStore.open(state / "graph-saves.sqlite")
    backups = tmp_path / "backups"
    backups.mkdir(mode=0o700)
    dest = backups / "graph-saves.sqlite"
    try:
        app = _graph(store.saver)
        await app.ainvoke({"n": 0}, _cfg("first"), durability="sync")
        per_thread = len(await _ids(store.saver))
        runs = [
            asyncio.create_task(app.ainvoke({"n": 0}, _cfg(f"r{i}"), durability="sync"))
            for i in range(4)
        ]
        await asyncio.sleep(0)
        await asyncio.wait_for(store.backup_to(dest), 5)
        await asyncio.gather(*runs)
        final = set(await _ids(store.saver))
        assert len(final) == 5 * per_thread
    finally:
        await store.close()
    copy = await SaveStore.open(dest)
    try:
        assert await copy.quick_check() == "ok"
        tuples = [t async for t in copy.saver.alist(None)]  # every save loads
        got = {
            (
                t.config["configurable"]["thread_id"],
                t.config["configurable"]["checkpoint_id"],
            )
            for t in tuples
        }
        assert {x for x in final if x[0] == "first"} <= got <= final
        for t in tuples:  # each thread's saves form an unbroken chain
            if t.parent_config is not None:
                parent = t.parent_config["configurable"]["checkpoint_id"]
                assert (t.config["configurable"]["thread_id"], parent) in got
    finally:
        await copy.close()


async def test_backup_waits_for_a_save_in_progress_on_the_same_connection(tmp_path):
    """SQLite's online backup from a connection holding its own open write
    transaction retries forever (observed with Python 3.13's sqlite3), and the
    save's commit queues behind it on aiosqlite's one thread: a deadlock. The
    saver's lock keeps the backup between two saves."""
    state = _state(tmp_path)
    store = await SaveStore.open(state / "graph-saves.sqlite")
    backups = tmp_path / "backups"
    backups.mkdir(mode=0o700)
    dest = backups / "graph-saves.sqlite"
    try:
        await _graph(store.saver).ainvoke({"n": 0}, CFG, durability="sync")
        committed = await _ids(store.saver)
        async with store.saver.lock:  # a save in progress, mid-transaction
            await store.conn.execute(
                "INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id,"
                " parent_checkpoint_id, type, checkpoint, metadata)"
                " SELECT 'other', checkpoint_ns, 'pending', NULL, type,"
                " checkpoint, metadata FROM checkpoints LIMIT 1"
            )
            assert store.conn.in_transaction
            backup = asyncio.create_task(store.backup_to(dest))
            await asyncio.sleep(0.05)
            assert not backup.done()
            await asyncio.wait_for(store.conn.commit(), 2)
        await asyncio.wait_for(backup, 2)
    finally:
        await store.close()
    copy = await SaveStore.open(dest)
    try:
        assert await _ids(copy.saver) == sorted([*committed, ("other", "pending")])
    finally:
        await copy.close()


async def test_backup_never_overwrites_an_existing_file_or_follows_a_symlink(tmp_path):
    state = _state(tmp_path)
    store = await SaveStore.open(state / "graph-saves.sqlite")
    try:
        existing = tmp_path / "existing.sqlite"
        existing.write_bytes(b"keep me")
        with pytest.raises(FileExistsError):
            await store.backup_to(existing)
        assert existing.read_bytes() == b"keep me"
        link = tmp_path / "link.sqlite"
        link.symlink_to(tmp_path / "target.sqlite")
        with pytest.raises(FileExistsError):
            await store.backup_to(link)
        assert not (tmp_path / "target.sqlite").exists()
    finally:
        await store.close()


# --- 7: Core and the saves file never block each other -----------------------


async def test_core_and_the_saves_file_never_block_each_other(tmp_path):
    state = _state(tmp_path)
    settings = _settings(tmp_path)
    core = core_store.connect(settings.db_path)
    store = await SaveStore.open(saves_path(settings))
    try:
        app = _graph(store.saver)
        core.execute("BEGIN IMMEDIATE")
        core.execute(
            "INSERT OR REPLACE INTO kv (key, value, updated_at)"
            " VALUES ('m5t4', 'a', 'x')"
        )
        await asyncio.wait_for(app.ainvoke({"n": 0}, CFG, durability="sync"), 1)
        core.execute("COMMIT")

        held = sqlite3.connect(state / "graph-saves.sqlite", isolation_level=None)
        try:
            held.execute("BEGIN IMMEDIATE")  # the saves file's write lock
            started = time.monotonic()
            core.execute("BEGIN IMMEDIATE")
            core.execute("UPDATE kv SET value = 'b' WHERE key = 'm5t4'")
            core.execute("COMMIT")
            assert time.monotonic() - started < 1
            held.execute("ROLLBACK")
        finally:
            held.close()
    finally:
        await store.close()
        core.close()


# --- 8: tests can wrap the real saver ----------------------------------------


async def test_saver_factory_wraps_the_real_saver_and_survives_compile(tmp_path):
    state = _state(tmp_path)
    puts: list[str] = []

    class Recording(AsyncSqliteSaver):
        async def aput(self, config, checkpoint, metadata, new_versions):
            puts.append(checkpoint["id"])
            return await super().aput(config, checkpoint, metadata, new_versions)

    store = await SaveStore.open(state / "graph-saves.sqlite", saver_factory=Recording)
    try:
        assert type(store.saver) is Recording
        assert isinstance(store.saver.serde, type(strict_serde()))
        app = _graph(store.saver)
        await app.ainvoke({"n": 0}, CFG, durability="sync")
        assert sorted(puts) == [c for _, c in await _ids(store.saver)]
    finally:
        await store.close()


# --- 9: the strict serializer ------------------------------------------------


def _json(value) -> tuple[str, bytes]:
    return ("json", json.dumps(value).encode())


def test_strict_serde_refuses_every_tag_but_four_and_revives_nothing(revived):
    serde = strict_serde()
    assert frozenset({"null", "bytes", "bytearray", "msgpack"}) == ALLOWED_TAGS
    assert isinstance(serde, JsonPlusSerializer) and serde.pickle_fallback is False
    refused = [
        _json(LC1),  # FM13: langchain-core 1.6.7 revives this as a HumanMessage
        _json({**LC1, "id": ["langchain", "schema", "messages", "HumanMessage"]}),
        _json({"lc": 1, "type": "secret", "id": ["HOME"]}),
        _json({"lc": 1, "type": "not_implemented", "id": ["x"]}),
        _json(
            {"lc": 2, "type": "constructor", "id": ["os", "system"], "args": ["true"]}
        ),
        _json({"plain": "dict"}),
        ("pickle", pickle.dumps(object())),
        ("ext", b""),
        ("", b""),
    ]
    for row in refused:
        with pytest.raises(SaveFileProblem, match="refused"):
            serde.loads_typed(row)
    assert revived == []
    with pytest.raises(TypeError):  # never falls back to pickle
        serde.dumps_typed(object())

    for value in (None, b"x", bytearray(b"y"), {"k": [1, "a", None]}):
        tag, data = serde.dumps_typed(value)
        assert tag in ALLOWED_TAGS and serde.loads_typed((tag, data)) == value
    value = {
        "i": Interrupt(value={"key": ["k"]}, id="x"),
        "c": Command(resume={"cause": "k"}),
    }
    tag, data = serde.dumps_typed(value)
    assert tag == "msgpack"
    back = serde.loads_typed((tag, data))
    assert back["i"].value == {"key": ["k"]} and back["c"].resume == {"cause": "k"}


# --- 10: a json-tagged row in the file ---------------------------------------


@pytest.mark.parametrize("table", ["checkpoints", "writes"])
async def test_a_json_tagged_row_in_the_file_is_refused_and_constructs_nothing(
    tmp_path, revived, table
):
    state = _state(tmp_path)
    store = await SaveStore.open(state / "graph-saves.sqlite")
    try:
        app = _graph(store.saver, pause=True)  # an interrupt leaves rows in writes
        await app.ainvoke({"n": 0}, CFG, durability="sync")
        column = "checkpoint" if table == "checkpoints" else "value"
        assert _rows(store.path, table) > 0
        _sql(
            store.path,
            f"UPDATE {table} SET type = 'json', {column} = ?",
            (json.dumps(LC1).encode(),),
        )
        with pytest.raises(SaveFileProblem, match="'json'"):
            await store.saver.aget_tuple(CFG)
        with pytest.raises(SaveFileProblem, match="'json'"):
            await app.aget_state(CFG)  # through the compiled graph's saver
        with pytest.raises(SaveFileProblem):
            [t async for t in store.saver.alist(CFG)]
        assert revived == []
    finally:
        await store.close()


# --- 11: every serializer the saver holds, before and after compile ------------


def _held(saver) -> dict[str, object]:
    return {k: v for k, v in vars(saver).items() if isinstance(v, JsonPlusSerializer)}


async def test_every_serializer_the_saver_holds_is_strict_after_open_and_compile(
    tmp_path,
):
    state = _state(tmp_path)
    strict = type(strict_serde())
    store = await SaveStore.open(state / "graph-saves.sqlite")
    try:
        held = _held(store.saver)
        assert set(held) == {"serde", "jsonplus_serde"}  # Task 1 FM14
        assert all(type(v) is strict for v in held.values())

        # Task 1 finding: compile() copies the saver (and its serializer) to
        # widen the msgpack allowlist; the copy keeps the strict class
        app = _graph(store.saver)
        compiled = app.checkpointer
        assert compiled is not store.saver and type(compiled) is type(store.saver)
        assert compiled.serde is not store.saver.serde
        assert set(_held(compiled)) == {"serde", "jsonplus_serde"}
        for serde in _held(compiled).values():
            assert type(serde) is strict and serde.pickle_fallback is False
            with pytest.raises(SaveFileProblem):
                serde.loads_typed(_json(LC1))
        # the copy shares the saver's lock, so backup_to also waits for its saves
        assert compiled.lock is store.saver.lock
    finally:
        await store.close()


async def test_a_forged_msgpack_row_runs_no_callable_through_the_saver_or_its_copy(
    tmp_path, monkeypatch
):
    calls: list[tuple] = []
    monkeypatch.setattr(os, "system", lambda *args: calls.append(args) or 0)
    forged = ormsgpack.packb(
        ormsgpack.Ext(
            EXT_CONSTRUCTOR_POS_ARGS, ormsgpack.packb(["os", "system", ["true"]])
        )
    )
    # control: a permissive serializer would run it
    loose = JsonPlusSerializer(allowed_msgpack_modules=[("os", "system")])
    loose.loads_typed(("msgpack", forged))
    assert calls == [("true",)]
    calls.clear()

    state = _state(tmp_path)
    store = await SaveStore.open(state / "graph-saves.sqlite")
    try:
        app = _graph(store.saver, pause=True)
        await app.ainvoke({"n": 0}, CFG, durability="sync")
        _sql(store.path, "UPDATE writes SET type = 'msgpack', value = ?", (forged,))
        for saver in (store.saver, app.checkpointer):  # the store's and the copy
            assert (await saver.aget_tuple(CFG)).pending_writes
        await app.aget_state(CFG)
        assert calls == []
        # documented, accepted: langchain's message classes are on the
        # library's own safe msgpack list (data-only models), strict or not
        tag, data = JsonPlusSerializer().dumps_typed(HumanMessage("x"))
        assert isinstance(strict_serde().loads_typed((tag, data)), HumanMessage)
    finally:
        await store.close()


async def test_a_forged_lc_metadata_row_revives_nothing(tmp_path, revived):
    """FM14: the saver reads metadata with plain ``json.loads``; a forged
    ``lc`` constructor there stays a dict, through the saver and the graph."""
    state = _state(tmp_path)
    store = await SaveStore.open(state / "graph-saves.sqlite")
    try:
        app = _graph(store.saver)
        await app.ainvoke({"n": 0}, CFG, durability="sync")
        _sql(store.path, "UPDATE checkpoints SET metadata = ?", (json.dumps(LC1),))
        got = await store.saver.aget_tuple(CFG)
        assert got.metadata == LC1 and type(got.metadata) is dict
        listed = [t.metadata async for t in store.saver.alist(CFG)]
        assert listed and all(m == LC1 for m in listed)
        snap = await app.aget_state(CFG)
        assert snap.metadata == LC1 and snap.values == {"n": 1, "seen": "done"}
        assert revived == []
    finally:
        await store.close()


async def test_a_saver_holding_an_unknown_serializer_is_refused(tmp_path, connects):
    state = _state(tmp_path)
    path = state / "graph-saves.sqlite"

    class Upgraded(AsyncSqliteSaver):  # a future saver with a third serializer
        def __init__(self, conn, *, serde=None):
            super().__init__(conn, serde=serde)
            self.metadata_serde = JsonPlusSerializer()

    with pytest.raises(SaveFileProblem, match="metadata_serde"):
        await SaveStore.open(path, saver_factory=Upgraded)
    assert connects == [str(path)]
    store = await SaveStore.open(path)  # the refused open left nothing behind
    await store.close()


# --- 12: lazy imports ---------------------------------------------------------


def test_importing_the_saves_module_imports_no_langgraph():
    code = (
        "import sys\n"
        "import switchboard.workflow.graph.saves\n"
        "print(sorted(m for m in sys.modules\n"
        "    if m.split('.')[0] in ('langgraph', 'langchain_core', 'langsmith')))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "[]"
    assert saves.SaveFileProblem is SaveFileProblem
