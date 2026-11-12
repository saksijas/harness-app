"""Approval cards in the orchestrator chat (core/approvals.py).

- `GET /api/approvals`: the cards (pending permission questions and the
  ones answered in the last day, collapsed), the groups of pending cards
  that share a kind, role and repo, and the "Always allow" confirmations.
- `GET /api/approvals/{question_id}`: one card (086 T2, the permission
  prompt's read), 404 when the question is not found or not a card.
- `POST /api/approvals/answer`: Allow all / Deny all of exactly the ids
  given (a single card uses `POST /api/questions/{id}/answer`).
- `POST /api/approvals/{question_id}/always`: the operator's "Always allow"
  for that card. Core recomputes the grant from the question; the client
  sends nothing but the id.

Behind the `/api` router's guards (Tailscale login, same origin).
"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from switchboard.core import approvals, grants
from switchboard.core.runs import RunManager
from switchboard.core.service import NotFound
from switchboard.web.grants_api import GrantOut

VIA = "api"


class OfferOut(BaseModel):
    label: str
    kinds: list[str]


class CardOut(BaseModel):
    question_id: str
    run_id: str
    task_id: str
    task_title: str
    role: str
    role_label: str
    repo: str
    runtime: str
    kind: str
    kind_label: str
    tool: str
    heading: str
    description: str
    lines: list[str]
    status: str
    outcome: str
    outcome_line: str
    created_at: str
    answered_at: str | None
    offer: OfferOut | None
    group: str | None
    note: str
    grant_id: str | None
    destructive: bool  # 086 T2: Core's mark (R14), style only


class GroupOut(BaseModel):
    key: str
    title: str
    question_ids: list[str]
    kind: str
    kind_label: str
    role_label: str
    repo: str
    offer: OfferOut | None
    created_at: str


class NoticeOut(BaseModel):
    id: str
    at: str
    grant_id: str
    text: str


class ApprovalsOut(BaseModel):
    cards: list[CardOut]
    groups: list[GroupOut]
    notices: list[NoticeOut]


class AnswerManyIn(BaseModel):
    question_ids: list[str] = Field(min_length=1, max_length=approvals.MAX_GROUP)
    allow: bool


class AnswerManyOut(BaseModel):
    answered: list[str]
    skipped: list[str]


class AlwaysOut(BaseModel):
    grant: GrantOut
    answered_questions: list[str]
    text: str


def approvals_router(manager: RunManager) -> APIRouter:
    """Mounted inside `api_router` (its guards)."""
    router = APIRouter()

    @router.get("/approvals")
    async def list_approvals() -> ApprovalsOut:
        return ApprovalsOut(**approvals.feed(manager))

    # 086 T2 (spec §2, R11): the permission prompt reads Core's card.
    @router.get("/approvals/{question_id}", responses={404: {}})
    async def get_card(question_id: str) -> CardOut:
        try:
            q = manager.core.get_question(question_id)
            if not approvals.is_card(q):
                raise HTTPException(404, f"{question_id} is not an approval card")
            return CardOut(**approvals.card(manager, q).to_json())
        except NotFound as exc:
            raise HTTPException(404, f"no question {question_id}") from exc

    # end 086 T2

    @router.post("/approvals/answer")
    async def answer_many(body: AnswerManyIn) -> AnswerManyOut:
        out = await approvals.answer_many(
            manager, body.question_ids, body.allow, via=VIA
        )
        return AnswerManyOut(**out)

    @router.post("/approvals/{question_id}/always", responses={409: {}, 404: {}})
    async def always(question_id: str) -> AlwaysOut:
        try:
            manager.core.get_question(question_id)
        except Exception as exc:
            raise HTTPException(404, f"no question {question_id}") from exc
        try:
            g, answered, text = await approvals.always_allow(
                manager, question_id, via=VIA
            )
        except (approvals.ApprovalError, grants.GrantError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return AlwaysOut(
            grant=GrantOut(**g.to_json()), answered_questions=answered, text=text
        )

    return router
