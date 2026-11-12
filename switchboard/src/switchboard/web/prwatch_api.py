"""P2 Task 4: /api/pr-watches, the PR watcher's operator API.

Mounted inside `api_router` (its Tailscale and same-origin guards). Every
rule is in `prwatch.actions`, the one place the CLI and the Telegram buttons
use too; this file maps its refusals to status codes (422 a bad URL, 404 an
unknown watch, 409 a state that does not allow the action).
"""

import contextlib  # 081
import json
from typing import TYPE_CHECKING, Any, Literal  # 072: Any, Literal

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import PlainTextResponse  # 081
from pydantic import BaseModel, ConfigDict, Field

from switchboard.core import e2e_proof  # 072
from switchboard.core.service import Core
from switchboard.prwatch import (  # 071; 081: ci_watch
    actions,
    ci_watch,
    merge_lane,
    poller,
    store,
)
from switchboard.web.models import (
    MergeOut,  # 071
    PrStackRowOut,  # stacked PRs
    PrWatchLineOut,
)

if TYPE_CHECKING:
    from switchboard.web.stage_reads import StageReads  # P2e Task 5 fix round 1
    from switchboard.workflow.engine import DeliveryEngine


class PrWatchOut(BaseModel):
    id: str
    url: str
    slug: str
    number: int
    task_id: str | None
    state: str
    stop_reason: str | None
    pr_state: str | None
    checks: str
    open_comments: int
    last_error: str | None
    judge_error: str | None
    next_poll_at: str
    # P2e Task 4: the PR row's check counts (see `check_counts`)
    checks_passed: int = 0
    checks_failing: int = 0
    checks_total: int = 0
    # end P2e Task 4
    # 072: the E2E proof stage (None: the repo has no `e2e`)
    e2e: "E2eOut | None" = None
    # end 072
    # 071: the merge lane (the head the operator presses, the latest press)
    head_sha: str | None = None
    merge_allowed: bool = False
    merge: MergeOut | None = None
    # end 071


# 072: the watch card's E2E block (core/e2e_proof.status)
class E2eOut(BaseModel):
    state: Literal[
        "none", "running", "checking_baseline", "confirmed", "not_confirmed",
        "pre_existing", "blocked",
    ]  # fmt: skip
    text: str  # Core's words (an agent's reason is escaped and cut)
    task_id: str | None  # the latest proof run's task
    head_sha: str | None
    evidence_url: str | None  # its screenshots on the evidence branch
    fix_task_id: str | None  # the fix task it sent the defect to
    can_start: bool
    why_not: str | None  # what clears it when it cannot start


class E2eStartedOut(BaseModel):
    task_id: str
    title: str


# end 072

# 081: the CI watcher's table (prwatch/ci_watch.view)
class CiLogOut(BaseModel):
    saved: bool
    step: str | None
    note: str | None
    bytes: int | None
    tests: list[str]
    tail: list[str]


class CiCheckOut(BaseModel):
    name: str
    base: str
    bucket: str
    kind: str
    link: str | None
    ignored: bool
    hold: bool
    approved: bool
    flips: int
    gone: bool
    log: CiLogOut | None


class CiApprovalOut(BaseModel):
    name: str
    workflow_id: str | None
    ok: bool
    status: str
    error: str | None
    at: str


class CiOut(BaseModel):
    enabled: bool
    watching: bool  # false: merged, closed, parked or stopped
    state: str | None
    head_sha: str | None
    polled_at: str | None
    note: str | None
    rows: list[CiCheckOut]
    approvals: list[CiApprovalOut]


# end 081


PrWatchOut.model_rebuild()  # 072, 081


class NewPrWatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(max_length=300)


# 071
class MergeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")


# end 071


class FixedOut(BaseModel):
    task_id: str
    title: str


# P2e Task 4
def check_counts(w: store.WatchRow) -> dict[str, int]:
    """The judged checks of the watch's last read (`checks_json`, a list of
    [name, bucket]): how many passed, how many failed or were cancelled, and
    the total without the skipped ones."""
    try:
        rows = json.loads(w.checks_json or "[]")
    except ValueError:
        rows = []
    buckets = [r[1] for r in rows if isinstance(r, list) and len(r) == 2]
    return {
        "checks_passed": buckets.count("pass"),
        "checks_failing": sum(b in ("fail", "cancel") for b in buckets),
        "checks_total": sum(b != "skipping" for b in buckets),
    }


