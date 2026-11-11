"""M4R Task 1: migration 9 (stall recovery, usage, caps, hooks; M4R spec §11).

M4b took 7 (the trusted checklist SHA) and M4S took 8, so M4R is 9 and M5
moves to 10.

Failure modes pinned here (written before the code, AGENTS.md):
1. a version-8 (M4S) database holding rows in `tasks`, `runs`,
   `workflows`, `workflow_steps`, `mcp_pins` and `repo_guards` loses or
   changes a row, or an existing table or index changes its definition,
   when it migrates to 9; a new table starts non-empty; `user_version` is
   not 9;
2. a table or index of spec §11 is missing, or has other columns than the
   spec's (an SQL `--` comment kept inside a one-line statement would
   silently cut the rest of the table off);
3. a second run (another process that already migrated) is not a no-op;
   an M4S build (versions up to 8) does not refuse a version-9 database;
   a database at version 10 (a future build) is not refused (`SchemaTooNew`);
4. the M4R migration is not 9 or not the last one (someone renumbered, or
   appended before it);
5. the defaults readers rely on are missing: a heartbeat's open and recent
   tools are not `'[]'`, `agent_seconds_since_git` not 0; a budget row's
   counters not 0 and `cost_complete` not 1;
6. the uniqueness the policy counts on is missing: two stalls with one
   `(lineage, seq)`, two usage rows with one `(run_id, segment, seq)`, two
   heartbeats for one run, two budget rows for one task;
7. a stall, a usage row, a budget, an extension or a hook allow naming a
   run or task that does not exist is accepted (foreign keys on); an
   event hook's `hook_runs` row without a task is refused (it has none).
"""

import sqlite3

import pytest

from switchboard.core.migrations import MIGRATIONS, SchemaTooNew, migrate
from switchboard.core.store import SCHEMA, connect

NOW = "2026-10-05T09:00:00+00:00"

# Spec §11, column by column (order as declared).
NEW_TABLES = {
    "run_heartbeats": [
        "run_id", "last_output_at", "last_tool_at", "last_git_change_at",
        "git_fingerprint", "git_probe", "open_tools_json", "recent_tools_json",
        "agent_seconds_since_git", "pid", "cpu_seconds", "cpu_changed_at",
        "probe_error", "updated_at",
    ],
    "stalls": [
        "id", "run_id", "task_id", "workflow_id", "step_id", "lineage", "seq",
        "cause", "underlying", "detail", "recommended", "evidence_json",
        "session_id", "outcome", "restart_step_id", "question_id", "created_at",
    ],
    "run_usage": [
        "id", "run_id", "task_id", "runtime", "account", "segment", "seq",
        "input_tokens", "output_tokens", "cache_read_tokens",
        "cache_write_tokens", "reasoning_tokens", "cost_usd", "cost_source",
        "raw_json", "recorded_at",
    ],
    "task_budgets": [
        "task_id", "agent_seconds", "tokens", "cost_usd", "cost_complete",
        "cap_question_id", "updated_at",
    ],
    "budget_extensions": [
        "id", "task_id", "kind", "amount", "question_id", "by", "created_at",
    ],
    "hook_runs": [
        "id", "task_id", "workflow_id", "step_id", "run_id", "hook", "phase",
        "fatal", "outcome", "exit_code", "duration_ms", "output_tail",
        "started_at", "finished_at",
    ],
    "hook_allows": [
        "id", "task_id", "fingerprint", "hooks_json", "question_id",
        "allowed_by", "created_at",
    ],
}  # fmt: skip
NEW_INDEXES = {
    "stalls_lineage_seq": ("stalls", True),
    "stalls_task": ("stalls", False),
    "run_usage_seq": ("run_usage", True),
    "run_usage_task": ("run_usage", False),
    "hook_runs_task": ("hook_runs", False),
}
OLD_TABLES = (
    "tasks",
    "runs",
    "workflows",
    "workflow_steps",
    "mcp_pins",
    "repo_guards",
)


