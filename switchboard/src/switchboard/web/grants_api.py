"""Permission grants (yolo mode, core/grants.py): `GET`, `POST` and
`DELETE /api/grants`, plus `POST /api/grants/{id}/answer` for a proposal
the orchestrator made (Grant, Grant for 1 hour, No).

Every route is `async def`, behind the `/api` router's guards (Tailscale
login and same origin), and touches the database from the event loop only.
A grant made here (or a proposal granted) answers the pending permission
questions it covers at once (RunManager.apply_grants).
"""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from switchboard.config import (
    full_access_source,  # fullaccess
    repo_full_access,  # fullaccess
    repo_skip_permissions,  # skip permissions
    skip_permissions_source,  # skip permissions
)
from switchboard.core import grants
from switchboard.core.runs import RunManager

VIA = "api"


class GrantIn(BaseModel):
    repo: str = Field(min_length=1, max_length=100)
    roles: list[str] = Field(min_length=1, max_length=len(grants.ROLES))
    kinds: list[str] = Field(min_length=1, max_length=len(grants.KINDS))
    expires_at: datetime | None = None
    reason: str = Field(default="", max_length=grants.MAX_REASON)


class GrantOut(BaseModel):
    id: str
    repo: str
    roles: list[str]
    kinds: list[str]
    expires_at: str | None
    status: str
    reason: str
    created_by: str
    created_at: str
    decided_at: str | None
    source: str
    text: str


# fullaccess: each repo's full-access mode (config.repo_full_access) and
# where it comes from; the switch stays in repos.yaml / switchboard.yaml.
class FullAccessOut(BaseModel):
    repo: str
    on: bool
    source: Literal["repo", "inherited", "server"]


# end fullaccess


# skip permissions: the orchestrator's (switchboard.yaml, "global") and each
# repo's skip-permissions mode; the switch stays in the config files.
class SkipPermissionsOut(BaseModel):
    target: str  # "orchestrator" or a repo alias
    on: bool
    source: Literal["global", "repo", "inherited"]


# end skip permissions


class GrantsOut(BaseModel):
    active: list[GrantOut]
    proposed: list[GrantOut]
    roles: list[str]
    kinds: list[str]
    repos: list[str]
    full_access: list[FullAccessOut] = []  # fullaccess
    skip_permissions: list[SkipPermissionsOut] = []  # skip permissions


class AnswerIn(BaseModel):
    choice: Literal["grant", "hour", "no"]


class CreatedOut(BaseModel):
    grant: GrantOut
    answered_questions: list[str]


def _out(g: grants.Grant) -> GrantOut:
    return GrantOut(**g.to_json())


def listing(manager: RunManager) -> GrantsOut:
    config = manager.config
    return GrantsOut(
        active=[_out(g) for g in grants.active(manager.core, config)],
        proposed=[_out(g) for g in grants.proposals(manager.core)],
        roles=list(grants.ROLES),
        kinds=list(grants.KINDS),
        repos=[r.alias for r in config.repos],
        # fullaccess
        full_access=[
            FullAccessOut(
                repo=r.alias,
                on=repo_full_access(config, r.alias),
                source=full_access_source(config, r.alias),
            )
            for r in config.repos
        ],
        # end fullaccess
        # skip permissions: the orchestrator first, then each repo
        skip_permissions=[
            SkipPermissionsOut(
                target="orchestrator",
                on=config.settings.skip_permissions,
                source="global",
            ),
            *(
                SkipPermissionsOut(
                    target=r.alias,
                    on=repo_skip_permissions(config, r.alias),
                    source=skip_permissions_source(config, r.alias),
                )
                for r in config.repos
            ),
        ],
        # end skip permissions
    )


def grants_router(manager: RunManager) -> APIRouter:
    """Mounted inside `api_router` (its guards)."""
    router = APIRouter()
    core = manager.core

    def aliases() -> tuple[str, ...]:
        return tuple(r.alias for r in manager.config.repos)

    @router.get("/grants")
    async def list_grants() -> GrantsOut:
        return listing(manager)

    @router.post("/grants", status_code=201, responses={422: {}})
    async def add_grant(body: GrantIn) -> CreatedOut:
        try:
            g = grants.create(
                core, repo=body.repo, roles=body.roles, kinds=body.kinds,
                expires_at=body.expires_at, reason=body.reason, by="operator",
                repos=aliases(),
            )  # fmt: skip
        except grants.GrantError as exc:
            raise HTTPException(422, str(exc)) from exc
        answered = await manager.apply_grants()
        return CreatedOut(grant=_out(g), answered_questions=answered)

    @router.post("/grants/{grant_id}/answer", responses={409: {}, 404: {}})
    async def answer(grant_id: str, body: AnswerIn) -> CreatedOut:
        try:
            grants.get(core, grant_id)
        except grants.GrantError as exc:
            raise HTTPException(404, str(exc)) from exc
        try:
            g = grants.answer_proposal(core, grant_id, body.choice, by="operator")
        except grants.GrantError as exc:
            raise HTTPException(409, str(exc)) from exc
        answered = await manager.apply_grants() if g.status == "active" else []
        return CreatedOut(grant=_out(g), answered_questions=answered)

    @router.delete("/grants/{grant_id}", responses={409: {}, 404: {}})
    async def revoke(grant_id: str) -> GrantOut:
        if not grant_id.startswith(grants.YOLO_PREFIX):
            try:
                grants.get(core, grant_id)
            except grants.GrantError as exc:
                raise HTTPException(404, str(exc)) from exc
        try:
            return _out(grants.revoke(core, grant_id, by="operator"))
        except grants.GrantError as exc:
            raise HTTPException(409, str(exc)) from exc

    return router
