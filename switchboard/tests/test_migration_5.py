"""M4L Task 1: migration 5 (`linear_issues`, `linear_ops`; spec §8).

Failure modes pinned here (written before the code, AGENTS.md):
1. a version-4 database holding M4 rows (a delivery task, its workflow, its
   `task_sources` brief) loses or changes a row when it migrates to 5, or the
   new tables start non-empty;
2. a second process that already migrated to 5 migrates again (a duplicate
   CREATE raises), or a version-4 build opening a version-5 database does not
   refuse it;
3. two `linear_issues` rows point at one task (two issues, one delivery);
4. two `linear_ops` rows share an `op_key` (a write-back journalled twice);
5. a `linear_ops` row names an issue or a task that does not exist.
"""

import sqlite3

import pytest

from switchboard.core.migrations import MIGRATIONS, SchemaTooNew, migrate
from switchboard.core.store import SCHEMA, connect

NOW = "2026-10-04T09:00:00+00:00"


def _v4_db(path):
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    assert migrate(conn, [m for m in MIGRATIONS if m[0] <= 4]) == 4  # M4's build
    conn.execute(
        "INSERT INTO tasks (id, title, body, repo, status, phase, default_runtime,"
        " created_at, mode, workflow) VALUES ('t_m4', 'old', 'b', 'app', 'draft',"
        " 'none', 'claude', ?, 'deliver', 'deliver')",
        (NOW,),
    )
    conn.execute(
        "INSERT INTO workflows (id, task_id, kind, version, status, personas_json,"
        " cycle_cap, branch, base_ref, repo_slug, created_at, updated_at)"
        " VALUES ('wf_m4', 't_m4', 'deliver', 1, 'draft', '{}', 5, 'sb/t_m4',"
        " 'main', 'octo/app', ?, ?)",
        (NOW, NOW),
    )
    conn.execute(
        "INSERT INTO task_sources (task_id, source, external_ref, brief_json,"
        " created_at) VALUES ('t_m4', 'form', NULL, '{\"schema\": 1}', ?)",
        (NOW,),
    )
    return conn


def _dump(conn, table):
    return [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def test_version_4_database_with_m4_rows_migrates_to_5_intact(tmp_path):
    path = tmp_path / "s.db"
    old = _v4_db(path)
    before = {t: _dump(old, t) for t in ("tasks", "workflows", "task_sources")}
    old.close()
    # M4b Task 1 (deliberate): migration 6 exists now; this pins M4L's build
    # (versions up to 5) on a raw connection, since `connect` migrates to the
    # latest (as M4L did for test_migration_4). `again` below is the latest.
    m5 = [m for m in MIGRATIONS if m[0] <= 5]
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    assert migrate(conn, m5) == m5[-1][0] == 5  # this build migrates to 5
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
    assert {t: _dump(conn, t) for t in before} == before
    for table in ("linear_issues", "linear_ops"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    assert migrate(conn, m5) == 5  # a second call (another process): no-op
    conn.close()
    # end M4b Task 1
    again = connect(path)
    # M5 Task 2 (deliberate): migration 10 appends workflows.executor_version
    # (NULL on a pre-M5 row), so the latest build reads one more column; every
    # older column must read exactly as before.
    got = {t: _dump(again, t) for t in before}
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


def test_an_m4_build_refuses_a_version_5_database(tmp_path):
    conn = connect(tmp_path / "s.db")
    with pytest.raises(SchemaTooNew):
        migrate(conn, [m for m in MIGRATIONS if m[0] <= 4])


def _task(conn, task_id):
    conn.execute(
        "INSERT INTO tasks (id, title, body, repo, status, phase, default_runtime,"
        " created_at) VALUES (?, 'x', '', 'app', 'draft', 'none', 'claude', 'now')",
        (task_id,),
    )


def _issue(conn, issue_id, task_id=None):
    conn.execute(
        "INSERT INTO linear_issues (issue_id, identifier, url, title, team_key,"
        " state_type, state_name, assigned_to_me, labelled, intake, task_id,"
        " linear_updated_at, first_seen_at, updated_at) VALUES"
        " (?, 'ENG-1', 'https://linear.app/a/issue/ENG-1', 't', 'ENG', 'unstarted',"
        " 'Todo', 1, 1, 'admitted', ?, 'n', 'n', 'n')",
        (issue_id, task_id),
    )


OP_SQL = (
    "INSERT INTO linear_ops (id, issue_id, task_id, kind, milestone, op_key,"
    " state, request_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)"
)
OP = (
    "op_1", "u1", "t_1", "comment", "plan_approved", "comment:u1:plan_approved",
    "pending", "{}", "n", "n",
)  # fmt: skip


def test_one_issue_row_per_task_and_unique_op_keys(tmp_path):
    conn = connect(tmp_path / "s.db")
    _task(conn, "t_1")
    _issue(conn, "u1", "t_1")
    _issue(conn, "u3")  # many rows without a task are fine
    _issue(conn, "u4")
    with pytest.raises(sqlite3.IntegrityError):
        _issue(conn, "u2", "t_1")
    conn.execute(OP_SQL, OP)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(OP_SQL, ("op_2", *OP[1:]))
    row = conn.execute("SELECT * FROM linear_ops WHERE id = 'op_1'").fetchone()
    assert (row["attempts"], row["receipt_json"], row["error"]) == (0, None, None)
    issue = conn.execute("SELECT * FROM linear_issues WHERE issue_id = 'u1'").fetchone()
    assert (issue["changes_json"], issue["notified_json"]) == ("[]", "[]")


def test_an_op_needs_a_real_issue_and_task(tmp_path):
    conn = connect(tmp_path / "s.db")
    _task(conn, "t_1")
    with pytest.raises(sqlite3.IntegrityError):  # no issue u1
        conn.execute(OP_SQL, OP)
    _issue(conn, "u1", "t_1")
    with pytest.raises(sqlite3.IntegrityError):  # no task t_9
        conn.execute(OP_SQL, ("op_2", "u1", "t_9", *OP[3:5], "k2", *OP[6:]))