def m4r_version() -> int:
    for version, statements in MIGRATIONS:
        if any("CREATE TABLE run_heartbeats" in s for s in statements):
            return version
    raise AssertionError("no M4R migration")


def _upto(n: int):
    return [m for m in MIGRATIONS if m[0] <= n]


def _raw(path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _dump(conn, table):
    return [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def _objects(conn) -> dict[str, str | None]:
    return {
        r["name"]: r["sql"]
        for r in conn.execute("SELECT name, sql FROM sqlite_master ORDER BY name")
    }


def _v8_db(path):
    conn = _raw(path)
    conn.executescript(SCHEMA)
    assert migrate(conn, _upto(8)) == 8  # M4S's build
    conn.execute(
        "INSERT INTO tasks (id, title, body, repo, status, phase, default_runtime,"
        " created_at, mode, workflow) VALUES ('t_1', 'old', 'b', 'app', 'running',"
        " 'none', 'claude', ?, 'deliver', 'deliver')",
        (NOW,),
    )
    conn.execute(
        "INSERT INTO workflows (id, task_id, kind, version, status, personas_json,"
        " cycle_cap, branch, base_ref, repo_slug, start_sha, created_at,"
        " updated_at) VALUES ('wf_1', 't_1', 'deliver', 1, 'active', '{}', 5,"
        " 'sb/t_1', 'main', 'octo/app', 'abc', ?, ?)",
        (NOW, NOW),
    )
    conn.execute(
        "INSERT INTO workflow_steps (id, workflow_id, seq, kind, purpose, state,"
        " input_json, created_at) VALUES ('st_1', 'wf_1', 1, 'build', 'initial',"
        " 'running', '{\"x\": 1}', ?)",
        (NOW,),
    )
    conn.execute(
        "INSERT INTO runs (id, task_id, runtime, role, account, worktree, branch,"
        " session_id, status, last_activity_at, created_at, step_id) VALUES"
        " ('r_1', 't_1', 'claude', 'builder', 'claude-a', '/w/app/t_1',"
        " 'sb/t_1', 'sess-1', 'running', ?, ?, 'st_1')",
        (NOW, NOW),
    )
    conn.execute(
        "INSERT INTO mcp_pins (id, repo, runtime, name, definition_sha256,"
        " definition_json, pinned_by, pinned_at) VALUES ('p1', 'app', 'claude',"
        " 'docs', 'h', '{}', 'operator', ?)",
        (NOW,),
    )
    conn.execute(
        "INSERT INTO repo_guards (repo, git_config_sha256, recorded_at,"
        " recorded_by) VALUES ('app', 'h', ?, 'repo_add')",
        (NOW,),
    )
    return conn


def test_version_8_database_with_m4s_rows_migrates_to_9_intact(tmp_path):
    # (4) pinned to this build's migrations (up to 9) on a raw connection, as
    # M4L, M4b and M4S did for their predecessors.
    m9 = _upto(9)
    # M5 Task 2 (deliberate): migration 10 exists now, so M4R is 9 but not last.
    # yolo mode (deliberate): migration 11 exists; repolish Task 18 adds 12.
    assert m4r_version() == 9 and MIGRATIONS[-1][0] >= 11 and m9[-1][0] == 9
    # end M5 Task 2
    path = tmp_path / "s.db"
    old = _v8_db(path)
    rows = {t: _dump(old, t) for t in OLD_TABLES}
    objects = _objects(old)
    old.close()
    # (1)
    conn = _raw(path)
    assert migrate(conn, m9) == 9
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 9
    assert {t: _dump(conn, t) for t in OLD_TABLES} == rows
    after = _objects(conn)
    assert {k: after[k] for k in objects} == objects  # nothing old changed
    added = {k for k in set(after) - set(objects) if not k.startswith("sqlite_")}
    assert added == set(NEW_TABLES) | set(NEW_INDEXES)  # (TEXT keys' autoindexes)
    for table in NEW_TABLES:
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    # (3) a second process that already migrated: no-op, nothing changes
    assert migrate(conn, m9) == 9
    assert _objects(conn) == after
    conn.close()
    again = connect(path)  # the daemon's own open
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
    # 042 Task 2 (deliberate): migration 41 appends runs.code_graph (NULL: not
    # offered), so Spend can compare tokens per build (spec 042 G10).
    assert all(r[-1] is None for r in got["runs"])
    got["runs"] = [r[:-1] for r in got["runs"]]
    # end 042 Task 2
    assert got == rows
    # end M5 Task 2


def test_fresh_database_has_every_table_column_and_index_of_spec_11(tmp_path):
    # (2)
    conn = connect(tmp_path / "s.db")
    # M5 Task 2 (deliberate): the latest build is 10 now.
    # repolish Task 18 (deliberate): migration 12 (messages.kind) is the latest.
    assert conn.execute("PRAGMA user_version").fetchone()[0] == MIGRATIONS[-1][0]
    # end repolish Task 18
    # end M5 Task 2
    for table, columns in NEW_TABLES.items():
        got = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]
        assert got == columns, table
    for index, (table, unique) in NEW_INDEXES.items():
        listed = {
            r["name"]: bool(r["unique"])
            for r in conn.execute(f"PRAGMA index_list({table})")
        }
        assert listed.get(index) is unique, index

    def cols(index: str) -> list[str]:
        return [r["name"] for r in conn.execute(f"PRAGMA index_info({index})")]

    assert cols("stalls_lineage_seq") == ["lineage", "seq"]
    assert cols("stalls_task") == ["task_id"]
    assert cols("run_usage_seq") == ["run_id", "segment", "seq"]
    assert cols("run_usage_task") == ["task_id"]
    assert cols("hook_runs_task") == ["task_id"]


def test_an_m4s_build_refuses_a_version_9_database(tmp_path):
    # (3)
    # M5 Task 2 (deliberate): `connect` migrates to 10 now, so the version-9
    # database is built on a raw connection with this build's migrations up to 9.
    conn = _raw(tmp_path / "s.db")
    conn.executescript(SCHEMA)
    assert migrate(conn, _upto(9)) == 9
    # end M5 Task 2
    with pytest.raises(SchemaTooNew, match="version 9"):
        migrate(conn, _upto(8))


def test_this_build_refuses_a_version_11_database(tmp_path):
    # (3) M5 Task 2 (deliberate): this build is 10 now; a future build is 11.
    path = tmp_path / "s.db"
    # repolish Task 18 (deliberate): this build is 12 now; a future build is 13.
    future = MIGRATIONS[-1][0] + 1
    connect(path).execute(f"PRAGMA user_version = {future}")
    with pytest.raises(SchemaTooNew, match=f"version {future}"):
        connect(path)


@pytest.fixture
def db(tmp_path):
    conn = connect(tmp_path / "s.db")
    conn.execute(
        "INSERT INTO tasks (id, title, body, repo, status, phase, default_runtime,"
        " created_at) VALUES ('t_1', 'T', '', 'app', 'active', 'none', 'claude', ?)",
        (NOW,),
    )
    conn.execute(
        "INSERT INTO runs (id, task_id, runtime, role, status, last_activity_at,"
        " created_at) VALUES ('r_1', 't_1', 'claude', 'builder', 'running', ?, ?)",
        (NOW, NOW),
    )
    return conn


def test_defaults_readers_rely_on(db):
    # (5)
    db.execute(
        "INSERT INTO run_heartbeats (run_id, updated_at) VALUES ('r_1', ?)", (NOW,)
    )
    hb = db.execute("SELECT * FROM run_heartbeats").fetchone()
    assert (hb["open_tools_json"], hb["recent_tools_json"]) == ("[]", "[]")
    assert hb["agent_seconds_since_git"] == 0
    assert (hb["pid"], hb["git_probe"], hb["probe_error"]) == (None, None, None)
    db.execute(
        "INSERT INTO task_budgets (task_id, updated_at) VALUES ('t_1', ?)", (NOW,)
    )
    b = db.execute("SELECT * FROM task_budgets").fetchone()
    assert (b["agent_seconds"], b["tokens"], b["cost_usd"]) == (0, 0, 0)
    assert b["cost_complete"] == 1 and b["cap_question_id"] is None
    with pytest.raises(sqlite3.IntegrityError):  # updated_at NOT NULL
        db.execute("INSERT INTO run_heartbeats (run_id) VALUES ('r_1')")


STALL = (
    "INSERT INTO stalls (id, run_id, task_id, lineage, seq, cause, detail,"
    " recommended, evidence_json, outcome, created_at)"
    " VALUES (?, ?, ?, 'st_1', ?, 'silent', 'd', 'restart', '{}', 'restarted', ?)"
)
USAGE = (
    "INSERT INTO run_usage (id, run_id, task_id, runtime, segment, seq,"
    " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,"
    " reasoning_tokens, cost_source, raw_json, recorded_at)"
    " VALUES (?, ?, ?, 'claude', 'r_1:ab12cd34', ?, 1, 2, 3, 4, 0, 'reported',"
    " '{}', ?)"
)


def test_uniqueness_the_policy_counts_on(db):
    # (6)
    db.execute(STALL, ("s1", "r_1", "t_1", 1, NOW))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(STALL, ("s2", "r_1", "t_1", 1, NOW))
    db.execute(STALL, ("s2", "r_1", "t_1", 2, NOW))
    db.execute(USAGE, ("u1", "r_1", "t_1", 1, NOW))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(USAGE, ("u2", "r_1", "t_1", 1, NOW))
    db.execute(USAGE, ("u2", "r_1", "t_1", 2, NOW))
    db.execute(
        "INSERT INTO run_heartbeats (run_id, updated_at) VALUES ('r_1', ?)", (NOW,)
    )
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO run_heartbeats (run_id, updated_at) VALUES ('r_1', ?)",
            (NOW,),
        )
    db.execute(
        "INSERT INTO task_budgets (task_id, updated_at) VALUES ('t_1', ?)", (NOW,)
    )
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO task_budgets (task_id, updated_at) VALUES ('t_1', ?)",
            (NOW,),
        )


