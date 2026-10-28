"""Migration 27 (031 Task 14, B-R21): the dormant Pair tables are retired.

Failure modes:
1. `pair_state` or `pair_messages` survives the migration;
2. another table (or a row in one) is lost or changed on the way: the drop
   is the only change, everything else of a 26 database is intact;
3. a fresh database does not reach 27, or `LATEST_VERSION` is not 27;
4. a 26 database that still had Pair rows (never written: Core refused pair
   tasks) is not upgradable.
"""

import sqlite3

from switchboard.core import migrations
from switchboard.core.migrations import LATEST_VERSION, migrate, schema_version
from switchboard.core.store import SCHEMA

PAIR = {"pair_state", "pair_messages"}
# workspace Task 1: migration 28 came after; these tests stop at 27
UP_TO_27 = [m for m in migrations.MIGRATIONS if m[0] <= 27]
# end workspace Task 1


def db_at_version(tmp_path, version: int) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= version])
    assert schema_version(conn) == version
    return conn


def tables(conn) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    return {r["name"] for r in rows}


def indexes(conn) -> dict[str, str]:
    rows = conn.execute(
        "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index'"
        " AND name NOT LIKE 'sqlite_autoindex%'"
    )
    return {r["name"]: r["tbl_name"] for r in rows}


def dump(conn, table: str) -> list[tuple]:
    return [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def seed(conn) -> None:
    """A task, its Deliver workflow (history) and an attention item."""
    conn.execute(
        "INSERT INTO tasks (id, title, body, repo, status, phase,"
        " default_runtime, created_at, workflow) VALUES"
        " ('t1', 'keep', '', 'app', 'done', 'brainstorm', 'claude', 'n',"
        " 'deliver')"
    )
    conn.execute(
        "INSERT INTO workflows (id, task_id, kind, version, status,"
        " personas_json, cycle_cap, branch, base_ref, repo_slug, created_at,"
        " updated_at) VALUES ('wf1', 't1', 'deliver', 1, 'delivered', '{}', 5,"
        " 'sb/t1', 'main', 'octo/app', 'n', 'n')"
    )
    conn.execute(
        "INSERT INTO attention_items (id, task_id, event_kind, key, decision,"
        " created_at) VALUES ('at1', 't1', 'pr.ready', 'k1', 'interrupt', 'n')"
    )


def test_latest_version_is_27():
    # workspace Task 1: 27 stays; migration 28 (run_transcript) follows it
    assert LATEST_VERSION >= 27
    assert 27 in [v for v, _ in migrations.MIGRATIONS]
    # end workspace Task 1


def test_migration_27_drops_the_pair_tables_and_keeps_everything_else(tmp_path):
    conn = db_at_version(tmp_path, 26)
    assert tables(conn) >= PAIR
    seed(conn)
    before_tables = tables(conn) - PAIR
    before_indexes = {n: t for n, t in indexes(conn).items() if t not in PAIR}
    before_rows = {t: dump(conn, t) for t in before_tables}

    assert migrate(conn, UP_TO_27) == 27
    assert not (PAIR & tables(conn))
    assert tables(conn) == before_tables
    assert indexes(conn) == before_indexes
    assert {t: dump(conn, t) for t in before_tables} == before_rows


def test_a_26_database_with_pair_rows_still_upgrades(tmp_path):
    conn = db_at_version(tmp_path, 26)
    seed(conn)
    conn.execute(
        "INSERT INTO pair_state (workflow_id, round_cap, updated_at)"
        " VALUES ('wf1', 5, 'n')"
    )
    conn.execute(
        "INSERT INTO pair_messages (id, workflow_id, seq, phase, round, sender,"
        " recipient, kind, text, created_at) VALUES ('pm1', 'wf1', 1, 'plan', 0,"
        " 'author', 'reviewer', 'message', 'hi', 'n')"
    )
    assert migrate(conn, UP_TO_27) == 27
    assert not (PAIR & tables(conn))
    assert dump(conn, "workflows")[0][0] == "wf1"


def test_a_fresh_database_reaches_27(tmp_path):
    conn = sqlite3.connect(tmp_path / "fresh.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    assert migrate(conn, UP_TO_27) == 27
    assert schema_version(conn) == 27
    assert not (PAIR & tables(conn))
