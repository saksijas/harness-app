"""M4b Task 1: migration 6 (stack reviews), StackReviewSettings, the M4
constants and keyword arguments M4b needs, and `workflow/stack/types.py`.

Failure modes pinned here (written before the code, AGENTS.md):
1. a version-5 database holding M4 rows (a delivery task, its workflow, a
   step, an output, a held reservation) and an M4L row loses or changes a
   row when it migrates, the new tables start non-empty, or a second run is
   not a no-op; an M4L build (versions up to 5) does not refuse the new
   database;
2. the unique indexes let in a second snapshot with the same
   `(review_id, seq)`, a second snapshot for one task or one workflow, a
   second PR row with the same number in one snapshot, or a second finding
   with the same `ref`; a finding names a step or output that does not exist;
3. `create_workflow_tx` without `kind` stops writing `deliver`;
   `kind="review_stack"` is not written; `kind="nonsense"` (or `manual`, which
   no workflow row may carry) writes something before its ValueError;
4. `admit_tx` without `first_step` inserts anything but `plan` with `{}`
   input (an M4 delivery changes); with `first_step="review_pr"` the step's
   kind or input differ; a `first_step` outside
   `("plan", "stack_gate", "review_pr")` (e.g. `publish`) writes the
   admission before its ValueError;
5. `records.TERMINAL` lacks `completed`, or M4's `decide` treats
   `delivered`/`manual`/`cancelled` differently (test_engine_decide.py stays
   green); `completed` is refused by `set_status_tx`;
6. config: `stack_review: {max_prs: 0}`, `{max_prs: 21}`, an unknown key
   load instead of being refused with the field named; a config without
   `stack_review` does not load with the defaults;
7. a typo in a refusal kind reaches production (`StackRefused("nonsense")`
   must be an AssertionError); `str()` is not "<reason>; fix: <fix>";
   `to_detail()` drops the suggestion or returns it as a tuple.
"""

import sqlite3

import pytest
from pydantic import ValidationError

from switchboard.config import Settings, StackReviewSettings
from switchboard.core.migrations import MIGRATIONS, SchemaTooNew, migrate
from switchboard.core.models import WORKFLOW_KINDS
from switchboard.core.service import Core
from switchboard.core.store import SCHEMA, connect
from switchboard.workflow import records, transitions
from switchboard.workflow.stack.types import (
    CONFLICT_KINDS,
    REFUSAL_KINDS,
    StackRefused,
)
from tests.workflow_fixtures import make_task

NOW = "2026-10-05T09:00:00+00:00"


def stack_version() -> int:
    for version, statements in MIGRATIONS:
        if any("CREATE TABLE stack_reviews" in s for s in statements):
            return version
    raise AssertionError("no M4b migration")


def _v5_db(path):
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    assert migrate(conn, [m for m in MIGRATIONS if m[0] <= 5]) == 5  # M4L's build
    conn.execute(
        "INSERT INTO tasks (id, title, body, repo, status, phase, default_runtime,"
        " created_at, mode, workflow) VALUES ('t_m4', 'old', 'b', 'app', 'running',"
        " 'none', 'claude', ?, 'deliver', 'deliver')",
        (NOW,),
    )
    conn.execute(
        "INSERT INTO workflows (id, task_id, kind, version, status, personas_json,"
        " cycle_cap, branch, base_ref, repo_slug, created_at, updated_at)"
        " VALUES ('wf_m4', 't_m4', 'deliver', 1, 'active', '{}', 5, 'sb/t_m4',"
        " 'main', 'octo/app', ?, ?)",
        (NOW, NOW),
    )
    conn.execute(
        "INSERT INTO workflow_steps (id, workflow_id, seq, kind, state, created_at)"
        " VALUES ('st_1', 'wf_m4', 1, 'plan', 'succeeded', ?)",
        (NOW,),
    )
    conn.execute(
        "INSERT INTO step_outputs (id, step_id, kind, schema, author, status,"
        " sha256, created_at) VALUES ('so_1', 'st_1', 'plan', 'switchboard.plan/1',"
        " 'agent', 'accepted', 'x', ?)",
        (NOW,),
    )
    conn.execute(
        "INSERT INTO reservations (id, task_id, holder, claimed_at)"
        " VALUES ('res_1', 't_m4', 'run', ?)",
        (NOW,),
    )
    conn.execute(
        "INSERT INTO linear_issues (issue_id, identifier, url, title, team_key,"
        " state_type, state_name, assigned_to_me, labelled, intake, task_id,"
        " linear_updated_at, first_seen_at, updated_at) VALUES"
        " ('u1', 'ENG-1', 'https://linear.app/a/issue/ENG-1', 't', 'ENG',"
        " 'unstarted', 'Todo', 1, 1, 'admitted', 't_m4', 'n', 'n', 'n')"
    )
    return conn


