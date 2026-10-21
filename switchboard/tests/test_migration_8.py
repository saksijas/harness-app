"""M4S Task 4: migration 8 (`mcp_pins`, `repo_guards`; M4S spec §11).

The plan and spec say 7; M4b's final fix round took 7
(`stack_snapshots.trusted_base_sha`), so M4S is 8 and M5 moves to 9.

Failure modes pinned here (written before the code, AGENTS.md):
1. a version-7 database holding M4b rows (a stack review with a snapshot,
   its trusted base) loses or changes a row when it migrates to 8, or the
   new tables start non-empty;
2. a second process that already migrated to 8 migrates again (a duplicate
   CREATE raises), or an M4b-final build (up to 7) opening a version-8
   database does not refuse it;
3. the M4S migration is not the last one, or is not 8 (someone renumbered,
   or appended before it);
4. two live pins for one (repo, runtime, name), so a check could read
   either; or a superseded pin blocks a re-pin (the partial unique index
   is a plain one); or a third pin after two superseded ones is refused;
5. a pin row without `file_args_json` stores NULL (readers expect a JSON
   list), or `env_sha256` is required (a server with no env has none);
6. two guard rows for one repo, so the guard could read a stale hash.
"""

import sqlite3

import pytest

from switchboard.core.migrations import MIGRATIONS, SchemaTooNew, migrate
from switchboard.core.store import SCHEMA, connect

NOW = "2026-10-05T09:00:00+00:00"


def m4s_version() -> int:
    for version, statements in MIGRATIONS:
        if any("CREATE TABLE mcp_pins" in s for s in statements):
            return version
    raise AssertionError("no M4S migration")


