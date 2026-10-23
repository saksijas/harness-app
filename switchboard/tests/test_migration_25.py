"""Migration 25 (031 Task 1): composed tasks (design B), additive, with its
guards.

Failure modes: the migration is not additive (a 24 database loses rows or is
not upgradable); a second armed wait for one task is stored; a queued agent
with no run cannot be stored; two agents share a `run_id`; two agents of one
task share an ordinal; a `capability`, `state`, `kind`, `author`, `armed_by`,
`fired_why`, `finished_outcome` or `started_by` outside its CHECK set is
stored.
"""

import sqlite3

import pytest

from switchboard.core import migrations
from switchboard.core.migrations import migrate, schema_version
from switchboard.core.store import SCHEMA

TABLES = {"composed_tasks", "compose_agents", "notebook_entries", "compose_waits"}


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


def columns(conn, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def insert_task(conn, task_id: str = "t1", **cols) -> None:
    row = {
        "id": task_id, "title": "keep", "body": "", "repo": "app",
        "status": "active", "phase": "brainstorm", "default_runtime": "claude",
        "created_at": "n", **cols,
    }  # fmt: skip
    conn.execute(
        f"INSERT INTO tasks ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
        tuple(row.values()),
    )


def insert_composed(conn, task_id: str = "t1", **cols) -> None:
    row = {"task_id": task_id, "goal": "g", "updated_at": "n", **cols}
    conn.execute(
        f"INSERT INTO composed_tasks ({', '.join(row)})"
        f" VALUES ({', '.join('?' * len(row))})",
        tuple(row.values()),
    )


def insert_agent(
    conn,
    *,
    agent_id: str = "t_child",
    task: str = "t1",
    run_id: str | None = None,
    ordinal: int = 1,
    capability: str = "build",
    state: str = "idle",
) -> None:
    conn.execute(
        "INSERT INTO compose_agents (agent_id, task_id, run_id, ordinal,"
        " capability, runtime, state, brief_digest, created_at)"
        " VALUES (?, ?, ?, ?, ?, 'claude', ?, 'd', 'n')",
        (agent_id, task, run_id, ordinal, capability, state),
    )


def insert_run(conn, run_id: str, task_id: str = "t1") -> None:
    conn.execute(
        "INSERT INTO runs (id, task_id, runtime, role, status, last_activity_at,"
        " created_at) VALUES (?, ?, 'claude', 'build', 'running', 'n', 'n')",
        (run_id, task_id),
    )


def insert_entry(conn, *, seq: int = 1, kind: str = "decision", author: str = "core"):
    conn.execute(
        "INSERT INTO notebook_entries (id, task_id, seq, kind, author, text,"
        " created_at) VALUES (?, 't1', ?, ?, ?, 'x', 'n')",
        (f"nb_{seq}_{kind}_{author}", seq, kind, author),
    )


def insert_wait(
    conn,
    *,
    ident: str = "wt_1",
    task: str = "t1",
    armed_by: str = "orchestrator",
    fired_at: str | None = None,
    fired_why: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO compose_waits (id, task_id, until, deadline, armed_by,"
        " fired_at, fired_why) VALUES (?, ?, 'any_idle', 'd', ?, ?, ?)",
        (ident, task, armed_by, fired_at, fired_why),
    )


@pytest.fixture
def conn(tmp_path):
    c = db_at_version(tmp_path, 25)
    insert_task(c)
    return c


def test_migration_25_from_24(tmp_path):
    conn = db_at_version(tmp_path, 24)
    insert_task(conn)
    # asks Task 1: up to 25 (26 rebuilds improve_findings)
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= 25])
    assert schema_version(conn) == 25
    assert tables(conn) >= TABLES
    assert "started_by" in columns(conn, "tasks")
    assert {"agent_id", "run_id"} <= columns(conn, "compose_agents")
    row = conn.execute("SELECT title, started_by FROM tasks").fetchone()
    assert (row["title"], row["started_by"]) == ("keep", None)
    assert columns(conn, "composed_tasks") == {
        "task_id", "workflow_id", "goal", "branch", "target_json", "plan_ref",
        "plan_commit", "plan_blob", "plan_question_id", "plan_approved_at",
        "plan_approved_by", "turns", "turn_cap", "finished_outcome", "pr_url",
        "pr_number", "history", "updated_at",
    }  # fmt: skip
    assert columns(conn, "compose_agents") == {
        "agent_id", "task_id", "run_id", "ordinal", "capability", "runtime",
        "account", "branch", "checkout_ref", "state", "brief_digest",
        "created_at", "ended_at",
    }  # fmt: skip
    assert columns(conn, "notebook_entries") == {
        "id", "task_id", "seq", "kind", "author", "agent_id", "text", "folded",
        "closed", "created_at",
    }  # fmt: skip
    assert columns(conn, "compose_waits") == {
        "id", "task_id", "until", "deadline", "armed_by", "fired_at", "fired_why",
    }  # fmt: skip


