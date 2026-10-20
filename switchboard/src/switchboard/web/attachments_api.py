"""attachments Task 2: /api/attachments, the chat's file uploads.

Mounted inside `api_router` (its login and same-origin guards).

- `POST /api/attachments?name=<file name>` takes the file as the raw body
  (never multipart: Starlette would spool an oversized multipart body to disk
  before this handler saw it). A Content-Length over the cap is a 413 at once;
  the stream is counted too, so a lying or missing header is a 413 as well.
  Every upload first sweeps staged files older than a day.
- `GET /api/attachments/{id}` serves a sniffed raster image inline with its
  type; everything else (HTML and SVG included) as an
  `application/octet-stream` download. Every response is `nosniff` with a
  `sandbox` CSP, so a stored file never runs on the dashboard's origin.
- `DELETE /api/attachments/{id}` forgets a staged upload; 409 once sent.
"""

import asyncio
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request, Response

from switchboard.core import attachments
from switchboard.core.models import Attachment
from switchboard.core.service import AttachmentSent, Core, NotFound
from switchboard.web.models import AttachmentOut

SAFE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "sandbox; default-src 'none'",
    "Cache-Control": "private, max-age=3600",
}
_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "application/octet-stream": {
                "schema": {"type": "string", "format": "binary"}
            }
        },
    }
}


def attachment_out(row: Attachment) -> AttachmentOut:
    return AttachmentOut(
        id=row.id,
        name=row.name,
        media_type=row.media_type,
        kind=row.kind,  # type: ignore[arg-type]
        size=row.size,
    )


def _disposition(kind: str, name: str) -> str:
    ascii_name = name.encode("ascii", "replace").decode().replace('"', "_")
    ascii_name = ascii_name.replace("?", "_").replace("\\", "_")
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"


def attachments_router(core: Core, root: Callable[[], Path]) -> APIRouter:
    router = APIRouter()

    def found(att_id: str) -> Attachment:
        try:
            return core.get_attachment(att_id)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {att_id[:40]}") from exc

    @router.post(
        "/attachments",
        status_code=201,
        openapi_extra=_BODY,
        responses={413: {"description": "over 20 MB"}},
    )
    async def upload(
        request: Request, name: str = Query(min_length=1, max_length=1000)
    ) -> AttachmentOut:
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > attachments.MAX_BYTES:
            raise HTTPException(413, attachments.TOO_LARGE)
        await attachments.sweep_staged(core, root(), core.clock())
        try:
            stored = await attachments.write_stream(
                root(), name, request.stream(), request.headers.get("content-type")
            )
        except attachments.TooLarge as exc:
            raise HTTPException(413, str(exc)) from exc
        try:
            row = core.stage_attachment(stored)
        except BaseException:
            await asyncio.to_thread(attachments.discard, root(), stored.id)
            raise
        return attachment_out(row)

    @router.get(
        "/attachments/{att_id}",
        response_class=Response,
        responses={
            200: {"content": {"application/octet-stream": {}, "image/*": {}}},
            404: {},
            410: {"description": "the stored file is missing or changed"},
        },
    )
    async def download(att_id: str) -> Response:
        row = found(att_id)
        try:
            data = await asyncio.to_thread(attachments.read_verified, root(), row)
        except attachments.Unverified as exc:
            raise HTTPException(410, str(exc)) from exc
        inline = row.kind == "image" and row.media_type in attachments.RASTER
        return Response(
            content=data,
            media_type=row.media_type if inline else attachments.OCTET,
            headers={
                **SAFE_HEADERS,
                "Content-Disposition": _disposition(
                    "inline" if inline else "attachment", row.name
                ),
            },
        )

    @router.delete(
        "/attachments/{att_id}",
        status_code=204,
        response_class=Response,
        responses={404: {}, 409: {"description": "already sent"}},
    )
    async def delete(att_id: str) -> Response:
        try:
            core.delete_staged(att_id)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {att_id[:40]}") from exc
        except AttachmentSent as exc:
            raise HTTPException(409, "this file was already sent") from exc
        await asyncio.to_thread(attachments.discard, root(), att_id)
        return Response(status_code=204)

    return router
