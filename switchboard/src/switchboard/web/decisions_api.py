"""Pair Task 24: `GET /api/decisions`, Chat's Decisions tab.

What the orchestrator did on its own, newest first, merged by time: the tasks
it created (`task.created` with `origin == "orchestrator"`) and the questions
it handed to the operator (`question.escalated`). Read from the events that
already exist (ruling S11); no table. Every string is `steps.clean` (one
line, no tags, secrets redacted), shown by the page as text.

Mounted inside `api_router`, so every route has its login and same-origin
guards.
"""

import json
from typing import Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel

from switchboard.core.service import Core
from switchboard.steps import clean

DECISION_EVENTS = (
    "task.created",
    "question.escalated",
)  # task.created only when origin == "orchestrator"
MAX_LIMIT = 200

# final review M1: the first term repeats the partial index's WHERE word for
# word (migration 20's `events_decisions`), so SQLite reads only that index
# (in `at` order) instead of every event.
_SQL = """
SELECT e.id, e.at, e.kind, e.subject_id, e.data_json,
       r.task_id AS question_task
FROM events e
LEFT JOIN questions q ON e.kind = 'question.escalated' AND q.id = e.subject_id
LEFT JOIN runs r ON r.id = q.run_id
WHERE e.kind IN ('task.created', 'question.escalated')
  AND (e.kind = 'question.escalated'
       OR (e.kind = 'task.created'
           AND json_extract(e.data_json, '$.origin') = 'orchestrator'))
  AND (? IS NULL OR e.at < ?)
ORDER BY e.at DESC, e.id DESC
LIMIT ?
"""


class DecisionRowOut(BaseModel):
    id: str
    at: str
    kind: Literal["task_created", "escalation"]
    task_id: str | None
    title: str | None
    text: str
    href: str | None


class DecisionsOut(BaseModel):
    rows: list[DecisionRowOut]
    next_before: str | None


def _titles(core: Core, ids: set[str]) -> dict[str, str]:
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    rows = core.conn.execute(
        f"SELECT id, title FROM tasks WHERE id IN ({marks})", sorted(ids)
    )
    return {r["id"]: r["title"] for r in rows}


def decisions(core: Core, before: str | None, limit: int) -> DecisionsOut:
    page = core.conn.execute(_SQL, (before, before, limit)).fetchall()
    more = False
    if len(page) == limit:
        cut = page[-1]["at"]
        # rows sharing the cut's timestamp stay on this page, never split
        seen = {r["id"] for r in page}
        page += [
            r
            for r in core.conn.execute(
                _SQL.replace("e.at < ?", "e.at <= ?"), (cut, cut, 10_000)
            )
            if r["at"] == cut and r["id"] not in seen
        ]
        more = bool(core.conn.execute(_SQL, (cut, cut, 1)).fetchall())
    titles = _titles(core, {r["question_task"] for r in page if r["question_task"]})
    rows: list[DecisionRowOut] = []
    for r in page:
        data = json.loads(r["data_json"])
        if r["kind"] == "task.created":
            task_id = r["subject_id"]
            title = clean(data.get("title")) or None
            what = "delivery" if data.get("mode") == "deliver" else "task"
            text = f"Created a {what}: {title}" if title else f"Created a {what}"
            kind: Literal["task_created", "escalation"] = "task_created"
        else:
            task_id = r["question_task"]
            title = clean(titles.get(task_id)) or None if task_id else None
            note = clean(data.get("note"))
            text = f"Escalated: {note}" if note else "Escalated a question"
            kind = "escalation"
        rows.append(
            DecisionRowOut(
                id=f"ev_{r['id']}",
                at=r["at"],
                kind=kind,
                task_id=task_id,
                title=title,
                text=text,
                href=f"/tasks/{task_id}" if task_id else None,
            )
        )
    return DecisionsOut(
        rows=rows, next_before=page[-1]["at"] if more and page else None
    )


def decisions_router(core: Core) -> APIRouter:
    router = APIRouter()

    @router.get("/decisions")
    async def get_decisions(
        before: str | None = Query(default=None, max_length=64),
        limit: int = Query(default=50, ge=1, le=MAX_LIMIT),
    ) -> DecisionsOut:
        return decisions(core, before, limit)

    return router
