"""INFRA-605 slice C: PostgresTemplateStore through a fake that records SQL.

There is no Postgres driver and no server here: every statement goes to
an in-memory fake that models ``pg_database`` just far enough to answer
the store's catalogue query.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence

import pytest

from hermes_orchestrator import refusals
from hermes_orchestrator.migration_env import LoopbackDsn
from hermes_orchestrator.milestone_store import (
    COMMENT_PREFIX,
    MILESTONE_CONFLICT,
    MILESTONE_VANISHED,
    PG_NAME_LIMIT,
    STORE_CONNECTION_MISSING,
    MilestoneMeta,
    MilestoneStoreRefused,
    PostgresTemplateStore,
    WorkingHandle,
)

SECRET_URL = "postgresql://admin:s3cret-pw@127.0.0.1:5439/postgres"
ENV = "REHEARSAL_ADMIN_URL"


class FakeServer:
    """Databases as ``{name: comment}``; records every statement."""

    def __init__(self) -> None:
        self.databases: dict[str, str | None] = {}
        self.statements: list[tuple[str, tuple[object, ...]]] = []
        self.dsns: list[LoopbackDsn] = []
        self.closed = 0

    def connect(self, dsn: LoopbackDsn) -> FakeConnection:
        self.dsns.append(dsn)
        return FakeConnection(self)


class FakeConnection:
    def __init__(self, server: FakeServer) -> None:
        self.server = server

    def close(self) -> None:
        self.server.closed += 1

    def execute(
        self, sql: str, params: Sequence[object] = ()
    ) -> list[tuple[object, ...]]:
        server = self.server
        server.statements.append((sql, tuple(params)))
        dbs = server.databases
        if sql.startswith("SELECT d.datname"):
            length, prefix = params
            return [
                (name, comment, 1000)
                for name, comment in sorted(dbs.items())
                if name[: int(length)] == prefix  # left(datname, n) = prefix
            ]
        if sql.startswith("SELECT pg_database_size"):
            return [(1000,)] if params[0] in dbs else []
        if match := re.fullmatch(
            r'DROP DATABASE IF EXISTS "(\w+)"( WITH \(FORCE\))?', sql
        ):
            dbs.pop(match.group(1), None)
            return []
        if match := re.fullmatch(
            r'CREATE DATABASE "(\w+)" TEMPLATE "(\w+)"( .*)?', sql
        ):
            assert match.group(2) in dbs, "template must exist"
            assert match.group(1) not in dbs
            dbs[match.group(1)] = None  # comments are not copied
            return []
        if re.fullmatch(
            r'ALTER DATABASE "\w+" SET default_transaction_read_only = on', sql
        ):
            return []
        if match := re.fullmatch(r"COMMENT ON DATABASE \"(\w+)\" IS '(.*)'", sql, re.S):
            dbs[match.group(1)] = match.group(2).replace("''", "'")
            return []
        if match := re.fullmatch(r'ALTER DATABASE "(\w+)" RENAME TO "(\w+)"', sql):
            dbs[match.group(2)] = dbs.pop(match.group(1))
            return []
        raise AssertionError(f"unexpected SQL: {sql}")


def _key(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


def _meta(phase: int = 5, *, manifest: str = "pr2-rehearsal") -> MilestoneMeta:
    return MilestoneMeta.build(
        manifest=manifest,
        phase_index=phase,
        phase_name="reconcile-workos",
        key=_key(f"k{phase}"),
        applied={"prisma_migrations": (("20260901_init", "a" * 64),)},
        head_sha="c" * 40,
        base_digest="ab" * 32,
    )


def _store(
    server: FakeServer,
    *,
    namespace: str = "jo_pr2h",
    environ: dict[str, str] | None = None,
    strategy: str = "template-clone",
) -> PostgresTemplateStore:
    return PostgresTemplateStore(
        namespace=namespace,
        connection_env=ENV,
        connect=server.connect,
        strategy=strategy,  # type: ignore[arg-type]
        environ={ENV: SECRET_URL} if environ is None else environ,
    )


def _no_secret(server: FakeServer, *texts: str) -> None:
    for sql, params in server.statements:
        assert "s3cret" not in sql and "s3cret" not in repr(params)
    for text in texts:
        assert "s3cret" not in text and SECRET_URL not in text


@pytest.fixture
def server() -> FakeServer:
    return FakeServer()


def _with_lane(
    server: FakeServer, store: PostgresTemplateStore, run_id: str
) -> WorkingHandle:
    working = store.new_working(run_id=run_id)
    server.databases[working.name] = None
    return working


def test_save_restore_and_replay(server: FakeServer) -> None:
    store = _store(server)
    working = _with_lane(server, store, "run1")
    meta = _meta()

    saved = store.save(working, meta=meta)

    final = store.database_name(meta)
    assert final == f"jo_pr2h_{meta.milestone_id}"
    assert saved.state == "ready" and saved.size_bytes == 1000
    ddl = [sql for sql, _ in server.statements if not sql.startswith("SELECT")]
    tmp = ddl[0].split('"')[1]
    assert tmp.startswith("jo_pr2h_milestone_tmp_05_") and len(tmp) <= PG_NAME_LIMIT
    assert ddl == [
        f'DROP DATABASE IF EXISTS "{tmp}"',
        f'CREATE DATABASE "{tmp}" TEMPLATE "{working.name}" STRATEGY FILE_COPY',
        f'ALTER DATABASE "{tmp}" SET default_transaction_read_only = on',
        f"COMMENT ON DATABASE \"{tmp}\" IS '{COMMENT_PREFIX}{meta.to_json()}'",
        f'ALTER DATABASE "{tmp}" RENAME TO "{final}"',
    ]
    assert server.databases[final] == COMMENT_PREFIX + meta.to_json()
    # The factory got a validated DSN; nothing it logged carries the password.
    assert str(server.dsns[0]) == "127.0.0.1:5439/postgres"
    assert "s3cret" not in repr(server.dsns[0])
    _no_secret(server)
    assert server.closed == len(server.dsns)

    # list() reads the metadata back from the comment.
    assert [m.identity() for m in store.list()] == [meta.identity()]

    # Replay: same identity => the stored one, no DDL.
    count = len(server.statements)
    again = store.save(working, meta=meta)
    assert again.identity() == meta.identity()
    assert all(sql.startswith("SELECT") for sql, _ in server.statements[count:])

    # Restore clones the template into a fresh lane.
    later = store.new_working(run_id="run2")
    server.statements.clear()
    store.restore(saved, working=later)
    assert [sql for sql, _ in server.statements if not sql.startswith("SELECT")] == [
        f'DROP DATABASE IF EXISTS "{later.name}" WITH (FORCE)',
        f'CREATE DATABASE "{later.name}" TEMPLATE "{final}" STRATEGY FILE_COPY',
    ]


def test_restore_strategy_omits_file_copy(server: FakeServer) -> None:
    store = _store(server, strategy="restore")
    working = _with_lane(server, store, "run1")
    store.save(working, meta=_meta())
    creates = [sql for sql, _ in server.statements if sql.startswith("CREATE")]
    assert creates and all("STRATEGY" not in sql for sql in creates)


def test_interrupted_save_converges_on_replay(server: FakeServer) -> None:
    store = _store(server)
    working = _with_lane(server, store, "run1")
    meta = _meta()
    # A crash left the tmp clone behind before its rename.
    tmp = f"jo_pr2h_milestone_tmp_{meta.milestone_id.removeprefix('milestone_')}"[
        :PG_NAME_LIMIT
    ]
    server.databases[tmp] = None
    assert [m.state for m in store.list()] == ["tmp"]

    store.save(working, meta=meta)

    assert tmp not in server.databases
    assert [m.state for m in store.list()] == ["ready"]


def test_restore_of_a_vanished_milestone_refuses(server: FakeServer) -> None:
    store = _store(server)
    working = _with_lane(server, store, "run1")
    meta = store.save(working, meta=_meta())
    store.drop(meta)
    later = store.new_working(run_id="run2")
    server.statements.clear()

    with pytest.raises(MilestoneStoreRefused) as caught:
        store.restore(meta, working=later)

    assert caught.value.code == MILESTONE_VANISHED
    assert all(sql.startswith("SELECT") for sql, _ in server.statements)
    with pytest.raises(MilestoneStoreRefused) as caught:
        store.restore_base(base_digest="ab" * 32, working=later)
    assert caught.value.code == MILESTONE_VANISHED


def test_conflicting_milestone_refuses_with_zero_writes(server: FakeServer) -> None:
    store = _store(server)
    working = _with_lane(server, store, "run1")
    store.save(working, meta=_meta(manifest="first"))
    other = _meta(phase=6)
    server.databases[store.database_name(other)] = "garbage comment"
    server.statements.clear()

    for meta in (_meta(manifest="second"), other):
        with pytest.raises(MilestoneStoreRefused) as caught:
            store.save(working, meta=meta)
        assert caught.value.code == MILESTONE_CONFLICT
    assert all(sql.startswith("SELECT") for sql, _ in server.statements)
    # The malformed one lists as a reject for retention to prune.
    assert sorted(m.state for m in store.list()) == ["ready", "reject"]


@pytest.mark.parametrize("environ", [{}, {ENV: "  "}])
def test_missing_connection_env_refuses(server: FakeServer, environ) -> None:
    store = _store(server, environ=environ)
    with pytest.raises(MilestoneStoreRefused) as caught:
        store.list()
    assert caught.value.code == STORE_CONNECTION_MISSING
    assert ENV in str(caught.value)
    assert server.dsns == [] and server.statements == []
    assert STORE_CONNECTION_MISSING in refusals.REFUSALS


def test_connection_env_is_read_at_call_time(server: FakeServer) -> None:
    environ: dict[str, str] = {}
    store = _store(server, environ=environ)
    with pytest.raises(MilestoneStoreRefused):
        store.usage_bytes()
    environ[ENV] = SECRET_URL
    assert store.usage_bytes() == 0
    assert SECRET_URL not in repr(vars(store).get("_connect"))
    assert all(
        SECRET_URL not in repr(value)
        for key, value in vars(store).items()
        if key != "_environ"
    )


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://admin:s3cret-pw@db.example.com:5432/postgres",
        "postgresql://admin:s3cret-pw@10.0.0.5/postgres",
        "mysql://admin:s3cret-pw@127.0.0.1/postgres",
        "postgresql://admin:s3cret-pw@127.0.0.1:5439/",
    ],
)
def test_non_loopback_dsn_refuses_without_echoing_it(
    server: FakeServer, url: str
) -> None:
    store = _store(server, environ={ENV: url})
    with pytest.raises(MilestoneStoreRefused) as caught:
        store.list()
    assert caught.value.code == STORE_CONNECTION_MISSING
    assert "s3cret" not in str(caught.value) and "example.com" not in str(caught.value)
    assert server.dsns == []


def test_names_fit_63_and_the_namespace_is_capped() -> None:
    server = FakeServer()
    store = _store(server, namespace="abcdefghi")
    meta = _meta(phase=99)
    name = store.database_name(meta)
    assert len(name) == PG_NAME_LIMIT
    assert re.fullmatch(r"abcdefghi_milestone_99_[0-9a-f]{40}", name)
    with pytest.raises(ValueError):
        _store(server, namespace="abcdefghij")
    with pytest.raises(ValueError):
        _store(server, namespace="Bad-Name")
    with pytest.raises(ValueError):
        store.new_working(run_id="x" * 60)


def test_catalogue_uses_left_prefix_never_like(server: FakeServer) -> None:
    store = _store(server, namespace="jo_pr2")
    # ``_`` is a LIKE wildcard: jo_pr2h and joXpr2 must never be ours.
    foreign = {
        "jo_pr2h_milestone_05_" + "0" * 40: None,
        "joxpr2_milestone_05_" + "0" * 40: None,
        "jo_pr2_checkpoint_05": None,
        "jo_pr2_green": None,
    }
    server.databases.update(foreign)
    working = _with_lane(server, store, "run1")
    store.save(working, meta=_meta())

    selects = [(sql, p) for sql, p in server.statements if "pg_database d" in sql]
    assert selects
    for sql, params in selects:
        assert "LIKE" not in sql.upper()
        assert "left(d.datname, %s) = %s" in sql
        assert params == (len("jo_pr2_"), "jo_pr2_")
    listed = store.list()
    assert [m.milestone_id for m in listed] == [_meta().milestone_id]
    # Usage counts own names only: the lane, the milestone, and green.
    assert store.usage_bytes() == 3000


def test_store_refuses_names_outside_its_namespace(server: FakeServer) -> None:
    store = _store(server)
    foreign = WorkingHandle(run_id="run1", name="jo_pr2_lane_run1")
    with pytest.raises(ValueError):
        store.save(foreign, meta=_meta())
    with pytest.raises(ValueError):
        store.restore(_meta(), working=foreign)
    assert server.statements == []