OLD_TABLES = (
    "tasks",
    "workflows",
    "workflow_steps",
    "step_outputs",
    "reservations",
    "linear_issues",
)
NEW_TABLES = (
    "stack_reviews",
    "stack_snapshots",
    "stack_snapshot_prs",
    "stack_findings",
)


def _dump(conn, table):
    return [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def test_stack_migration_is_version_6_last_and_additive(tmp_path):
    # M4b final fix C1 (deliberate): migration 7 (stack_snapshots.
    # trusted_base_sha) now follows 6, so the build migrates to 7.
    # M4S Task 4 (deliberate): migration 8 (mcp_pins, repo_guards) follows
    # 7, so this pins M4b's final build (versions up to 7) on a raw
    # connection, as M4L and M4b did for their predecessors; M4S's own
    # last-and-additive check is test_migration_8.py. `again` is the latest.
    m7 = [m for m in MIGRATIONS if m[0] <= 7]
    assert stack_version() == 6 and m7[-1][0] == 7
    path = tmp_path / "s.db"
    old = _v5_db(path)
    before = {t: _dump(old, t) for t in OLD_TABLES}
    old.close()
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    assert migrate(conn, m7) == 7  # this build migrates to 7
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
    assert {t: _dump(conn, t) for t in OLD_TABLES} == before
    for table in NEW_TABLES:
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    assert migrate(conn, m7) == 7  # a second run (another process): no-op
    conn.close()
    # end M4S Task 4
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
    # Pair Task 1 (deliberate): migration 20 appends tasks.acknowledged_at
    # (NULL on an older row).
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


def test_migration_7_adds_a_null_trusted_base_to_old_snapshots(tmp_path):
    """M4b final fix C1. Failure modes: a version-6 snapshot row is lost or
    changed; its new column is anything but NULL (so its checklist would be
    read at an unknown SHA); the record reader fails on the old row."""
    from switchboard.workflow.stack import records as srec

    path = tmp_path / "s.db"
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    assert migrate(conn, [m for m in MIGRATIONS if m[0] <= 6]) == 6
    _base_rows(conn)
    conn.execute(SNAP, ("ss_1", 1, "t_1", "wf_1"))
    before = _dump(conn, "stack_snapshots")
    conn.close()
    # M4S Task 4 (deliberate): pinned to M4b's final build (up to 7), as above.
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    assert migrate(conn, [m for m in MIGRATIONS if m[0] <= 7]) == 7
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
    # end M4S Task 4
    after = _dump(conn, "stack_snapshots")
    assert [r[:-1] for r in after] == before and after[0][-1] is None
    row = conn.execute("SELECT * FROM stack_snapshots").fetchone()
    assert srec.snapshot_row(row).trusted_base_sha is None


def test_an_m4l_build_refuses_a_version_6_database(tmp_path):
    # (the database is at 7 now; an M4L build still refuses it)
    conn = connect(tmp_path / "s.db")
    with pytest.raises(SchemaTooNew):
        migrate(conn, [m for m in MIGRATIONS if m[0] <= 5])


# --- unique indexes -----------------------------------------------------------


def _base_rows(conn):
    for t in ("t_1", "t_2"):
        conn.execute(
            "INSERT INTO tasks (id, title, body, repo, status, phase,"
            " default_runtime, created_at, workflow) VALUES"
            " (?, 'x', '', 'app', 'draft', 'none', 'claude', 'n', 'review_stack')",
            (t,),
        )
    for wf, t in (("wf_1", "t_1"), ("wf_2", "t_2")):
        conn.execute(
            "INSERT INTO workflows (id, task_id, kind, version, status,"
            " personas_json, cycle_cap, branch, base_ref, repo_slug, created_at,"
            " updated_at) VALUES (?, ?, 'review_stack', 1, 'draft', '{}', 0, '',"
            " '', 'octo/app', 'n', 'n')",
            (wf, t),
        )
    conn.execute(
        "INSERT INTO workflow_steps (id, workflow_id, seq, kind, state, created_at)"
        " VALUES ('st_1', 'wf_1', 1, 'review_pr', 'succeeded', 'n')"
    )
    conn.execute(
        "INSERT INTO step_outputs (id, step_id, kind, schema, author, status,"
        " sha256, created_at) VALUES ('so_1', 'st_1', 'stack_verdict',"
        " 'switchboard.stack_verdict/1', 'agent', 'accepted', 'x', 'n')"
    )
    conn.execute(
        "INSERT INTO stack_reviews (id, repo, repo_slug, prs_json, personas_json,"
        " created_by, created_via, created_at, updated_at) VALUES"
        " ('sr_1', 'app', 'octo/app', '[]', '{}', 'operator', 'api', 'n', 'n')"
    )


SNAP = (
    "INSERT INTO stack_snapshots (id, review_id, seq, task_id, workflow_id,"
    " digest, base_ref, base_sha, combined_base_sha, top_head_sha, taken_at)"
    " VALUES (?, 'sr_1', ?, ?, ?, 'd', 'main', 'b', 'c', 'h', 'n')"
)
PR = (
    "INSERT INTO stack_snapshot_prs (snapshot_id, position, number, url, title,"
    " author, state, is_draft, is_cross_repo, base_ref, base_sha, head_ref,"
    " head_sha, diff_base_sha, commits_json, commits_total, files_json,"
    " files_total, insertions, deletions) VALUES ('ss_1', ?, ?, 'u', 't', 'a',"
    " 'OPEN', 0, 0, 'main', 'b', 'f', 'h', 'd', '[]', 0, '[]', 0, 0, 0)"
)
FINDING = (
    "INSERT INTO stack_findings (id, snapshot_id, step_id, output_id, ref, kind,"
    " scope, reviewed_sha, summary_plain, body_json, created_at) VALUES"
    " (?, 'ss_1', ?, ?, ?, 'packet', 'pr', 'h', 's', '{}', 'n')"
)


def test_stack_unique_indexes(tmp_path):
    conn = connect(tmp_path / "s.db")
    _base_rows(conn)
    conn.execute(SNAP, ("ss_1", 1, "t_1", "wf_1"))
    with pytest.raises(sqlite3.IntegrityError):  # (review_id, seq) twice
        conn.execute(SNAP, ("ss_2", 1, "t_2", "wf_2"))
    with pytest.raises(sqlite3.IntegrityError):  # a second snapshot on one task
        conn.execute(SNAP, ("ss_2", 2, "t_1", "wf_2"))
    with pytest.raises(sqlite3.IntegrityError):  # ... or one workflow
        conn.execute(SNAP, ("ss_2", 2, "t_2", "wf_1"))
    conn.execute(SNAP, ("ss_2", 2, "t_2", "wf_2"))  # a rerun: new seq, task, wf
    conn.execute(PR, (1, 11))
    with pytest.raises(sqlite3.IntegrityError):  # same PR number in one snapshot
        conn.execute(PR, (2, 11))
    with pytest.raises(sqlite3.IntegrityError):  # same position twice
        conn.execute(PR, (1, 12))
    conn.execute(FINDING, ("sf_1", "st_1", "so_1", "F1"))
    with pytest.raises(sqlite3.IntegrityError):  # same ref twice
        conn.execute(FINDING, ("sf_2", "st_1", "so_1", "F1"))
    with pytest.raises(sqlite3.IntegrityError):  # no such step
        conn.execute(FINDING, ("sf_3", "st_9", "so_1", "F3"))
    with pytest.raises(sqlite3.IntegrityError):  # no such output
        conn.execute(FINDING, ("sf_4", "st_1", "so_9", "F4"))
    snap = conn.execute("SELECT * FROM stack_snapshots WHERE id = 'ss_1'").fetchone()
    assert (snap["freshness"], snap["freshness_json"]) == ("current", "[]")
    assert snap["agent_config_paths_json"] == "[]" and snap["superseded_by"] is None
    pr = conn.execute("SELECT * FROM stack_snapshot_prs").fetchone()
    assert (pr["agent_config_paths_json"], pr["body_excerpt"]) == ("[]", "")


# --- create_workflow(kind=) and admit(first_step=, first_input=) ---------------


def _events(core, wf_id):
    return core.conn.execute(
        "SELECT COUNT(*) FROM events WHERE subject_id = ?", (wf_id,)
    ).fetchone()[0]


def _wf(core, **over):
    args = dict(
        task_id=make_task(core),
        personas={"plan": "p"},
        cycle_cap=5,
        branch="sb/t",
        base_ref="main",
        repo_slug="octo/app",
    )
    return transitions.create_workflow(core, **{**args, **over})


def test_create_workflow_kind(tmp_path):
    core = Core(connect(tmp_path / "db.sqlite"))
    # Pair Task 1
    # 031 Task 1: design B appends `composed`
    # 031 Task 14: Pair is retired; `deliver` rows are history (written raw)
    assert WORKFLOW_KINDS == ("manual", "deliver", "review_stack", "composed")
    # end 031 Task 1
    assert records.get_workflow(core, _wf(core)).kind == "deliver"
    wf2 = _wf(core, personas={"pr": "p"}, cycle_cap=0, branch="", base_ref="",
              kind="review_stack")  # fmt: skip
    assert records.get_workflow(core, wf2).kind == "review_stack"
    count = core.conn.execute("SELECT COUNT(*) FROM workflows").fetchone()[0]
    for bad in ("nonsense", "manual"):
        task_id = make_task(core)
        with pytest.raises(ValueError):
            _wf(core, task_id=task_id, kind=bad)
        assert records.workflow_for_task(core, task_id) is None
    assert core.conn.execute("SELECT COUNT(*) FROM workflows").fetchone()[0] == count


def test_admit_first_step_default_and_stack(tmp_path):
    core = Core(connect(tmp_path / "db.sqlite"))
    wf = _wf(core)
    first = transitions.admit(
        core, wf, by="operator", via="api", start_sha="a" * 40, message_id=None
    )
    step = records.get_step(core, first)
    assert (step.kind, step.input, step.seq, step.purpose) == ("plan", {}, 1, "initial")
    wf2 = _wf(core, personas={"pr": "p"}, kind="review_stack")
    s = transitions.admit(
        core, wf2, by="operator", via="api", start_sha="b" * 40, message_id=None,
        first_step="review_pr", first_input={"position": 1},
    )  # fmt: skip
    got = records.get_step(core, s)
    assert (got.kind, got.input) == ("review_pr", {"position": 1})
    assert records.get_workflow(core, wf2).status == "active"
    wf3 = _wf(core, personas={"pr": "p"}, kind="review_stack")
    gate = transitions.admit(
        core, wf3, by="operator", via="api", start_sha="c" * 40, message_id=None,
        first_step="stack_gate",
    )  # fmt: skip
    assert records.get_step(core, gate).kind == "stack_gate"
    for bad in ("publish", "review_combined", "nonsense"):
        wf_bad = _wf(core, kind="review_stack")
        events = _events(core, wf_bad)
        with pytest.raises(ValueError):
            transitions.admit(
                core, wf_bad, by="operator", via="api", start_sha="d" * 40,
                message_id=None, first_step=bad,
            )  # fmt: skip
        assert records.get_workflow(core, wf_bad).status == "draft"
        assert records.steps_of(core, wf_bad) == []
        assert _events(core, wf_bad) == events


def test_constants_and_completed_status(tmp_path):
    assert "completed" in records.TERMINAL and "completed" in records.WORKFLOW_STATUSES
    assert records.TERMINAL[:3] == ("delivered", "manual", "cancelled")
    assert {"review_pr", "review_combined"} <= set(records.AGENT_KINDS)
    assert {"stack_gate", "review_pr", "review_combined"} <= set(records.STEP_KINDS)
    assert records.GATE_KINDS == ("plan_gate", "stack_gate")
    assert records.REVIEW_KINDS == ("review", "review_pr", "review_combined")
    assert "stack_gate" not in records.AGENT_KINDS
    core = Core(connect(tmp_path / "db.sqlite"))
    wf = _wf(core, kind="review_stack")
    transitions.admit(
        core, wf, by="operator", via="api", start_sha="a" * 40, message_id=None,
        first_step="review_pr",
    )  # fmt: skip
    assert transitions.set_status(core, wf, "completed", expect=("active",), reason="r")
    assert records.get_workflow(core, wf).status == "completed"


# --- configuration ------------------------------------------------------------


def test_stack_settings_bounds():
    s = StackReviewSettings()
    assert (s.max_prs, s.freshness_cache_seconds, s.check_min_seconds) == (8, 60, 10)
    assert (s.snapshot_timeout_seconds, s.max_commits_per_pr) == (120, 250)
    assert (s.max_files_per_pr, s.max_body_excerpt) == (200, 8000)
    for bad, field in (
        ({"max_prs": 0}, "max_prs"),
        ({"max_prs": 21}, "max_prs"),
        ({"nope": 1}, "nope"),
        ({"freshness_cache_seconds": 5}, "freshness_cache_seconds"),
    ):
        with pytest.raises(ValidationError) as err:
            StackReviewSettings(**bad)
        assert field in str(err.value)


def test_settings_stack_review_default_and_refusal(tmp_path):
    base = dict(db_path=tmp_path / "db", worktree_root=tmp_path / "w",
                tailscale_login="me@x")  # fmt: skip
    assert Settings(**base).stack_review == StackReviewSettings()
    assert Settings(**base, stack_review={"max_prs": 3}).stack_review.max_prs == 3
    with pytest.raises(ValidationError) as err:
        Settings(**base, stack_review={"max_prs": 21})
    assert "stack_review" in str(err.value) and "max_prs" in str(err.value)


# --- types ---------------------------------------------------------------------


def test_refusal_shape():
    r = StackRefused(
        "wrong_order", "PR #12 is first", "bottom first", suggestion=(11, 12)
    )
    assert str(r) == "PR #12 is first; fix: bottom first"
    assert r.to_detail() == {
        "kind": "wrong_order",
        "reason": "PR #12 is first",
        "fix": "bottom first",
        "suggested_order": [11, 12],
    }
    plain = StackRefused("not_found", "no such review")
    assert (
        str(plain) == "no such review" and plain.to_detail()["suggested_order"] is None
    )
    assert set(CONFLICT_KINDS) <= set(REFUSAL_KINDS)
    assert {"bad_objects", "shallow_repo"} <= set(REFUSAL_KINDS)
    with pytest.raises(AssertionError):
        StackRefused("nonsense", "x")
