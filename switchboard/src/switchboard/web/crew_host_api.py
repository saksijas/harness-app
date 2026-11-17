"""088 T15: the hosted crew loops' controls.

- `POST /crew-platform/host/{pause|stop|resume}` -> `{state}`, as the
  operator via the web. `stop` stops every live crew loop (code `off`).
  404 for another action, 409 while crew_platform is off.

Its own router because `web/crew_platform_api.py` lives on `088/crew-inbox`;
it moves there when the branches merge. Mounted inside `api_router`: the
login and same-origin guards apply.
"""

from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from switchboard.core import crew_host


class CrewHostOut(BaseModel):
    state: Literal["running", "paused", "stopped"]


def crew_host_router(manager: Any) -> APIRouter:
    router = APIRouter()

    @router.post("/crew-platform/host/{action}")
    async def control(action: str) -> CrewHostOut:
        if action not in ("pause", "stop", "resume"):
            raise HTTPException(404, "No such crew host control.")
        if not manager.config.settings.crew_platform.enabled:
            raise HTTPException(
                409, "crew_platform is off (crew_platform.enabled: false)."
            )
        core = manager.core
        if action == "pause":
            crew_host.pause(core, by="operator", via="web")
        elif action == "stop":
            await crew_host.stop_now(core, manager, by="operator", via="web")
        else:
            crew_host.resume(core, by="operator", via="web")
        return CrewHostOut(state=crew_host.state(core))

    return router