def _dump(conn, table):
    return [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def _v7_db(path):
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    assert migrate(conn, [m for m in MIGRATIONS if m[0] <= 7]) == 7  # M4b final
    conn.execute(
        "INSERT INTO tasks (id, title, body, repo, status, phase, default_runtime,"
        " created_at, mode, workflow) VALUES ('t_1', 'stack', 'b', 'app', 'draft',"
        " 'none', 'claude', ?, 'review_stack', 'review_stack')",
        (NOW,),
    )
    conn.execute(
        "INSERT INTO workflows (id, task_id, kind, version, status, personas_json,"
        " cycle_cap, branch, base_ref, repo_slug, created_at, updated_at)"
        " VALUES ('wf_1', 't_1', 'review_stack', 1, 'draft', '{}', 5, 'sb/t_1',"
        " 'main', 'octo/app', ?, ?)",
        (NOW, NOW),
    )
    conn.execute(
        "INSERT INTO stack_reviews (id, repo, repo_slug, prs_json, personas_json,"
        " created_by, created_via, created_at, updated_at) VALUES"
        " ('sr_1', 'app', 'octo/app', '[1]', '{}', 'user', 'web', ?, ?)",
        (NOW, NOW),
    )
    conn.execute(
        "INSERT INTO stack_snapshots (id, review_id, seq, task_id, workflow_id,"
        " digest, base_ref, base_sha, combined_base_sha, top_head_sha, taken_at,"
        " trusted_base_sha) VALUES ('ss_1', 'sr_1', 1, 't_1', 'wf_1', 'd', 'main',"
        " 'a', 'b', 'c', ?, 'tb')",
        (NOW,),
    )
    return conn


OLD_TABLES = ("tasks", "workflows", "stack_reviews", "stack_snapshots")


def test_version_7_database_with_m4b_rows_migrates_to_8_intact(tmp_path):
    # (3)
    # M4R Task 1 (deliberate): migration 9 (M4R) now follows 8, so this
    # pins M4S's build (versions up to 8); M4R's own last-and-additive check
    # is test_migration_9.py.
    m8 = [m for m in MIGRATIONS if m[0] <= 8]
    assert m4s_version() == 8 and m8[-1][0] == 8
    # end M4R Task 1
    path = tmp_path / "s.db"
    old = _v7_db(path)
    before = {t: _dump(old, t) for t in OLD_TABLES}
    old.close()
    # (1) pinned to this build's migrations (up to 8) on a raw connection, as
    # M4L and M4b did for their predecessors: a later milestone's migration
    # must not change what this test proves.
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    assert migrate(conn, m8) == 8
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 8
    assert {t: _dump(conn, t) for t in OLD_TABLES} == before
    for table in ("mcp_pins", "repo_guards"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    assert migrate(conn, m8) == 8  # (2) a second process: no-op
    conn.close()
    again = connect(path)
    # M5 Task 2 (deliberate): migration 10 appends workflows.executor_version
    # (NULL on a pre-M5 row), so the latest build reads one more column; every
    # older column must read exactly as before.
    got = {t: _dump(again, t) for t in OLD_TABLES}
    assert all(r[-1] is None for r in got["workflows"])
    got["workflows"] = [r[:-1] for r in got["workflows"]]
    # P2b Task 1 (deliberate): migration 17 appends tasks.github_issue (NULL on
    # an older row); every older column must read exactly as before.
    assert all(r[-1] is None for r in got["tasks"])
    got["tasks"] = [r[:-1] for r in got["tasks"]]
    # end P2b Task 1
    # Pair Task 1 (deliberate): migration 20 appends tasks.acknowledged_at.
    assert all(r[-1] is None for r in got["tasks"])
    got["tasks"] = [r[:-1] for r in got["tasks"]]
    # end Pair Task 1
    # 031 Task 1 (deliberate): migration 25 appends tasks.started_by (NULL on
    # an older row).
    assert all(r[-1] is None for r in got["tasks"])
    got["tasks"] = [r[:-1] for r in got["tasks"]]
    # end 031 Task 1
    assert got == before
    # end M5 Task 2


def test_an_m4b_final_build_refuses_a_version_8_database(tmp_path):
    # (2)
    conn = connect(tmp_path / "s.db")
    with pytest.raises(SchemaTooNew):
        migrate(conn, [m for m in MIGRATIONS if m[0] <= 7])


PIN_SQL = (
    "INSERT INTO mcp_pins (id, repo, runtime, name, definition_sha256,"
    " definition_json, pinned_by, pinned_at, superseded_at)"
    " VALUES (?, 'app', 'claude', 'docs', 'h', '{}', 'operator', ?, ?)"
)


def test_one_live_pin_per_server_and_superseded_rows_stay(tmp_path):
    # (4)
    conn = connect(tmp_path / "s.db")
    conn.execute(PIN_SQL, ("p1", NOW, None))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(PIN_SQL, ("p2", NOW, None))
    conn.execute("UPDATE mcp_pins SET superseded_at = ? WHERE id = 'p1'", (NOW,))
    conn.execute(PIN_SQL, ("p2", NOW, None))  # the re-pin
    conn.execute("UPDATE mcp_pins SET superseded_at = ? WHERE id = 'p2'", (NOW,))
    conn.execute(PIN_SQL, ("p3", NOW, None))
    rows = conn.execute(
        "SELECT id, superseded_at IS NULL AS live FROM mcp_pins ORDER BY id"
    ).fetchall()
    assert [tuple(r) for r in rows] == [("p1", 0), ("p2", 0), ("p3", 1)]
    # Another runtime or repo with the same server name is its own pin.
    conn.execute(
        "INSERT INTO mcp_pins (id, repo, runtime, name, definition_sha256,"
        " definition_json, pinned_by, pinned_at) VALUES"
        " ('p4', 'app', 'codex', 'docs', 'h', '{}', 'cli', ?)",
        (NOW,),
    )
    # (5)
    row = conn.execute("SELECT * FROM mcp_pins WHERE id = 'p3'").fetchone()
    assert row["file_args_json"] == "[]"
    assert (row["env_sha256"], row["command_path"], row["command_sha256"]) == (
        None,
        None,
        None,
    )


def test_one_guard_row_per_repo(tmp_path):
    # (6)
    conn = connect(tmp_path / "s.db")
    sql = (
        "INSERT INTO repo_guards (repo, git_config_sha256, recorded_at,"
        " recorded_by) VALUES (?, 'h', ?, 'repo_add')"
    )
    conn.execute(sql, ("app", NOW))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql, ("app", NOW))
    conn.execute(sql, ("web", NOW))
    with pytest.raises(sqlite3.IntegrityError):  # NOT NULL hash
        conn.execute(
            "INSERT INTO repo_guards (repo, git_config_sha256, recorded_at,"
            " recorded_by) VALUES ('x', NULL, ?, 'operator')",
            (NOW,),
        )
