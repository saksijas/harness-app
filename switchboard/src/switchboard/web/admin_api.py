"""060 self-restart: POST /api/admin/restart, the operator's "restart the
daemon" (core/restart.Restarter.request_self). Behind the /api router's
guards (Tailscale login and same origin), like every operator route."""

import secrets
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

REASON = "asked from the dashboard"


class RestartOut(BaseModel):
    status: str
    request_id: str
    busy: list[str] = []
    note: str = ""


def add_routes(router: APIRouter, manager: Any) -> None:
    @router.post("/admin/restart")
    async def admin_restart() -> RestartOut:
        restarter = getattr(manager, "restarter", None)
        if restarter is None:
            raise HTTPException(503, "this daemon cannot restart itself")
        minutes = manager.config.settings.self_update.max_wait_minutes
        got = restarter.request_self(
            f"api_{secrets.token_hex(6)}", REASON, wait_seconds=minutes * 60
        )
        return RestartOut(**got)
