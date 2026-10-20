"""Config proposals on the dashboard (core/config_proposals.py; the grants
pattern, web/grants_api.py).

- `GET /api/config-proposals`: the pending ones, oldest first, each with its
  keys, values, reason, the whole diff, its sensitive keys and the security
  line;
- `POST /api/config-proposals/{id}/apply`: the operator's Apply (404
  unknown; 409 already applied, dismissed or stale, or the file changed
  since it was proposed; 422 the change no longer validates);
- `POST /api/config-proposals/{id}/dismiss`: closes it with no write.

Mounted by app.py under /api with the login and same-origin guards: a
request without the operator's Tailscale login or from another site is a
403 before any of this runs.
"""

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from switchboard.core import config_proposals as cp
from switchboard.core.runs import RunManager

VIA = "web"


class ConfigProposalOut(BaseModel):
    id: str
    keys: list[str]
    changes: dict[str, Any]
    reason: str
    diff: str
    diff_lines: int
    sensitive: list[str]
    security_line: str | None
    status: str
    proposed_by: str
    created_at: str
    decided_at: str | None
    decided_by: str | None
    via: str | None
    backup_path: str | None


class ConfigProposalsOut(BaseModel):
    pending: list[ConfigProposalOut]
    restart_note: str


class ConfigAnswerOut(BaseModel):
    proposal: ConfigProposalOut
    note: str


def _out(p: cp.Proposal) -> ConfigProposalOut:
    return ConfigProposalOut(**p.to_json())


def config_proposals_router(manager: RunManager) -> APIRouter:
    router = APIRouter()
    core = manager.core

    @router.get("/config-proposals")
    async def list_pending() -> ConfigProposalsOut:
        return ConfigProposalsOut(
            pending=[_out(p) for p in cp.pending(core)],
            restart_note=cp.RESTART_NOTE,
        )

    @router.post(
        "/config-proposals/{proposal_id}/apply",
        responses={404: {}, 409: {}, 422: {}},
    )
    async def apply(proposal_id: str) -> ConfigAnswerOut:
        try:
            p = cp.apply(
                core,
                proposal_id,
                config_dir=manager.config.config_dir,
                by="operator",
                via=VIA,
            )
        except cp.Missing as exc:
            raise HTTPException(404, str(exc)) from exc
        except (cp.AlreadyDecided, cp.StaleFile) as exc:
            raise HTTPException(409, str(exc)) from exc
        except cp.ProposalError as exc:
            raise HTTPException(422, str(exc)) from exc
        return ConfigAnswerOut(proposal=_out(p), note=cp.RESTART_NOTE)

    @router.post(
        "/config-proposals/{proposal_id}/dismiss", responses={404: {}, 409: {}}
    )
    async def dismiss(proposal_id: str) -> ConfigProposalOut:
        try:
            return _out(cp.dismiss(core, proposal_id, by="operator", via=VIA))
        except cp.Missing as exc:
            raise HTTPException(404, str(exc)) from exc
        except cp.ProposalError as exc:
            raise HTTPException(409, str(exc)) from exc

    return router
