"""Composed tasks (design B) in the web: `GET /api/tasks/{id}/notebook`
(031 Task 2), Core's render of the task's notebook; `GET /api/tasks/{id}/plan`
(031 Task 5), the plan the operator approves and every act the operator's
own message allowed on the task. Read-only.

Plan view (spec 2026-11-04-composed-plan-view): the plan's versions, one per
`task.plan_saved` (the kept copies `read_task_notes` lists as
`kept/plans/<name>`), each with its commit, blob and state; `?version=N`
serves that version's kept bytes, checked against its blob. Git is never
read: the agent's worktree may be gone, or its HEAD moved on."""

import asyncio  # 031 Task 5
import hashlib  # plan view
import json  # plan view
from dataclasses import dataclass  # plan view
from pathlib import Path  # 031 Task 5
from typing import Any  # 031 Task 5

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from switchboard.compose import approval, notebook, records  # plan view: approval
from switchboard.core import plan_keep  # 031 Task 5
from switchboard.core.service import Core
from switchboard.orchestrator import operator_ask  # 031 Task 5

NOT_COMPOSED = "That task is not a composed task."


class NotebookOut(BaseModel):
    text: str
    bytes: int  # the text's UTF-8 length


# 031 Task 5
NO_PLAN = "That task has no plan yet."
NO_VERSION = "That plan has no such version (it has {n})."  # plan view
ASK_FIELDS = ("action", "detail", "message_id", "message_text", "at")


# plan view
class ComposedPlanVersionOut(BaseModel):
    version: int  # 1-based, oldest first
    path: str
    commit: str | None  # None: an older record that names no commit
    blob: str
    bytes: int
    saved_at: str
    state: str  # asked | approved | auto_approved | replaced | recorded


# end plan view


class PlanOut(BaseModel):
    path: str  # repo-relative, in the build agent's worktree
    # plan view: the shown version's (None: its commit was never recorded)
    commit: str | None  # plan_commit
    text: str  # the kept bytes of the shown version (B-R31)
    approved: bool
    asks: list[dict[str, Any]]  # operator_ask.acted rows, oldest first
    # plan view
    blob: str  # the shown version's
    approved_by: str | None
    question_id: str | None  # the open plan question, if any
    version: int  # the version shown
    verified: bool  # its kept bytes hash to its recorded blob
    versions: list[ComposedPlanVersionOut]
    # end plan view


# end 031 Task 5


# plan view
@dataclass(frozen=True)
class _Saved:
    path: Path  # the kept copy
    at: str
    plan_ref: str | None
    commit: str | None
    blob: str | None  # recorded with the copy (None: an older event)


def _saved(core: Core, task_id: str) -> list[_Saved]:
    """The task's `task.plan_saved` events, oldest first (Core only)."""
    out = []
    for e in core.events_for("task", task_id):
        if e["kind"] != "task.plan_saved" or not isinstance(e.get("path"), str):
            continue
        out.append(
            _Saved(
                Path(e["path"]), str(e["at"]), _str(e.get("plan_ref")),
                _str(e.get("plan_commit")), _str(e.get("plan_blob")),
            )
        )  # fmt: skip
    return out


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _blob_sha(data: bytes) -> str:
    """Git's object id of `data` as a blob (SHA-1, as approval checks it)."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _recorded(core: Core, c: records.ComposedTask) -> dict[str, tuple[str, str]]:
    """{blob: (plan_ref, commit)} from Core's other records of the task's
    plans, for an older `task.plan_saved` that names neither: the plan
    questions' bodies and the auto approvals (Core only)."""
    out: dict[str, tuple[str, str]] = {}
    rows = []
    if c.workflow_id is not None:
        rows = core.conn.execute(
            "SELECT body_json FROM workflow_questions WHERE workflow_id = ?"
            " ORDER BY created_at, rowid",
            (c.workflow_id,),
        ).fetchall()
    bodies = [json.loads(r["body_json"]) for r in rows]
    bodies += [
        e
        for e in core.events_for("task", c.task_id)
        if e["kind"] == approval.AUTO_EVENT
    ]
    for b in bodies:
        if not isinstance(b, dict) or (b.get("compose", "plan") != "plan"):
            continue
        blob = _str(b.get("plan_blob"))
        ref, commit = _str(b.get("plan_ref")), _str(b.get("plan_commit"))
        if blob and ref and commit:
            out[blob] = (ref, commit)
    return out


