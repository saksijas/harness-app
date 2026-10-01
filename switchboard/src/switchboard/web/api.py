from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from switchboard.core.runs import RunClosed, RunManager
from switchboard.core.service import AlreadyAnswered, NotFound
from switchboard.web.auth import require_login, require_same_origin


class NewTask(BaseModel):
    title: str
    repo: str
    body: str = ""
    runtime: Literal["claude", "codex"] = "claude"
    start: bool = False


class AnswerBody(BaseModel):
    answer: dict[str, Any]


class SendBody(BaseModel):
    text: str
    mode: Literal["queue", "interrupt"] = "queue"


class CloseBody(BaseModel):
    status: Literal["done", "cancelled"]


class ChatBody(BaseModel):
    text: str


def api_router(
    manager: RunManager, *, chat: Callable[[str], Awaitable[None]] | None = None
) -> APIRouter:
    """`chat` records a user_to_orch message and wakes the orchestrator; None
    when the orchestrator is off."""
    core = manager.core
    router = APIRouter(
        dependencies=[
            Depends(require_login(manager.config.settings)),
            Depends(require_same_origin),
        ]
    )

    def found(fn: Callable[..., Any], *args: Any) -> Any:
        try:
            return fn(*args)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc

    @router.get("/inbox")
    async def inbox() -> dict[str, Any]:
        return {
            "questions": [asdict(q) for q in core.pending_questions()],
            "runs": [asdict(r) for r in core.list_runs()[:50]],
        }

    @router.get("/tasks")
    async def tasks() -> list[dict[str, Any]]:
        return [asdict(t) for t in core.list_tasks()]

    @router.post("/tasks", status_code=201)
    async def create_task(body: NewTask) -> dict[str, Any]:
        try:
            manager.config.repo(body.repo)
        except KeyError as exc:
            raise HTTPException(422, f"unknown repo {body.repo}") from exc
        if reason := manager.unavailable_reason(body.runtime):
            raise HTTPException(422, reason)
        task = core.create_task(
            body.title, body.repo, body=body.body, runtime=body.runtime
        )
        if body.start:
            await manager.start_task(task.id)
        return asdict(core.get_task(task.id))

    @router.get("/tasks/{task_id}")
    async def task(task_id: str) -> dict[str, Any]:
        t = found(core.get_task, task_id)
        return {
            **asdict(t),
            "runs": [asdict(r) for r in core.list_runs(task_id=task_id)],
            "events": core.events_for("task", task_id),
        }

    @router.post("/tasks/{task_id}/close")
    async def close_task(task_id: str, body: CloseBody) -> dict[str, Any]:
        found(core.get_task, task_id)
        return asdict(await manager.close_task(task_id, body.status))

    @router.get("/questions/{question_id}")
    async def question(question_id: str) -> dict[str, Any]:
        return asdict(found(core.get_question, question_id))

    @router.post("/questions/{question_id}/answer")
    async def answer(question_id: str, body: AnswerBody) -> dict[str, Any]:
        found(core.get_question, question_id)
        try:
            q = await manager.answer(question_id, body.answer, via="api")
        except AlreadyAnswered as exc:
            raise HTTPException(
                409,
                {
                    "answered_by": exc.question.answered_by,
                    "answered_via": exc.question.answered_via,
                    "status": exc.question.status,
                },
            ) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return asdict(q)

    @router.get("/runs/{run_id}")
    async def run(run_id: str) -> dict[str, Any]:
        r = found(core.get_run, run_id)
        return {**asdict(r), "events": core.events_for("run", run_id)[-50:]}

    @router.post("/runs/{run_id}/send")
    async def send(run_id: str, body: SendBody) -> dict[str, str]:
        found(core.get_run, run_id)
        try:
            await manager.send(run_id, body.text, body.mode)
        except RunClosed as exc:
            raise HTTPException(409, "run is closed") from exc
        return {"status": "sent"}

    @router.post("/runs/{run_id}/stop")
    async def stop(run_id: str) -> dict[str, Any]:
        found(core.get_run, run_id)
        return asdict(await manager.stop(run_id))

    @router.post("/chat", status_code=202)
    async def chat_route(body: ChatBody) -> dict[str, str]:
        if chat is None:
            raise HTTPException(409, "the orchestrator is off")
        text = body.text.strip()
        if not text:
            raise HTTPException(422, "text is empty")
        await chat(text)
        return {"status": "queued"}

    return router
