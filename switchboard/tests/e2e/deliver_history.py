"""031 Task 14: a pre-upgrade database holding Deliver workflows (history).

Deliver is gone, so no code path writes a `deliver` workflow any more; a
database from before the upgrade still holds them. `history_db` builds one
at schema version 26 (the last before Task 14's migration 27) and
`seed_delivery` writes one Deliver workflow there with the rows its state
had: the task, the workflow, its steps, a run (a running step), a pending
plan approval with its open interrupt, a draft, or a delivered one with its
plan output. Raw SQL on the version-26 tables only: nothing of today's
writers, which would refuse a Deliver task.

Ways it could make a scenario lie, written down before the code:
1. a row a real Deliver never wrote (a run with no step, an interrupt with
   no question): each state writes what M4's engine wrote for it;
2. the database is not at version 26, so migration 27 never runs on it;
3. the worktree is not a real git worktree on `sb/<task>`, so "left alone"
   is not checked against anything.
"""

import json
import sqlite3
from pathlib import Path
from typing import Any

from switchboard.core import migrations
from switchboard.core.migrations import migrate, schema_version
from switchboard.core.store import SCHEMA

AT = "2026-10-01T09:00:00+00:00"
PLAN_TEXT = "# Plan\n\n1. Add the login redirect fix.\n"