def _pending(core: Core, question_id: str | None) -> str | None:
    """`question_id` while that question is pending, else None."""
    if question_id is None:
        return None
    row = core.conn.execute(
        "SELECT status FROM workflow_questions WHERE id = ?", (question_id,)
    ).fetchone()
    return question_id if row is not None and row["status"] == "pending" else None


def _latest_state(c: records.ComposedTask, asking: str | None) -> str:
    if c.plan_approved_at is not None:
        return "auto_approved" if c.plan_approved_by == approval.AUTO_BY else "approved"
    return "asked" if asking else "recorded"


def _read_all(task_id: str, saved: list[_Saved]) -> list[bytes | None]:
    """Each kept copy's bytes (blocking: a thread). A copy's state dir is
    the one its event names (`<state>/plans/<task>/<name>`)."""
    return [
        plan_keep.read_saved_bytes(s.path.parents[2], task_id, s.path.name)
        for s in saved
    ]


# end plan view


def compose_router(core: Core) -> APIRouter:
    router = APIRouter()

    # SQLite stays on the event-loop thread (home_api, Ruling R8).
    @router.get(
        "/tasks/{task_id}/notebook",
        responses={404: {"description": "not a composed task"}},
    )
    async def task_notebook(task_id: str) -> NotebookOut:
        if not records.is_composed(core, task_id):
            raise HTTPException(404, NOT_COMPOSED)
        text = notebook.render(core, task_id)
        return NotebookOut(text=text, bytes=len(text.encode()))

    # 031 Task 5
    @router.get(
        "/tasks/{task_id}/plan",
        responses={
            404: {"description": "not a composed task, no plan, or no such version"}
        },
    )
    async def task_plan(
        task_id: str,
        version: int | None = Query(None),  # plan view: else the latest
    ) -> PlanOut:
        if not records.is_composed(core, task_id):
            raise HTTPException(404, NOT_COMPOSED)
        c = records.get(core, task_id)
        # plan view
        saved = _saved(core, task_id)
        if not (c.plan_ref and c.plan_commit and c.plan_blob) or not saved:
            raise HTTPException(404, NO_PLAN)
        shown = len(saved) if version is None else version
        if not 1 <= shown <= len(saved):
            raise HTTPException(404, NO_VERSION.format(n=len(saved)))
        known = _recorded(core, c)
        asking = _pending(core, c.plan_question_id)
        datas = await asyncio.to_thread(_read_all, task_id, saved)
        versions: list[ComposedPlanVersionOut] = []
        checks: list[bool] = []
        for n, (s, data) in enumerate(zip(saved, datas, strict=True), 1):
            latest = n == len(saved)
            actual = _blob_sha(data) if data is not None else None
            blob, ref, commit = s.blob, s.plan_ref, s.commit
            if blob is None:  # an older event: Core's other records
                blob = actual or ""
                if latest and blob == c.plan_blob:
                    ref, commit = c.plan_ref, c.plan_commit
                elif blob in known:
                    ref, commit = known[blob]
            ok = actual is not None and actual == blob and commit is not None
            if latest:
                ok = ok and blob == c.plan_blob and commit == c.plan_commit
            checks.append(ok)
            versions.append(
                ComposedPlanVersionOut(
                    version=n,
                    path=(ref or c.plan_ref).partition(":")[2],
                    commit=commit,
                    blob=blob,
                    bytes=len(data) if data is not None else 0,
                    saved_at=s.at,
                    state=_latest_state(c, asking) if latest else "replaced",
                )
            )
        v = versions[shown - 1]
        data = datas[shown - 1]
        # end plan view
        asks = [
            {k: e.get(k) for k in ASK_FIELDS}
            for e in core.events_for("task", task_id)
            if e["kind"] == operator_ask.ACTED
        ]
        return PlanOut(
            path=v.path,
            commit=v.commit,
            text=data.decode("utf-8", errors="replace") if data is not None else "",
            approved=c.plan_approved_at is not None,
            asks=asks,
            # plan view
            blob=v.blob,
            approved_by=c.plan_approved_by,
            question_id=asking,
            version=shown,
            verified=checks[shown - 1],
            versions=versions,
            # end plan view
        )

    # end 031 Task 5

    return router
