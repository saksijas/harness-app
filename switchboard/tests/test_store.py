import sqlite3

import pytest

from switchboard.core.store import connect, new_id


def test_schema_and_pending_uniqueness(tmp_path):
    conn = connect(tmp_path / "db.sqlite")
    names = {
        r["name"]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"tasks", "runs", "questions", "messages", "accounts", "events"} <= names
    task_insert = (
        "INSERT INTO tasks (id,title,body,repo,status,phase,default_runtime,"
        "created_at) VALUES ('t1','x','','app','draft','brainstorm','claude','n')"
    )
    conn.execute(task_insert)
    run_insert = (
        "INSERT INTO runs (id,task_id,runtime,role,status,last_activity_at,"
        "created_at) VALUES ('r1','t1','claude','build','running','n','n')"
    )
    conn.execute(run_insert)
    sql = (
        "INSERT INTO questions (id,run_id,kind,body_json,status,created_at) "
        "VALUES (?, 'r1', 'decision', '{}', 'pending', 'n')"
    )
    conn.execute(sql, ("q1",))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql, ("q2",))


def test_new_id_prefix():
    a, b = new_id("t"), new_id("t")
    assert a.startswith("t_") and a != b