def _out_of(
    core: Core, w: store.WatchRow, settings=None, config: Any = None
) -> "PrWatchOut":
    # 071: the merge fields need the live settings
    extra = merge_lane.view(core, settings, w) if settings is not None else {}
    # 072: the E2E block, when the daemon's config is at hand
    e2e = e2e_proof.status(core, config, w) if config is not None else None
    return PrWatchOut(**actions.row(core, w), **check_counts(w), **extra, e2e=e2e)


# end P2e Task 4


def _fail(exc: actions.ActionError) -> HTTPException:
    return HTTPException(exc.status, str(exc))


def prwatch_router(
    core: Core, engine: "DeliveryEngine | None", settings, config: Any = None
) -> APIRouter:
    """`settings` is a callable returning the live `PrWatchSettings`;
    `config` (072) one returning the daemon's Config, for the E2E block."""
    router = APIRouter()

    def _out(core: Core, w: store.WatchRow, settings=None) -> PrWatchOut:  # 072
        return _out_of(core, w, settings, config() if config is not None else None)

    def out(watch_id: str) -> PrWatchOut:
        try:
            w = actions.watch_or_gone(core, watch_id)
            return _out(core, w, settings())  # P2e Task 4; 071
        except actions.ActionError as exc:
            raise _fail(exc) from exc

    @router.get("/pr-watches")
    async def list_watches(all: bool = False) -> list[PrWatchOut]:
        if all:
            rows = [
                store.WatchRow.from_row(r)
                for r in core.conn.execute(
                    "SELECT * FROM pr_watches ORDER BY created_at, rowid"
                )
            ]
        else:
            rows = store.live_watches(core.conn)
        return [_out(core, w, settings()) for w in rows]  # P2e Task 4; 071

    @router.post(
        "/pr-watches",
        status_code=201,
        responses={
            200: {"description": "already watched"},
            422: {"description": "bad URL"},
        },
    )
    async def start(body: NewPrWatchIn, response: Response) -> PrWatchOut:
        try:
            watch, new = actions.watch(core, settings(), body.url)
        except actions.ActionError as exc:
            raise _fail(exc) from exc
        if not new:
            response.status_code = 200
        return _out(core, watch, settings())  # P2e Task 4; 071

    @router.post("/pr-watches/{watch_id}/stop")
    async def stop(watch_id: str) -> PrWatchOut:
        try:
            actions.stop(core, watch_id)
        except actions.ActionError as exc:
            raise _fail(exc) from exc
        return out(watch_id)

    @router.post("/pr-watches/{watch_id}/rewatch")
    async def rewatch(watch_id: str) -> PrWatchOut:
        try:
            actions.rewatch(core, watch_id)
        except actions.ActionError as exc:
            raise _fail(exc) from exc
        return out(watch_id)

    @router.post("/pr-watches/{watch_id}/check")
    async def check(watch_id: str) -> PrWatchOut:
        """Poll now (a parked or stopped watch is refused)."""
        try:
            w = actions.live_or_stopped(core, watch_id)
            if w.state == "parked":
                raise actions.ActionError(
                    "This watch is paused after errors; re-watch it first."
                )
            await poller.poll_one(core, watch_id, now=core.clock(), force=True)
        except actions.ActionError as exc:
            raise _fail(exc) from exc
        except LookupError as exc:  # no GitHub login: the watcher is off
            raise HTTPException(409, str(exc)) from exc
        return out(watch_id)

    # 071: the operator's Merge press (Core carries it in) and its cancel
    @router.post(
        "/pr-watches/{watch_id}/merge",
        status_code=201,
        responses={200: {"description": "the same press, already under way"}},
    )
    async def merge(watch_id: str, body: MergeIn, response: Response) -> PrWatchOut:
        try:
            _, new = merge_lane.press(core, settings(), watch_id, body.head_sha)
        except actions.ActionError as exc:
            raise _fail(exc) from exc
        if not new:
            response.status_code = 200
        return out(watch_id)

    @router.post("/pr-watches/{watch_id}/merge/cancel")
    async def merge_cancel(watch_id: str) -> PrWatchOut:
        try:
            merge_lane.cancel(core, watch_id)
        except actions.ActionError as exc:
            raise _fail(exc) from exc
        return out(watch_id)

    # end 071

    # 081: the CI table, a saved log, and Re-watch (logs and holds again)
    @router.get("/pr-watches/{watch_id}/ci")
    async def ci(watch_id: str) -> CiOut:
        try:
            actions.watch_or_gone(core, watch_id)
        except actions.ActionError as exc:
            raise _fail(exc) from exc
        return CiOut(**ci_watch.view(core, watch_id))

    @router.get(
        "/pr-watches/{watch_id}/ci/log",
        response_class=PlainTextResponse,
        responses={404: {"description": "no saved log"}},
    )
    async def ci_log(watch_id: str, name: str = Query(max_length=200)) -> str:
        text = ci_watch.log_text(core, watch_id, name)
        if text is None:
            raise HTTPException(404, "No saved log for that check.")
        return PlainTextResponse(text, headers={"X-Content-Type-Options": "nosniff"})

    @router.post("/pr-watches/{watch_id}/ci/rewatch")
    async def ci_rewatch(watch_id: str) -> CiOut:
        """Logs and holds of the head are tried again; a paused watch is
        watched again; then one pass runs (when the watcher is running)."""
        try:
            actions.watch_or_gone(core, watch_id)
        except actions.ActionError as exc:
            raise _fail(exc) from exc
        if not ci_watch.reset(core, watch_id):
            raise HTTPException(409, actions.STOPPED)
        # the watcher is off (LookupError): the reset waits for its next pass
        with contextlib.suppress(LookupError):
            await poller.poll_one(core, watch_id, now=core.clock(), force=True)
        return CiOut(**ci_watch.view(core, watch_id))

    # end 081

    @router.post("/pr-watches/{watch_id}/fix")
    async def fix(watch_id: str) -> FixedOut:
        """Send the open comments (and failed checks) to a builder."""
        if engine is None:
            raise HTTPException(409, actions.NO_ENGINE)
        try:
            task_id = await actions.send_to_builder(engine, watch_id)
        except actions.ActionError as exc:
            raise _fail(exc) from exc
        return FixedOut(task_id=task_id, title=actions.title_of(core, task_id))

    # 072: the E2E button (spec 2026-11-11-072 D4)
    @router.post("/pr-watches/{watch_id}/e2e")
    async def e2e(watch_id: str) -> E2eStartedOut:
        """Walk the PR head in a browser on a fresh app DB."""
        try:
            task_id = await e2e_proof.start(core, watch_id, by="operator")
        except e2e_proof.E2eRefused as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        return E2eStartedOut(task_id=task_id, title=actions.title_of(core, task_id))

    # end 072

    return router


