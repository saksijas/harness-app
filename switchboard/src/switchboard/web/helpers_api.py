"""P2c Task 7: /api/tasks/{id}/helpers, /api/helpers/{id}/text|start|dismiss.

Mounted inside `api_router` (its login and same-origin guards). The list never
carries the brief or the result: both are text an agent wrote (the brief is
the parent's, the result the helper's). `text` returns them, capped, for the
task page to show inside a code block as plain text.

`start` and `dismiss` are the dashboard's twins of the Telegram buttons on an
`implement` proposal: they run the same `proposals.handle_button`, so every
rule (one tap does one thing, a stale tap writes nothing, a draft started or
closed elsewhere is followed) is in one place. A tap that did not do what it
asked answers 409 with Core's plain words.
"""

import re
from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, HTTPException

from switchboard.config import HelperSettings
from switchboard.core.models import agent_title
from switchboard.core.service import Core, NotFound
from switchboard.helpers import check_records, proposals, store  # 028 Task 4
from switchboard.web.models import (
    HelperActedOut,
    HelperOfOut,
    HelperOut,
    HelperTextOut,
)

ID_RE = re.compile(r"^h_[0-9a-f]{12}$")
WANTED = {"start": "started", "dismiss": "dismissed"}
NOTES = {"start": "Started: ", "dismiss": "Dismissed: "}


def helper_rows(core: Core, task_id: str) -> list[HelperOut]:
    """Every request of a parent, oldest first (a refused one has no child)."""
    out: list[HelperOut] = []
    for row in store.for_parent(core.conn, task_id):
        title = None
        if row.child_task_id is not None:
            try:
                title = core.get_task(row.child_task_id).title
            except NotFound:
                title = None
        out.append(
            HelperOut(
                id=row.id,
                kind=row.kind,  # type: ignore[arg-type]
                state=row.state,
                reason=row.reason,
                child_task_id=row.child_task_id,
                child_title=title,
                seen_sha7=row.seen_sha[:7] if row.seen_sha else None,
                created_at=row.created_at,
                # 028 Task 4
                classes=(
                    check_records.class_counts(core.conn, row.id)
                    if row.kind == "test"
                    else None
                ),
            )
        )
    return out


def helper_of(core: Core, task_id: str) -> HelperOfOut | None:
    """Whose helper this task is (the request that made it), or None."""
    got = core.conn.execute(
        "SELECT parent_task_id, kind FROM helper_requests WHERE child_task_id = ?",
        (task_id,),
    ).fetchone()
    if got is None:
        return None
    try:
        parent = core.get_task(got["parent_task_id"])
    except NotFound:
        return None
    return HelperOfOut(
        parent_id=parent.id, parent_title=agent_title(parent), kind=got["kind"]
    )


def detail_extras(core: Core, task_id: str) -> dict[str, Any]:
    """What `TaskDetailOut` adds for helpers."""
    return {
        "helpers": helper_rows(core, task_id),
        "helper_of": helper_of(core, task_id),
    }


def helpers_router(
    core: Core, engine: Any, settings: Callable[[], HelperSettings]
) -> APIRouter:
    """`settings()` is the live `helpers` settings (the caps on the text)."""
    router = APIRouter()

    def known(helper_id: str) -> store.HelperRow:
        row = store.get(core.conn, helper_id) if ID_RE.fullmatch(helper_id) else None
        if row is None:
            raise HTTPException(404, "not found: that helper request")
        return row

    @router.get("/tasks/{task_id}/helpers")
    async def task_helpers(task_id: str) -> list[HelperOut]:
        try:
            core.get_task(task_id)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc
        return helper_rows(core, task_id)

    @router.get("/helpers/{helper_id}/text")
    async def helper_text(helper_id: str) -> HelperTextOut:
        row = known(helper_id)
        caps = settings()
        return HelperTextOut(
            id=row.id,
            brief=row.brief[: caps.brief_cap_chars],
            result=(
                row.result[: caps.result_cap_chars] if row.result is not None else None
            ),
        )

    async def act(helper_id: str, verb: Literal["start", "dismiss"]) -> HelperActedOut:
        row = known(helper_id)
        if row.kind != "implement" or row.child_task_id is None:
            raise HTTPException(404, "not found: that proposal")
        note = await proposals.handle_button(
            engine, proposals.callback(verb, helper_id), via="api"
        )
        now = store.get(core.conn, helper_id)
        state = now.state if now is not None else row.state
        # This tap did it only when it moved a waiting proposal and Core says
        # so ("Started: ...", "Dismissed: ..."); anything else is its plain
        # words as a 409 (already started, already dismissed, not startable).
        if not (
            row.state == store.PROPOSED
            and state == WANTED[verb]
            and note.startswith(NOTES[verb])
        ):
            raise HTTPException(409, note)
        return HelperActedOut(note=note, state=state)

    @router.post("/helpers/{helper_id}/start")
    async def start(helper_id: str) -> HelperActedOut:
        return await act(helper_id, "start")

    @router.post("/helpers/{helper_id}/dismiss")
    async def dismiss(helper_id: str) -> HelperActedOut:
        return await act(helper_id, "dismiss")

    return router
