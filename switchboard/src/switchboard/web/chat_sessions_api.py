"""051 Task 3: the orchestrator chat's sessions (spec 2026-11-03-051 §7).

`GET /chat/sessions?archived=`, `POST /chat/sessions` (New session),
`PATCH /chat/sessions/{id}` (rename, archive, unarchive) and
`POST /chat/sessions/{id}/current` (switch). New session and a switch go
through the orchestrator, which waits for the running turn (plan P4); with
the orchestrator off they only change the data.

Mounted by app.py under /api with the login and same-origin guards."""

from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from switchboard.core import chat_sessions
from switchboard.core.service import Core, NotFound


class ChatSessionOut(BaseModel):
    id: str
    title: str
    title_set: bool
    started_at: str
    last_at: str
    archived_at: str | None
    messages: int
    current: bool


class ChatSessionPatch(BaseModel):
    title: str | None = Field(default=None, max_length=1000)
    archived: bool | None = None


def session_out(s: chat_sessions.ChatSession) -> ChatSessionOut:
    data = asdict(s)
    data.pop("runtime_session_id")
    data.pop("account")
    return ChatSessionOut(**data)


def chat_sessions_router(core: Core, orchestrator: Any | None) -> APIRouter:
    router = APIRouter()

    def found(fn: Any, *args: Any) -> Any:
        try:
            return fn(*args)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc

    @router.get("/chat/sessions")
    async def list_sessions(archived: bool = False) -> list[ChatSessionOut]:
        return [
            session_out(s) for s in chat_sessions.list_sessions(core, archived=archived)
        ]

    @router.post("/chat/sessions", status_code=201)
    async def new_session() -> ChatSessionOut:
        if orchestrator is not None:
            return session_out(await orchestrator.new_session())
        return session_out(chat_sessions.new(core))

    @router.patch("/chat/sessions/{session_id}")
    async def patch_session(session_id: str, body: ChatSessionPatch) -> ChatSessionOut:
        s = found(chat_sessions.get, core, session_id)
        try:
            if body.title is not None:
                s = found(chat_sessions.rename, core, session_id, body.title)
            if body.archived is not None and body.archived != bool(s.archived_at):
                s = found(chat_sessions.archive, core, session_id, body.archived)
        except chat_sessions.CurrentSession as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return session_out(s)

    @router.post("/chat/sessions/{session_id}/current")
    async def make_current(session_id: str) -> ChatSessionOut:
        if orchestrator is not None:
            try:
                return session_out(await orchestrator.switch_session(session_id))
            except NotFound as exc:
                raise HTTPException(404, f"not found: {exc}") from exc
        return session_out(found(chat_sessions.switch, core, session_id))

    return router
