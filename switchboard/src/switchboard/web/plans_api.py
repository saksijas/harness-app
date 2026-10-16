"""Saved plans (read-only): the copies of a plan-mode run's
`.switchboard/plan.md` that Core keeps in the state dir when a worktree is
removed (core/plan_keep.py).

`GET /api/tasks/{id}/plans` lists them; `GET /api/tasks/{id}/plans/{name}`
returns one's text. A name that is not exactly a saved copy's name (a path
traversal, a symlink, anything else) is a 404. The text is agent-written and
only ever returned as a JSON string.

Plan docs PR: `GET /api/tasks/{id}/plan/live` is the plan a plan-mode task's
worktree holds now (404: none, or refused); `POST /api/tasks/{id}/plan/
docs-pr` has Core commit it and open (or update) one draft PR
(workflow/docs_pr.py): 409 with a plain message for a refusal, 502 when git
or GitHub failed."""

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException

from switchboard.core import plan_keep, plan_ready  # Plan docs PR: plan_ready
from switchboard.core.runs import RunManager
from switchboard.core.service import NotFound
from switchboard.web.models import (
    DocsPrIn,  # Plan docs PR
    DocsPrOut,  # Plan docs PR
    LivePlanOut,  # Plan docs PR
    SavedPlanOut,
    SavedPlanTextOut,
)


# Plan docs PR
def docs_pr_of(core: Any, task_id: str) -> DocsPrOut | None:
    """The task's latest docs PR receipt (None: none, or malformed)."""
    from switchboard.workflow import docs_pr

    r = docs_pr.last_receipt(core, task_id)
    if r is None:
        return None
    try:
        return DocsPrOut(
            number=int(r["number"]),
            url=str(r["url"]),
            draft=bool(r.get("draft", True)),
            branch=str(r["branch"]),
            path=str(r["path"]),
            title=str(r.get("title", "")),
            committed=bool(r.get("committed", False)),
        )
    except (KeyError, TypeError, ValueError):
        return None


# end Plan docs PR


def plans_router(manager: RunManager, engine: Any = None) -> APIRouter:
    core = manager.core
    router = APIRouter()
    state_dir = manager.config.settings.db_path.parent

    def task_exists(task_id: str) -> None:
        try:
            core.get_task(task_id)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {task_id}") from exc

    @router.get("/tasks/{task_id}/plans")
    async def list_plans(task_id: str) -> list[SavedPlanOut]:
        task_exists(task_id)
        found = await asyncio.to_thread(plan_keep.list_plans, state_dir, task_id)
        return [SavedPlanOut(name=p.name, bytes=p.size) for p in found]

    @router.get("/tasks/{task_id}/plans/{name}")
    async def get_plan(task_id: str, name: str) -> SavedPlanTextOut:
        task_exists(task_id)
        text = await asyncio.to_thread(plan_keep.read_saved, state_dir, task_id, name)
        if text is None:
            raise HTTPException(404, "not found: plan")
        return SavedPlanTextOut(name=name, text=text)

    # Plan docs PR
    @router.get("/tasks/{task_id}/plan/live")
    async def live_plan(task_id: str) -> LivePlanOut:
        try:
            task = core.get_task(task_id)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {task_id}") from exc
        plan = await asyncio.to_thread(plan_ready.live_plan, task)
        if plan is None:
            raise HTTPException(404, "not found: no readable plan")
        return LivePlanOut(text=plan.text, sha256=plan.sha256, bytes=plan.bytes)

    @router.post("/tasks/{task_id}/plan/docs-pr")
    async def open_docs_pr(task_id: str, body: DocsPrIn) -> DocsPrOut:
        """409 detail: {code, message} with code `refused`, `plan_changed`
        or `findings` (then also `findings` and `findings_digest`, which a
        second request sends back as `allow_findings`)."""
        from switchboard.workflow import docs_pr

        task_exists(task_id)
        if engine is None:
            raise HTTPException(
                409, {"code": "refused", "message": "This daemon has no engine."}
            )
        try:
            await docs_pr.open_docs_pr(
                engine,
                task_id,
                seen_sha256=body.sha256,
                allow_findings=body.allow_findings,
            )
        except docs_pr.DocsPrNeedsConfirm as exc:
            raise HTTPException(
                409,
                {
                    "code": "findings",
                    "message": str(exc),
                    "findings": exc.findings,
                    "findings_digest": exc.digest,
                },
            ) from exc
        except docs_pr.DocsPrStale as exc:
            raise HTTPException(
                409, {"code": "plan_changed", "message": str(exc)}
            ) from exc
        except docs_pr.DocsPrRefused as exc:
            raise HTTPException(409, {"code": "refused", "message": str(exc)}) from exc
        except docs_pr.DocsPrFailed as exc:
            raise HTTPException(502, {"code": "failed", "message": str(exc)}) from exc
        out = docs_pr_of(core, task_id)
        if out is None:  # the receipt was just recorded
            raise HTTPException(500, "the docs PR receipt is unreadable")
        return out

    # end Plan docs PR

    return router
