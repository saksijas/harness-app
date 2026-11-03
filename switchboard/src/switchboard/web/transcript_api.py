"""workspace Task 2: the transcript read API (spec 2026-10-28-workspace-ui
§3) over `run_transcript` (core/transcript.py).

- `GET /runs/{id}/transcript?before=&limit=`: one page, oldest first, paged
  backwards by seq (limit ≤ 200). A tool body over PREVIEW_BYTES comes as
  its first PREVIEW_BYTES with a `body_url`; text always comes whole.
- `GET /runs/{id}/transcript/{seq}/body`: the stored body, text/plain.
- `GET /runs/{id}/transcript/stream`: the per-run SSE stream, the global
  stream's protocol (web/stream.py) over this run's rows (`id: <seq>`),
  plus `event: state` frames with the run's status when it changes. Its
  own pool of slots (the daemon gives it 16).
- **Legacy**: a run with no transcript rows but with timeline events (it ran
  before migration 28) is served from `run.step_prompt`, `run.message`,
  `run.tool` and `run.runtime.tool_result` events, with `legacy: true`;
  the seq is the event id. A run that has said nothing yet is not legacy.

Reads only, on the event loop (short indexed queries, as the stream does).
"""

import json
import re
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse, StreamingResponse

from switchboard.core.models import Event
from switchboard.core.service import Core
from switchboard.web.auth import check_same_origin
from switchboard.web.models import TranscriptEntryOut, TranscriptPage
from switchboard.web.stream import EventStreams, Feed

PREVIEW_BYTES = 16 * 1024
PAGE_MAX = 200
TEXT_KINDS = frozenset({"user", "assistant", "system"})
LEGACY_KINDS = ("run.step_prompt", "run.message", "run.tool", "run.runtime.tool_result")
# `RunManager.send` prefixes a sent message with its source; Core's own
# notes on a run start with "[switchboard] ".
_SOURCE = re.compile(r"\[(operator|orchestrator|core)\] ")
_CORE_NOTE = "[switchboard] "


def body_url(run_id: str, seq: int) -> str:
    return f"/api/runs/{run_id}/transcript/{seq}/body"


def _preview(text: str) -> str:
    """The first PREVIEW_BYTES of `text`, never mid-character."""
    data = text.encode("utf-8")
    cut = PREVIEW_BYTES
    while cut > 0 and data[cut] & 0xC0 == 0x80:
        cut -= 1
    return data[:cut].decode("utf-8")


def entry(
    run_id: str, row: Any, *, url: Callable[[str, int], str] = body_url
) -> TranscriptEntryOut:
    """048 Task 3: `url` makes the body link (an agent session's differs)."""
    body = row["body"]
    big = row["kind"] not in TEXT_KINDS and len(body.encode("utf-8")) > PREVIEW_BYTES
    return TranscriptEntryOut(
        seq=row["seq"],
        at=row["at"],
        kind=row["kind"],
        source=row["source"],
        tool=row["tool"],
        tool_id=row["tool_id"],
        is_error=None if row["is_error"] is None else bool(row["is_error"]),
        body=_preview(body) if big else body,
        body_bytes=row["body_bytes"],
        preview=big,
        body_url=url(run_id, row["seq"]) if big else None,
    )


def _legacy(event: Event) -> TranscriptEntryOut:
    data = event.data
    cols: dict[str, Any] = {"source": None, "tool": None, "tool_id": None}
    cols["is_error"] = None
    if event.kind == "run.step_prompt":
        kind, body, cols["source"] = "user", str(data.get("text") or ""), "step"
    elif event.kind == "run.message":
        text = str(data.get("text") or "")
        if m := _SOURCE.match(text):
            kind, body, cols["source"] = "user", text[m.end() :], m.group(1)
        elif text.startswith(_CORE_NOTE):
            kind, body = "system", text
        else:
            kind, body = "assistant", text
    elif event.kind == "run.tool":
        kind, body = "tool_use", str(data.get("summary") or "")
        cols["tool"], cols["tool_id"] = data.get("tool"), data.get("tool_id")
    else:  # run.runtime.tool_result: an outcome, no output was recorded
        kind, body = "tool_result", ""
        cols["tool_id"], cols["is_error"] = (
            data.get("tool_id"),
            bool(data.get("is_error")),
        )
    return TranscriptEntryOut(
        seq=event.id, at=event.at, kind=kind, body=body,
        body_bytes=len(body.encode("utf-8")), preview=False, body_url=None, **cols,
    )  # fmt: skip


