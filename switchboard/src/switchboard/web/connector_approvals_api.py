"""Connectors Task 3: the orchestrator's connector writes waiting for the
operator, on the dashboard (plan 2026-10-20 §2.4).

- `GET /api/connector-approvals`: the pending ones, oldest first, each with
  its connector, tool, the card's lines (one cleaned line per input key,
  never stored) and how long the orchestrator waits;
- `POST /api/connector-approvals/{id}/allow|deny`: the operator's answer
  (404 unknown, 409 already answered or timed out).

Mounted by app.py under /api with the login and same-origin guards.
"""

from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from switchboard.core.connector_approvals import AlreadyAnswered, ConnectorApprovals
from switchboard.core.service import NotFound
from switchboard.steps import clean


class ConnectorApprovalOut(BaseModel):
    id: str
    connector: str
    tool: str
    lines: list[str]
    created_at: str


class ConnectorApprovalsOut(BaseModel):
    pending: list[ConnectorApprovalOut]
    timeout_seconds: float


class ConnectorAnswerOut(BaseModel):
    id: str
    status: Literal["allowed", "denied"]


def connector_approvals_router(approvals: ConnectorApprovals) -> APIRouter:
    router = APIRouter()

    @router.get("/connector-approvals")
    async def list_pending() -> ConnectorApprovalsOut:
        return ConnectorApprovalsOut(
            pending=[
                ConnectorApprovalOut(
                    id=a.id,
                    connector=clean(a.connector),
                    tool=clean(a.tool),
                    lines=lines,
                    created_at=a.created_at,
                )
                for a, lines in approvals.pending()
            ],
            timeout_seconds=approvals.timeout,
        )

    async def answer(approval_id: str, allow: bool) -> ConnectorAnswerOut:
        try:
            got = await approvals.answer(approval_id, allow, by="operator", via="web")
        except NotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except AlreadyAnswered as exc:
            raise HTTPException(409, str(exc)) from exc
        return ConnectorAnswerOut(
            id=got.id, status="allowed" if got.status == "allowed" else "denied"
        )

    @router.post(
        "/connector-approvals/{approval_id}/allow", responses={404: {}, 409: {}}
    )
    async def allow(approval_id: str) -> ConnectorAnswerOut:
        return await answer(approval_id, True)

    @router.post(
        "/connector-approvals/{approval_id}/deny", responses={404: {}, 409: {}}
    )
    async def deny(approval_id: str) -> ConnectorAnswerOut:
        return await answer(approval_id, False)

    return router
