"""M5 Task 9: the executor and the graph position (M5 spec §10).

`GET /api/executor`: the setting, what new admissions get and why, the last
acceptance's checks. `GET /api/workflows/{id}/graph`: the graph's nodes and
declared edges, where the workflow's thread stands and its saves as positions
(ids only, at most 50). Read-only `GET`s on the event loop, `async def`, behind
the `/api` router's guards; Core is read, never written (the saves file is
read only for the history). With the delivery engine off both answer 409, like
the other workflow routes.
"""

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException

from switchboard.core.runs import RunManager
from switchboard.core.service import NotFound
from switchboard.web.models import ExecutorStatusOut, GraphOut
from switchboard.workflow.graph import observe

if TYPE_CHECKING:
    from switchboard.workflow.engine import DeliveryEngine

_OFF = "delivery workflows are not running"


def executor_router(manager: RunManager, engine: "DeliveryEngine | None") -> APIRouter:
    """Mounted inside `api_router` (its Tailscale + same-origin guards)."""
    router = APIRouter()

    def running() -> Any:
        if engine is None:
            raise HTTPException(409, _OFF)
        return engine

    @router.get("/executor", responses={409: {"description": _OFF}})
    async def get_executor() -> ExecutorStatusOut:
        return observe.executor_status(running())

    @router.get(
        "/workflows/{wf_id}/graph",
        responses={
            404: {"description": "no such workflow"},
            409: {"description": _OFF},
        },
    )
    async def get_graph(wf_id: str) -> GraphOut:
        eng = running()
        try:
            return await observe.graph_out(eng, wf_id)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {wf_id}") from exc

    return router