def test_composed_defaults(conn):
    insert_composed(conn)
    row = conn.execute("SELECT * FROM composed_tasks").fetchone()
    assert (row["turns"], row["turn_cap"], row["history"]) == (0, 40, "")
    assert row["finished_outcome"] is None and row["branch"] is None
    insert_entry(conn)
    entry = conn.execute("SELECT folded, closed FROM notebook_entries").fetchone()
    assert (entry["folded"], entry["closed"]) == (0, 0)


def test_one_armed_wait_per_task(conn):
    insert_wait(conn)
    with pytest.raises(sqlite3.IntegrityError):
        insert_wait(conn, ident="wt_2")
    insert_wait(conn, ident="wt_other", task="t2")  # another task's own wait
    conn.execute("UPDATE compose_waits SET fired_at = 'n', fired_why = 'met'")
    insert_wait(conn, ident="wt_3")  # the first fired: a new one is armed
    armed = conn.execute(
        "SELECT id FROM compose_waits WHERE task_id = 't1' AND fired_at IS NULL"
    ).fetchall()
    assert [r["id"] for r in armed] == ["wt_3"]


def test_queued_agent_has_no_run(conn):
    insert_agent(conn, agent_id="t_child", run_id=None, state="queued")
    insert_agent(conn, agent_id="t_child2", run_id=None, ordinal=2, state="queued")
    insert_run(conn, "r_1")
    conn.execute("UPDATE compose_agents SET run_id = 'r_1' WHERE agent_id = 't_child'")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "UPDATE compose_agents SET run_id = 'r_1' WHERE agent_id = 't_child2'"
        )


def test_two_agents_of_one_task_never_share_an_ordinal(conn):
    insert_agent(conn, agent_id="t_a", ordinal=1)
    with pytest.raises(sqlite3.IntegrityError):
        insert_agent(conn, agent_id="t_b", ordinal=1)
    insert_agent(conn, agent_id="t_c", task="t2", ordinal=1)  # another task


def test_seq_is_unique_per_task(conn):
    insert_entry(conn, seq=1)
    with pytest.raises(sqlite3.IntegrityError):
        insert_entry(conn, seq=1, kind="core")


@pytest.mark.parametrize(
    "write",
    [
        lambda c: insert_agent(c, capability="admin"),
        lambda c: insert_agent(c, state="running_fast"),
        lambda c: insert_entry(c, kind="note"),
        lambda c: insert_entry(c, author="agent"),
        lambda c: insert_wait(c, armed_by="agent"),
        lambda c: insert_wait(c, fired_at="n", fired_why="late"),
        lambda c: insert_composed(c, finished_outcome="merged"),
        lambda c: insert_task(c, "t_x", started_by="someone"),
        lambda c: insert_task(c, "t_y", started_by="Operator"),
    ],
    ids=[
        "capability", "state", "kind", "author", "armed_by", "fired_why",
        "finished_outcome", "started_by", "started_by_case",
    ],
)  # fmt: skip
def test_values_outside_their_sets_are_refused(conn, write):
    with pytest.raises(sqlite3.IntegrityError):
        write(conn)


@pytest.mark.parametrize(
    "write",
    [
        *(lambda c, v=v: insert_agent(c, capability=v)
          for v in ("read", "review", "build", "research")),
        *(lambda c, v=v: insert_agent(c, state=v)
          for v in ("queued", "running", "idle", "waiting", "stopped", "done")),
        *(lambda c, v=v: insert_entry(c, kind=v)
          for v in ("decision", "core", "open_point", "summary")),
        *(lambda c, v=v: insert_entry(c, author=v) for v in ("core", "orchestrator")),
        *(lambda c, v=v: insert_wait(c, armed_by=v) for v in ("orchestrator", "core")),
        *(lambda c, v=v: insert_wait(c, fired_at="n", fired_why=v)
          for v in ("met", "timeout", "cancelled")),
        *(lambda c, v=v: insert_composed(c, finished_outcome=v)
          for v in ("pr", "answered", "cancelled")),
        *(lambda c, v=v: insert_task(c, "t_ok", started_by=v)
          for v in ("operator", "core")),
    ],
)  # fmt: skip
def test_values_inside_their_sets_are_stored(conn, write):
    write(conn)