def _has_rows(core: Core, run_id: str) -> bool:
    row = core.conn.execute(
        "SELECT 1 FROM run_transcript WHERE run_id = ? LIMIT 1", (run_id,)
    ).fetchone()
    return row is not None


def _legacy_events(
    core: Core, run_id: str, before: int | None, limit: int
) -> list[Event]:
    marks = ", ".join("?" * len(LEGACY_KINDS))
    rows = core.conn.execute(
        "SELECT * FROM events WHERE subject_type = 'run' AND subject_id = ?"
        f" AND kind IN ({marks}) AND (? IS NULL OR id < ?) ORDER BY id DESC LIMIT ?",
        (run_id, *LEGACY_KINDS, before, before, limit),
    ).fetchall()
    return [Event.from_row(r) for r in reversed(rows)]


def page(core: Core, run_id: str, before: int | None, limit: int) -> TranscriptPage:
    """One page, oldest first; `next_before` is set when older rows may be
    left (a full page)."""
    if not _has_rows(core, run_id):
        if not _legacy_events(core, run_id, None, 1):  # nothing said yet
            return TranscriptPage(entries=[], next_before=None, legacy=False)
        events = _legacy_events(core, run_id, before, limit)
        return TranscriptPage(
            entries=[_legacy(e) for e in events],
            next_before=events[0].id if len(events) == limit else None,
            legacy=True,
        )
    rows = core.conn.execute(
        "SELECT * FROM run_transcript WHERE run_id = ? AND (? IS NULL OR seq < ?)"
        " ORDER BY seq DESC LIMIT ?",
        (run_id, before, before, limit),
    ).fetchall()
    rows = list(reversed(rows))
    full = len(rows) == limit and rows and rows[0]["seq"] > 1
    return TranscriptPage(
        entries=[entry(run_id, r) for r in rows],
        next_before=rows[0]["seq"] if full else None,
        legacy=False,
    )


def run_feed(core: Core, run_id: str) -> Feed:
    """The run's rows for EventStreams, as the page serves them, and its
    status as the state."""

    def fetch(after: int, batch: int) -> list[tuple[int, str]]:
        rows = core.conn.execute(
            "SELECT * FROM run_transcript WHERE run_id = ? AND seq > ?"
            " ORDER BY seq LIMIT ?",
            (run_id, after, batch),
        ).fetchall()
        return [(r["seq"], entry(run_id, r).model_dump_json()) for r in rows]

    def last() -> int:
        row = core.conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM run_transcript WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        return int(row[0])

    def state() -> str:
        return json.dumps({"status": core.get_run(run_id).status})

    return Feed(fetch=fetch, last=last, state=state)


def add_routes(
    router: APIRouter,
    core: Core,
    streams: EventStreams,
    found: Callable[..., Any],
) -> None:
    @router.get("/runs/{run_id}/transcript")
    async def run_transcript(
        run_id: str,
        before: int | None = Query(default=None, ge=1),
        limit: int = Query(default=100, ge=1, le=PAGE_MAX),
    ) -> TranscriptPage:
        found(core.get_run, run_id)
        return page(core, run_id, before, limit)

    @router.get(
        "/runs/{run_id}/transcript/stream",
        # holds one of a few slots: never from a cross-site page
        dependencies=[Depends(check_same_origin)],
        response_class=StreamingResponse,
        responses={200: {"content": {"text/event-stream": {}}}},
    )
    async def run_transcript_stream(
        run_id: str,
        after: int | None = Query(default=None, ge=0),
        last_event_id: str | None = Header(default=None),
    ) -> StreamingResponse:
        found(core.get_run, run_id)
        response = await streams.open(
            streams.cursor(last_event_id, after), run_feed(core, run_id)
        )
        if response is None:
            raise HTTPException(
                503, "too many live streams", headers={"Retry-After": "5"}
            )
        return response

    @router.get(
        "/runs/{run_id}/transcript/{seq}/body",
        response_class=PlainTextResponse,
        responses={200: {"content": {"text/plain": {}}}},
    )
    async def run_transcript_body(run_id: str, seq: int) -> PlainTextResponse:
        found(core.get_run, run_id)
        row = core.conn.execute(
            "SELECT body FROM run_transcript WHERE run_id = ? AND seq = ?",
            (run_id, seq),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "not found: no such transcript entry")
        return PlainTextResponse(row["body"])
