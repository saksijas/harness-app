"""Migration 35 (034 Task 1): `gate_checks` seeded with the gate's eight
checks and `gate_results` (spec 2026-11-03-034 Data), additive.

Failure modes, written before the code (AGENTS.md):
1. a fresh database does not reach 35, or misses a table or a seeded check;
2. a 34 database loses a row on the way;
3. a result other than pass / fail, a `by` or `via` outside the spec, or a
   result of an unknown check is stored.
"""

import sqlite3

import pytest

from switchboard.core import migrations
from switchboard.core.migrations import LATEST_VERSION, migrate, schema_version
from switchboard.core.store import SCHEMA

IDS = ["G1", "G2", "G3", "G4", "G5", "G6", "L1-030", "L3-030"]


def at(tmp_path, version: int) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= version])
    return conn


def result(conn, check="G1", res="pass", by="operator", via="web") -> None:
    conn.execute(
        "INSERT INTO gate_results (check_id, result, note, evidence_url, by,"
        " via, recorded_at) VALUES (?, ?, '', NULL, ?, ?, 'n')",
        (check, res, by, via),
    )


def test_latest_version_has_35():
    assert 35 in [v for v, _ in migrations.MIGRATIONS]
    assert LATEST_VERSION >= 35


def test_upgrade_seeds_the_checks_and_keeps_rows(tmp_path):
    conn = at(tmp_path, 34)
    conn.execute(
        "INSERT INTO base_checks (repo, base_sha, cmd_digest, name, status,"
        " timed_out, at) VALUES ('app', 'b', 'd', 'unit', 'ran', 0, 'n')"
    )
    migrate(conn)
    assert schema_version(conn) == LATEST_VERSION
    assert conn.execute("SELECT COUNT(*) FROM base_checks").fetchone()[0] == 1
    rows = conn.execute(
        "SELECT id, title, how, source FROM gate_checks ORDER BY position"
    ).fetchall()
    assert [r["id"] for r in rows] == IDS
    assert all(r["title"] and r["how"] for r in rows)
    assert [r["source"] for r in rows] == ["034"] * 6 + ["030"] * 2


def test_results_store_and_refuse_bad_values(tmp_path):
    conn = at(tmp_path, LATEST_VERSION)
    result(conn)
    result(conn, "L3-030", "fail", "orchestrator", "chat")
    result(conn, "G2", "pass", "operator", "telegram")
    for bad in (
        dict(res="maybe"),
        dict(by="agent"),
        dict(via="email"),
        dict(check="G9"),
    ):
        with pytest.raises(sqlite3.IntegrityError):
            result(conn, **bad)