def watch_line(
    core: Core,
    task_id: str,
    reads: "StageReads | None" = None,
    settings=None,  # 071: the live PrWatchSettings (None: no merge fields)
) -> PrWatchLineOut | None:
    """The task card's one-line watch (None when the task has none). P2e Task 5
    fix round 1: `reads` is a preloaded StageReads for a list of tasks."""
    from switchboard.web.stage_reads import StageReads

    rd = reads or StageReads(core)
    w = rd.watch_for_task(task_id)
    if w is None:
        return None
    return PrWatchLineOut(
        id=w.id,
        state=w.state,
        checks=w.checks,
        open_comments=rd.open_comments(w.id),
        judge_error=rd.judge_note(w.id),
        slug=w.slug,
        number=w.number,
        url=w.url,
        # P2e Task 4
        stop_reason=w.stop_reason,
        pr_state=w.pr_state,
        **check_counts(w),
        # end P2e Task 4
        # 071
        **(merge_lane.view(core, settings, w) if settings is not None else {}),
    )


# stacked PRs Task 5
def pr_stack_out(core: Core, task_id: str) -> list[PrStackRowOut] | None:
    """A composed task's recorded PR stack, bottom first, each with its
    watch's state (None when the task is not composed or has no row)."""
    from switchboard.compose import records

    if not records.is_composed(core, task_id):
        return None
    out = []
    for p in records.pr_rows(core, task_id):
        w = store.watch_for_pr(core.conn, *_slug_number(p.url)) if p.number else None
        row = PrStackRowOut(
            position=p.position, number=p.number, url=p.url, head=p.head,
            base=p.base, draft=bool(p.draft),
            watch_state=w.state if w is not None else None,
        )  # fmt: skip
        out.append(row)
    return out or None


def _slug_number(url: str) -> tuple[str, int]:
    from switchboard.prwatch import gh_reads

    return gh_reads.parse_pr_url(url)


# end stacked PRs Task 5
