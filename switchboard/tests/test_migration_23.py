"""Migration 23 (mockups Task 2): additive, with its guards.

Failure modes: the migration is not additive (a 22 database loses rows or is
not upgradable); an owner kind or a mockup kind outside the known ones is
stored; a row claims bytes (a sha256) and a problem at once, or neither; the
owner index is missing (every question read would scan the table).
"""

import sqlite3

import pytest

from switchboard.core import migrations
from switchboard.core.migrations import migrate, schema_version
from switchboard.core.store import SCHEMA


def db_at_version(tmp_path, version: int) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= version])
    assert schema_version(conn) == version
    return conn


def insert(
    conn,
    *,
    owner_kind: str = "question",
    kind: str | None = "svg",
    sha256: str | None = "0" * 64,
    problem: str | None = None,
    ident: str = "mk_1",
) -> None:
    conn.execute(
        "INSERT INTO mockups (id, owner_kind, owner_id, seq, name, kind, size,"
        " sha256, slot_q, slot_o, problem, created_at)"
        " VALUES (?, ?, 'q_1', 0, 'a.svg', ?, 10, ?, 0, NULL, ?, 'n')",
        (ident, owner_kind, kind, sha256, problem),
    )


def test_migration_23_from_22_adds_mockups(tmp_path):
    conn = db_at_version(tmp_path, 22)
    conn.execute(
        "INSERT INTO tasks (id,title,body,repo,status,phase,default_runtime,"
        "created_at) VALUES ('t1','keep','','app','draft','brainstorm','claude','n')"
    )
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= 23])
    assert schema_version(conn) == 23
    assert conn.execute("SELECT title FROM tasks").fetchone()["title"] == "keep"
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(mockups)")}
    assert columns == {
        "id", "owner_kind", "owner_id", "seq", "name", "kind", "size", "sha256",
        "slot_q", "slot_o", "problem", "created_at",
    }  # fmt: skip
    indexes = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='mockups'"
        )
    }
    assert "mockups_owner" in indexes


@pytest.mark.parametrize("owner_kind", ["question", "plan_output"])
@pytest.mark.parametrize("kind", ["svg", "png", "html"])
def test_known_kinds(tmp_path, owner_kind, kind):
    conn = db_at_version(tmp_path, 23)
    insert(conn, owner_kind=owner_kind, kind=kind)


def test_a_problem_row_has_no_bytes(tmp_path):
    conn = db_at_version(tmp_path, 23)
    insert(conn, kind=None, sha256=None, problem="the file does not exist")


@pytest.mark.parametrize(
    "row",
    [
        {"owner_kind": "message"},
        {"kind": "gif"},
        {"kind": "SVG"},
        {"problem": "bad", "kind": "svg", "sha256": "0" * 64},  # bytes and a problem
        {"problem": None, "kind": None, "sha256": None},  # neither
        {"problem": "bad", "kind": None, "sha256": "0" * 64},
    ],
)
def test_other_rows_are_refused(tmp_path, row):
    conn = db_at_version(tmp_path, 23)
    with pytest.raises(sqlite3.IntegrityError):
        insert(conn, **row)