def history_db(path: Path) -> sqlite3.Connection:
    """A database at schema version 26 (closed by the caller)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= 26])
    assert schema_version(conn) == 26
    return conn


def _insert(conn: sqlite3.Connection, table: str, **row: Any) -> None:
    cols = ", ".join(row)
    marks = ", ".join("?" * len(row))
    conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(row.values()))


def _event(conn: sqlite3.Connection, subject: str, sid: str, kind: str, **data):
    _insert(conn, "events", at=AT, subject_type=subject, subject_id=sid, kind=kind,
            data_json=json.dumps(data, sort_keys=True))  # fmt: skip


def seed_delivery(
    conn: sqlite3.Connection,
    n: int,
    state: str,
    *,
    repo: str = "app",
    slug: str = "octo/app",
    worktree: Path | None = None,
) -> dict[str, str | None]:
    """Deliver workflow number `n` in `state`: `running` (active, its build
    step's run running), `plan_gate` (waiting on the plan approval, with
    its open interrupt), `draft` or `delivered`. The ids written."""
    task_id, wf_id = f"t_hist{n:08x}", f"wf_hist{n:06x}"
    branch = f"sb/{task_id}"
    task_status = {"draft": "draft", "delivered": "done"}.get(state, "active")
    wf_status = {
        "running": "active",
        "plan_gate": "waiting_operator",
        "draft": "draft",
        "delivered": "delivered",
    }[state]
    _insert(conn, "tasks", id=task_id, title=f"Old delivery {n}", body="brief",
            repo=repo, status=task_status, phase="brainstorm",
            default_runtime="claude", created_at=AT, mode="deliver",
            workflow="deliver", worktree=str(worktree) if worktree else None,
            branch=branch if worktree else None)  # fmt: skip
    _event(conn, "task", task_id, "task.created", title=f"Old delivery {n}",
           workflow="deliver", mode="deliver", queued=False, persona_id=None)
    _insert(conn, "workflows", id=wf_id, task_id=task_id, kind="deliver", version=1,
            status=wf_status, personas_json="{}", cycle_cap=5, branch=branch,
            base_ref="main", repo_slug=slug, created_at=AT, updated_at=AT,
            start_sha=None if state == "draft" else "0" * 40,
            admitted_at=None if state == "draft" else AT,
            admitted_by=None if state == "draft" else "operator",
            admitted_via=None if state == "draft" else "api")  # fmt: skip
    _event(conn, "workflow", wf_id, "workflow.created", task_id=task_id)
    out: dict[str, str | None] = {
        "task_id": task_id, "wf_id": wf_id, "branch": branch,
        "run_id": None, "question_id": None, "item_id": None, "step_id": None,
    }  # fmt: skip
    if state == "draft":
        return out
    plan_step = f"st_hist{n:04x}p"
    _insert(conn, "workflow_steps", id=plan_step, workflow_id=wf_id, seq=1,
            kind="plan", state="succeeded", created_at=AT, started_at=AT,
            finished_at=AT)  # fmt: skip
    _insert(conn, "step_outputs", id=f"so_hist{n:04x}", step_id=plan_step,
            kind="plan", schema="switchboard.plan/1", author="agent",
            status="accepted", version=1, body_json=json.dumps({"criteria": []}),
            text=PLAN_TEXT, sha256="1" * 64, created_at=AT)  # fmt: skip
    if state == "plan_gate":
        gate = f"st_hist{n:04x}g"
        qid = f"q_hist{n:08x}"
        item = f"at_hist{n:08x}"
        _insert(conn, "workflow_steps", id=gate, workflow_id=wf_id, seq=2,
                kind="plan_gate", state="running", created_at=AT,
                started_at=AT)  # fmt: skip
        _insert(conn, "workflow_questions", id=qid, workflow_id=wf_id,
                step_id=gate, kind="approval", status="pending", created_at=AT,
                body_json=json.dumps({"gate": "plan", "plan_output_id":
                                      f"so_hist{n:04x}"}))  # fmt: skip
        _insert(conn, "attention_items", id=item, task_id=task_id,
                event_kind="deliver.plan_approval", key=f"question:{qid}",
                decision="interrupt", blocking=1, created_at=AT)  # fmt: skip
        out.update(question_id=qid, item_id=item, step_id=gate)
        return out
    if state == "running":
        build, run = f"st_hist{n:04x}b", f"r_hist{n:08x}"
        _insert(conn, "runs", id=run, task_id=task_id, runtime="claude",
                role="build", status="running", last_activity_at=AT,
                created_at=AT, step_id=build,
                worktree=str(worktree) if worktree else None,
                branch=branch if worktree else None)  # fmt: skip
        _insert(conn, "workflow_steps", id=build, workflow_id=wf_id, seq=2,
                kind="build", state="running", run_id=run, created_at=AT,
                started_at=AT)  # fmt: skip
        out.update(run_id=run, step_id=build)
        return out
    # delivered: its publish step succeeded
    _insert(conn, "workflow_steps", id=f"st_hist{n:04x}x", workflow_id=wf_id,
            seq=2, kind="publish", state="succeeded", created_at=AT,
            started_at=AT, finished_at=AT)  # fmt: skip
    return out


def link_issue(conn: sqlite3.Connection, ids: dict, source: str) -> None:
    """The seeded delivery `ids` (a `running` one) came from an issue
    (`source`: "linear" or "github") and had its plan approved: the plan
    comment reached the issue (a succeeded `plan_approved` op), as M4L's and
    P2b's outboxes left it."""
    task_id, wf_id = ids["task_id"], ids["wf_id"]
    plan = "so_hist" + str(wf_id)[-4:]
    conn.execute("UPDATE workflows SET approved_plan_id = ? WHERE id = ?",
                 (plan, wf_id))  # fmt: skip
    if source == "linear":
        _insert(conn, "linear_issues", issue_id="lin-hist-1", identifier="ENG-1",
                url="https://linear.app/acme/issue/ENG-1", title="Old issue",
                team_key="ENG", state_type="started", state_name="In Progress",
                assigned_to_me=1, labelled=1, intake="admitted", task_id=task_id,
                linear_updated_at=AT, first_seen_at=AT, updated_at=AT)  # fmt: skip
        _insert(conn, "linear_ops", issue_id="lin-hist-1", task_id=task_id,
                kind="comment", milestone="plan_approved",
                op_key="comment:lin-hist-1:plan_approved", state="succeeded",
                request_json="{}", created_at=AT, updated_at=AT)  # fmt: skip
        return
    _insert(conn, "gh_issues", node_id="I_hist1", repo="app", slug="octo/app",
            number=7, url="https://github.com/octo/app/issues/7", title="Old issue",
            state="OPEN", assigned_to_operator=1, labelled=1, intake="admitted",
            task_id=task_id, gh_updated_at=AT, first_seen_at=AT,
            updated_at=AT)  # fmt: skip
    _insert(conn, "gh_issue_ops", node_id="I_hist1", task_id=task_id,
            kind="comment", milestone="plan_approved",
            op_key="I_hist1:plan_approved", state="succeeded", request_json="{}",
            created_at=AT, updated_at=AT)  # fmt: skip
