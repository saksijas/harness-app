"""Rows for the 033 unit tests: a migrated Core and the existing tables the
signals are derived from (findings, composed tasks, PR watches, review
conversations, operator questions)."""

import json
from datetime import UTC, datetime, timedelta

from switchboard.core.service import Core
from switchboard.core.store import connect, iso
from switchboard.improve import store

NOW = datetime(2026, 11, 13, 12, 0, tzinfo=UTC)  # a Friday


def make_core(tmp_path, now: datetime = NOW) -> Core:
    return Core(connect(tmp_path / "sb.sqlite"), clock=lambda: now)


def proposal(
    core: Core,
    kind: str = "ui",
    *,
    rating: int = 4,
    state: str = "new",
    at: datetime = NOW,
    n: int = 0,
) -> str:
    with core.tx():
        fid, _ = store.upsert_finding_tx(
            core.conn,
            source="scout",
            kind=kind,
            fingerprint=f"fp:{kind}:{n}:{at.isoformat()}:{state}",
            title=f"{kind} proposal {n}",
            summary="s",
            detail_md="d",
            evidence={"proposal": {"rating": rating}},
            now=at,
        )
        if state != "new":
            core.conn.execute(
                "UPDATE improve_findings SET state = ?, updated_at = ? WHERE id = ?",
                (state, iso(at), fid),
            )
    return fid


def composed(
    core: Core,
    *,
    finding: str | None = None,
    pr_state: str | None = "MERGED",
    rounds: int = 1,
    at: datetime = NOW,
    outcome: str | None = "pr",
    started_by: str = "operator",
) -> str:
    task = core.create_task("t", "app", body="goal")
    a = iso(at)
    with core.tx():
        core.conn.execute(
            "UPDATE tasks SET started_by = ?, created_at = ? WHERE id = ?",
            (started_by, a, task.id),
        )
        core.conn.execute(
            "INSERT INTO composed_tasks (task_id, goal, finished_outcome, updated_at)"
            " VALUES (?, 'g', ?, ?)",
            (task.id, outcome, a),
        )
        if pr_state is not None:
            core.conn.execute(
                "INSERT INTO pr_watches (id, url, slug, number, task_id, origin, state,"
                " pr_state, next_poll_at, deadline_at, created_at, updated_at)"
                " VALUES (?, 'u', 'o/r', 1, ?, 'delivery', 'stopped', ?, ?, ?, ?, ?)",
                (f"w_{task.id}", task.id, pr_state, a, a, a, a),
            )
            core.conn.execute(
                "INSERT INTO review_conversations (slug, number, task_id, rounds,"
                " ended, reviewer_runtime, review_tokens, pr_url, recorded_at)"
                " VALUES (?, 1, ?, ?, 'merged', 'claude', 0, 'u', ?)",
                (f"o/{task.id}", task.id, rounds, a),
            )
        if finding is not None:
            core.conn.execute(
                "UPDATE improve_findings SET task_id = ? WHERE id = ?",
                (task.id, finding),
            )
    return task.id


def question(
    core: Core,
    task_id: str,
    *,
    compose: str,
    answer: dict,
    by: str = "user",
    at: datetime = NOW,
    n: int = 0,
) -> str:
    wf, qid, a = f"wf_{task_id}", f"q_{task_id}_{n}", iso(at)
    with core.tx():
        core.conn.execute(
            "INSERT OR IGNORE INTO workflows (id, task_id, kind, version, status,"
            " personas_json, cycle_cap, branch, base_ref, repo_slug, created_at,"
            " updated_at) VALUES (?, ?, 'composed', 1, 'active', '{}', 3, 'b',"
            " 'main', 'o/r', ?, ?)",
            (wf, task_id, a, a),
        )
        core.conn.execute(
            "UPDATE composed_tasks SET workflow_id = ? WHERE task_id = ?", (wf, task_id)
        )
        core.conn.execute(
            "INSERT INTO workflow_questions (id, workflow_id, kind, body_json, status,"
            " answer_json, answered_by, answered_at, created_at)"
            " VALUES (?, ?, 'approval', ?, 'answered', ?, ?, ?, ?)",
            (qid, wf, json.dumps({"compose": compose}), json.dumps(answer), by, a, a),
        )
    return qid


def digest(core: Core, at: datetime) -> None:
    with core.tx():
        core.conn.execute(
            "INSERT INTO kv (key, value, updated_at) VALUES (?, 'm', ?)",
            (f"improve.upgrade.{store.week_of(at)}", iso(at)),
        )


def days(n: float) -> timedelta:
    return timedelta(days=n)
