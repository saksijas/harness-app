"""Orchestrator push_branch: the agent/CI push question on the dashboard.

- `POST /api/ci-gate/{ask_id}/allow`: Core pushes exactly the asked commit
  (every other check runs again); the answer carries the outcome;
- `POST /api/ci-gate/{ask_id}/deny`: nothing is pushed; a Feed line.
404 for an unknown question, 409 for one already answered. The Inbox lists
the waiting ones (`inbox.py`, kind `push_ci`).

Mounted by app.py under /api with the login and same-origin guards.
"""

from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from switchboard.config import Config
from switchboard.core.github import Runner, run_cmd
from switchboard.core.service import Core
from switchboard.orchestrator import push_ci


class PushCiAnswerOut(BaseModel):
    id: str
    status: Literal["pushed", "denied", "refused"]
    detail: str


def push_ci_router(core: Core, config: Config, runner: Runner = run_cmd) -> APIRouter:
    router = APIRouter()

    async def answer(ask_id: str, choice: str) -> PushCiAnswerOut:
        if push_ci.get(core, ask_id) is None:
            raise HTTPException(404, "That question no longer exists.")
        try:
            got = await push_ci.answer(
                core, config, ask_id, choice, by="operator", via="web", runner=runner
            )
        except push_ci.AnswerRefused as exc:
            raise HTTPException(409, str(exc)) from exc
        if got.get("denied"):
            return PushCiAnswerOut(id=ask_id, status="denied", detail=got["notice"])
        if "refused" in got:
            return PushCiAnswerOut(id=ask_id, status="refused", detail=got["refused"])
        return PushCiAnswerOut(id=ask_id, status="pushed", detail=got["notice"])

    @router.post("/ci-gate/{ask_id}/allow", responses={404: {}, 409: {}})
    async def allow(ask_id: str) -> PushCiAnswerOut:
        return await answer(ask_id, "allow")

    @router.post("/ci-gate/{ask_id}/deny", responses={404: {}, 409: {}})
    async def deny(ask_id: str) -> PushCiAnswerOut:
        return await answer(ask_id, "deny")

    return router
