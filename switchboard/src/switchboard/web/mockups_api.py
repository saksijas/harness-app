# mockups Task 4
"""GET /api/mockups/{id}: a design mockup's stored bytes (core/mockups.py).

Mounted inside `api_router` (its Tailscale login guard), with the
same-origin check on the route itself: a page on another site cannot even
load it as an image. SVG and HTML are agent-written and served from the
dashboard's own origin, so every response is a CSP sandbox (an opaque
origin, no script, nothing loaded but inline styles and data: images and
fonts), `nosniff`, and same-origin only (CORP). The dashboard shows SVG and
PNG through <img> (no script, no loads at all) and HTML in an iframe with an
empty `sandbox` attribute; the headers hold for a direct navigation too.
"""

import asyncio
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Response

from switchboard.core import mockups
from switchboard.core.models import Mockup
from switchboard.core.service import Core, NotFound
from switchboard.web.auth import check_same_origin
from switchboard.web.models import MockupOut

CSP = (
    "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:;"
    " font-src data:; frame-ancestors 'self'"
)
TYPES = {
    "png": "image/png",
    "svg": "image/svg+xml",
    "html": "text/html; charset=utf-8",
}
HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "private, max-age=3600",
}


def mockup_out(row: Mockup) -> MockupOut:
    return MockupOut(
        id=row.id,
        name=row.name,
        kind=row.kind,  # type: ignore[arg-type]
        question=row.slot_q,
        option=row.slot_o,
        problem=row.problem,
    )


def mockups_router(core: Core, root: Callable[[], Path]) -> APIRouter:
    router = APIRouter()

    @router.get(
        "/mockups/{mockup_id}",
        dependencies=[Depends(check_same_origin)],
        response_class=Response,
        responses={
            200: {"content": {v.split(";")[0]: {} for v in TYPES.values()}},
            404: {"description": "unknown, or a mockup that was never read"},
            410: {"description": "the stored copy is missing or changed"},
        },
    )
    async def get_mockup(mockup_id: str) -> Response:
        try:
            row = core.get_mockup(mockup_id)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {mockup_id[:40]}") from exc
        if row.problem is not None or row.kind not in TYPES:
            raise HTTPException(404, f"mockup {row.id} was not copied: {row.problem}")
        try:
            data = await asyncio.to_thread(mockups.read_verified, root(), row)
        except mockups.Unverified as exc:
            raise HTTPException(410, str(exc)) from exc
        return Response(
            content=data,
            media_type=TYPES[row.kind],
            headers={
                **HEADERS,
                "Content-Disposition": f"inline; filename*=UTF-8''{quote(row.name)}",
            },
        )

    return router


# end mockups Task 4