@pytest.mark.parametrize(
    "sql, args",
    [
        (STALL, ("s1", "r_missing", "t_1", 1, NOW)),
        (STALL, ("s1", "r_1", "t_missing", 1, NOW)),
        (USAGE, ("u1", "r_missing", "t_1", 1, NOW)),
        (USAGE, ("u1", "r_1", "t_missing", 1, NOW)),
        (
            "INSERT INTO run_heartbeats (run_id, updated_at) VALUES (?, ?)",
            ("r_missing", NOW),
        ),
        (
            "INSERT INTO task_budgets (task_id, updated_at) VALUES (?, ?)",
            ("t_missing", NOW),
        ),
        (
            "INSERT INTO budget_extensions (id, task_id, kind, amount, by,"
            " created_at) VALUES ('e1', ?, 'tokens', 10, 'operator', ?)",
            ("t_missing", NOW),
        ),
        (
            "INSERT INTO hook_allows (id, task_id, fingerprint, hooks_json,"
            " allowed_by, created_at) VALUES ('a1', ?, 'f', '[]', 'operator', ?)",
            ("t_missing", NOW),
        ),
    ],
    ids=[
        "stall-run",
        "stall-task",
        "usage-run",
        "usage-task",
        "heartbeat-run",
        "budget-task",
        "extension-task",
        "allow-task",
    ],
)
def test_rows_must_name_real_runs_and_tasks(db, sql, args):
    # (7)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(sql, args)


def test_an_event_hook_run_needs_no_task(db):
    # (7) an event hook may fire with no task (a hook_runs row says so);
    # a task it names must exist.
    sql = (
        "INSERT INTO hook_runs (id, task_id, hook, phase, fatal, outcome,"
        " started_at) VALUES (?, ?, 'slack', 'event:slack', 0, 'ok', ?)"
    )
    db.execute(sql, ("h1", None, NOW))
    db.execute(sql, ("h2", "t_1", NOW))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(sql, ("h3", "t_missing", NOW))
