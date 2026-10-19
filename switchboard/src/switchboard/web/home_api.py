"""P2e Task 5: Home (`GET /api/home`) and the Tasks list (`GET /api/task-list`).

Home answers four questions (UI review §1.2, §3.4): what needs me (the
Inbox's Needs-you items, `sb/inbox.py` stays the source, with its snooze and
clear), what is moving (open tasks with their stage, the top 5 and a count),
what is ready (delivered tasks whose PR watch is open, with the PR row's
data) and whether anything is out of quota (one capacity row per account).

The Tasks list puts every task in one section: Needs you, Moving, Snoozed or
Done. A task settles to Done only by a manual Done (or Cancel), or when its
PR merges or closes; never while it has an open decision. Snooze, pin and
"move to top" are events on subject type "tasklist" whose subject id is the
task id (no table, no migration), like the Inbox's own snoozes.

Mounted inside `api_router`, so every route has its login and same-origin
guards. Home is cached for 5 seconds, and only while no new event was
written: a snooze, an answer or a run step ends the cache at once.
"""

import json
import time
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from switchboard import attention_store, inbox  # Pair Task 5
from switchboard.core.capacity_view import capacity_dicts
from switchboard.core.models import Task
from switchboard.core.service import Core
from switchboard.web.models import (
    AccountCapacityOut,
    HelperOfOut,  # P2c Task 7 fix round 1
    InboxItemOut,
    InboxOkOut,
    PrWatchLineOut,
    SnoozedOut,
    SnoozeIn,
    TaskOut,
)
from switchboard.web.prwatch_api import watch_line
from switchboard.web.stage_reads import PreloadedReads  # P2e Task 5 fix round 1
from switchboard.web.task_stage import task_out

CACHE_S = 5.0
MOVING_TOP = 5
DONE_MAX = 50
SNOOZE_MAX = timedelta(days=7)
SUBJECT = "tasklist"

Section = Literal["needs_you", "moving", "snoozed", "done"]
# The stage reasons (web/task_stage.py) that wait on the operator, and the
# ones that are settled. Everything else is moving.
NEEDS = frozenset(
    {"plan_gate", "question", "cap", "budget", "stalled", "error", "checks_failing"}
)
SETTLED = frozenset({"merged", "closed", "done", "manual", "cancelled"})
READY = frozenset({"watching"})
CLOSED_STATUSES = ("done", "cancelled")


# Pair Task 5
class MovingOut(TaskOut):
    """A Moving row: the task, the open Deliver step ("Plan", "Build",
    "Review", ...), the correction cycle while that step is a build or a
    review, how long the step has been open, and whether the task has news."""

    step: str | None = None
    cycle: int | None = None
    age_seconds: int = 0
    unread: bool = False


# end Pair Task 5


class ReadyOut(BaseModel):
    task: TaskOut
    pr: PrWatchLineOut


class HomeCountsOut(BaseModel):
    needs_you: int
    moving: int
    ready: int
    snoozed: int
    done: int


class HomeOut(BaseModel):
    needs_you: list[InboxItemOut]
    # fix round 1: tasks that need you with no Inbox item (a PR's failing checks)
    needs_you_tasks: list[TaskOut]
    moving: list[MovingOut]  # Pair Task 5
    ready: list[ReadyOut]
    # The Inbox's other items (a finished turn, a stack review, a delivery
    # with no open watch, a paused run): shown under Ready, clearable.
    review: list[InboxItemOut]
    capacity: list[AccountCapacityOut]
    counts: HomeCountsOut


class TaskRowOut(BaseModel):
    task: TaskOut
    # P2c Task 7 fix round 1 (Ruling R11): set for a helper's child task that
    # is collapsed under its parent (a review, research or test helper, or an
    # implement draft that has not started); the Tasks list nests it and Home
    # leaves it out. A started implement delivery has none: it shows normally.
    helper_of: HelperOfOut | None = None
    section: Section
    pinned: bool
    snoozed_until: str | None
    pr: PrWatchLineOut | None
    unread: bool = False  # Pair Task 5: news since the operator last looked


class TaskListOut(BaseModel):
    rows: list[TaskRowOut]
    # Done is capped at DONE_MAX rows; this is how many there are.
    done_count: int


# --- the shelf: snooze, pin and top, folded from events ------------------------------


class _Shelf:
    def __init__(self) -> None:
        self.snoozed_until: datetime | None = None
        self.snoozed_at: datetime | None = None
        self.pinned_at: str | None = None
        self.top_at: str | None = None
        # A manual Done of a task already closed (a delivery whose PR is
        # still open): settled until an Undo.
        self.settled = False


def _when(text: str) -> datetime:
    return inbox._when(text)


def _shelves(core: Core, task_id: str | None = None) -> dict[str, _Shelf]:
    out: dict[str, _Shelf] = {}
    sql = "SELECT subject_id, kind, at, data_json FROM events WHERE subject_type = ?"
    args: tuple[str, ...] = (SUBJECT,)
    if task_id is not None:
        sql, args = sql + " AND subject_id = ?", (SUBJECT, task_id)
    rows = core.conn.execute(sql + " ORDER BY id", args)
    for row in rows:
        s = out.setdefault(row["subject_id"], _Shelf())
        kind = row["kind"]
        if kind == "tasklist.snoozed":
            data = json.loads(row["data_json"] or "{}")
            s.snoozed_until, s.snoozed_at = _when(data["until"]), _when(row["at"])
        elif kind == "tasklist.woken":
            s.snoozed_until = s.snoozed_at = None
        elif kind == "tasklist.pinned":
            s.pinned_at = row["at"]
        elif kind == "tasklist.unpinned":
            s.pinned_at = None
        elif kind == "tasklist.top":
            s.top_at = row["at"]
        elif kind in ("tasklist.settled", "tasklist.unsettled"):
            s.settled = kind == "tasklist.settled"
    return out


# P2c Task 7 fix round 1 (Ruling R11)
# The children that are not top-level tasks: every read-only helper's task, and
# an implement draft until the operator starts it (or after it was dismissed).
HELPER_CHILD_SQL = (
    "SELECT h.child_task_id FROM helper_requests h"
    " LEFT JOIN tasks t ON t.id = h.child_task_id"
    " WHERE h.child_task_id IS NOT NULL"
    " AND (h.kind != 'implement' OR h.state IN ('dismissed', 'refused')"
    # P2c final fix: keyed on the draft task's own status, so a draft started
    # from its own page (the request still `proposed`) is a normal task.
    "      OR t.status IN ('draft', 'cancelled'))"
)


def helper_children(core: Core) -> dict[str, HelperOfOut]:
    """child task id -> whose helper it is, for the collapsed children."""
    from switchboard.web.helpers_api import helper_of

    out: dict[str, HelperOfOut] = {}
    for r in core.conn.execute(HELPER_CHILD_SQL).fetchall():
        of = helper_of(core, r["child_task_id"])
        if of is not None:
            out[r["child_task_id"]] = of
    return out


# end P2c Task 7 fix round 1


# --- sections ------------------------------------------------------------------------


class _Board:
    """Every task's row, read once (one batch of queries). Open tasks are all
    read; a closed task only when its PR watch is still live (a delivery
    closes its task `done` when the PR opens, but it is not settled until
    the PR merges or closes) or when it is among the newest DONE_MAX."""

    def __init__(self, core: Core, now: datetime) -> None:
        self.now = now
        self._key: dict[str, tuple[int, str, str, int]] = {}
        shelves = _shelves(core)
        open_ids = inbox.open_task_ids(core, now=now)
        self.open_ids = open_ids  # fix round 2: Home leaves these to the Inbox
        rows = core.conn.execute(
            "SELECT t.*, t.rowid AS _rowid, EXISTS (SELECT 1 FROM pr_watches w"
            " WHERE w.task_id = t.id AND w.state != 'stopped') AS _watched"
            " FROM tasks t ORDER BY t.created_at DESC, t.rowid DESC"
        ).fetchall()
        closed_seen = 0
        picked: list[tuple[Task, int]] = []
        for r in rows:
            data = {k: r[k] for k in r.keys() if not k.startswith("_")}  # noqa: SIM118
            closed = data["status"] in CLOSED_STATUSES
            if closed:
                closed_seen += 1
                if not r["_watched"] and closed_seen > DONE_MAX:
                    continue
            picked.append((Task(**data), r["_rowid"]))
        origins = core.task_origins([t.id for t, _ in picked])
        # fix round 1: one query per table, not per task; fix round 2: only
        # the rows of the picked tasks
        reads = PreloadedReads(core, [t.id for t, _ in picked])
        self.rows: list[TaskRowOut] = []
        collapsed = helper_children(core)  # P2c Task 7 fix round 1 (R11)
        for t, rowid in picked:
            t = replace(t, origin=origins.get(t.id))
            out = TaskOut(**task_out(core, t, reads))
            shelf = shelves.get(t.id) or _Shelf()
            reason = out.stage.reason if out.stage else None
            pr = watch_line(core, t.id, reads)
            live_watch = pr is not None and pr.state != "stopped"
            section = self._section(t, reason, t.id in open_ids, shelf, live_watch)
            self.rows.append(
                TaskRowOut(
                    task=out,
                    helper_of=collapsed.get(t.id),  # P2c Task 7 fix round 1 (R11)
                    section=section,
                    pinned=shelf.pinned_at is not None,
                    snoozed_until=(
                        shelf.snoozed_until.isoformat()
                        if section == "snoozed" and shelf.snoozed_until
                        else None
                    ),
                    pr=pr,
                )
            )
            self._key[t.id] = (
                1 if shelf.pinned_at else 0,
                shelf.pinned_at or "",
                max(shelf.top_at or "", t.created_at),
                rowid,
            )
        self.rows.sort(key=lambda r: self._key[r.task.id], reverse=True)
        done = [r for r in self.rows if r.section == "done"][:DONE_MAX]
        keep = {id(r) for r in done}
        self.rows = [r for r in self.rows if r.section != "done" or id(r) in keep]

    def _section(
        self,
        task: Task,
        reason: str | None,
        open_decision: bool,
        shelf: _Shelf,
        live_watch: bool,
    ) -> Section:
        if open_decision or reason in NEEDS:
            base: Section = "needs_you"
        elif (
            reason in SETTLED
            or shelf.settled
            or (task.status in CLOSED_STATUSES and not live_watch)
        ):
            return "done"
        else:
            base = "moving"
        if shelf.snoozed_until is not None and shelf.snoozed_until > self.now:
            return "snoozed"
        return base

    def section(self, name: Section) -> list[TaskRowOut]:
        return [r for r in self.rows if r.section == name]


# Pair Task 5
def _moving_row(core: Core, t: TaskOut, now: datetime, unread: set[str]) -> MovingOut:
    from switchboard.core import stalls
    from switchboard.workflow import records

    step: str | None = None
    cycle: int | None = None
    age = 0
    wf = records.workflow_for_task(core, t.id)
    open_ = records.open_step(core, wf.id) if wf is not None else None
    if wf is not None and open_ is not None:
        step = stalls.step_label(open_.kind)
        if open_.kind in ("build", "review"):
            cycle = wf.cycles_used
        since = _when(open_.started_at or open_.created_at)
        age = max(0, int((now - since).total_seconds()))
    return MovingOut(
        **t.model_dump(),
        step=step,
        cycle=cycle,
        age_seconds=age,
        unread=t.id in unread,
    )


# end Pair Task 5


def _manual(task: TaskOut) -> bool:
    """A task with no workflow: its run's turn ending waits on the operator."""
    return task.stage is not None and task.stage.kind == "manual"


def _task_or_404(core: Core, task_id: str) -> None:
    row = core.conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "That task is gone.")


# --- the router ----------------------------------------------------------------------


def _done_count(core: Core, board: "_Board") -> int:
    """Done, counted in SQL: every closed task, less the closed ones the board
    put in another section (a delivery whose PR is open), plus the open ones
    it settled (a merge before the task closed)."""
    marks = ",".join("?" for _ in CLOSED_STATUSES)
    closed = int(
        core.conn.execute(
            f"SELECT COUNT(*) AS n FROM tasks WHERE status IN ({marks})"
            f" AND id NOT IN ({HELPER_CHILD_SQL})",  # P2c Task 7 fix round 1 (R11)
            CLOSED_STATUSES,
        ).fetchone()["n"]
    )
    elsewhere = sum(
        1
        for r in board.rows
        if r.task.status in CLOSED_STATUSES
        and r.section != "done"
        and r.helper_of is None
    )
    settled_open = sum(
        1
        for r in board.rows
        if r.task.status not in CLOSED_STATUSES
        and r.section == "done"
        and r.helper_of is None
    )
    return closed - elsewhere + settled_open


def home_router(core: Core) -> APIRouter:
    router = APIRouter()
    cache: dict[str, Any] = {"event": None, "at": 0.0, "out": None}

    def build_home() -> HomeOut:
        now = core.clock()
        items = inbox.inbox_items(core, now=now)
        board = _Board(core, now)
        # P2c Task 7 fix round 1 (R11): collapsed helper children are no
        # top-level row on Home (a pending draft is a Needs-you decision)
        top = [r for r in board.rows if r.helper_of is None]
        ready = [
            ReadyOut(task=r.task, pr=r.pr)
            for r in top
            if r.section == "moving"
            and r.pr is not None
            and r.task.stage is not None
            and r.task.stage.reason in READY
        ]
        ready_ids = {r.task.id for r in ready}
        # P2e final fix: a manual task whose run finished its turn is listed
        # once, under Ready (its "finished" item), not under Moving as well. A
        # workflow task keeps moving (the engine starts its next step).
        finished = {
            i.task_id
            for i in items
            if i.kind == "finished" and i.section != "needs_you" and i.task_id
        }
        # P2c x P2e: over `top` (R11: no collapsed helper children)
        moving = [
            r.task
            for r in top
            if r.section == "moving"
            and r.task.id not in ready_ids
            and not (r.task.id in finished and _manual(r.task))
        ]
        # end P2e final fix
        needs = [i for i in items if i.section == "needs_you"]
        # fix round 1: a task that needs you with no Inbox item of its own
        # (a PR whose checks fail) is on Home too, and counted.
        # fix round 2: a task with an open Inbox item (shown, snoozed or
        # cleared) is the Inbox's to show; never a second row for it here.
        asked = {i.task_id for i in needs if i.task_id} | board.open_ids
        needs_tasks = [
            r.task for r in top if r.section == "needs_you" and r.task.id not in asked
        ]
        # A delivery's "PR ready" item has no place once its task has a ready
        # row, needs you, or is done (merged or closed).
        placed = (
            ready_ids
            | {t.id for t in needs_tasks}
            | {r.task.id for r in top if r.section == "done"}
        )
        review = [
            i
            for i in items
            if i.section != "needs_you"
            and not (i.kind == "delivery" and i.task_id in placed)
        ]
        return HomeOut(
            needs_you=[InboxItemOut(**asdict(i)) for i in needs],
            needs_you_tasks=needs_tasks,
            moving=[  # Pair Task 5
                _moving_row(core, t, now, attention_store.unread_tasks(core))
                for t in moving[:MOVING_TOP]
            ],
            ready=ready,
            review=[InboxItemOut(**asdict(i)) for i in review],
            capacity=capacity_dicts(core, now),  # type: ignore[arg-type]
            counts=HomeCountsOut(
                needs_you=len(needs) + len(needs_tasks),
                moving=len(moving),
                ready=len(ready) + len(review),
                snoozed=len([r for r in top if r.section == "snoozed"]),
                done=_done_count(core, board),
            ),
        )

    # fix round 2 (Ruling R8): SQLite stays on the event-loop thread (the
    # connection is shared, unlocked, and the loop holds BEGIN IMMEDIATE
    # transactions), so these are `async def`; the board is query-flat.
    @router.get("/home")
    async def home() -> HomeOut:
        event = core.last_event_id()
        fresh = time.monotonic() - cache["at"] < CACHE_S
        if cache["out"] is not None and cache["event"] == event and fresh:
            return cache["out"]
        out = build_home()
        cache.update(event=event, at=time.monotonic(), out=out)
        return out

    @router.get("/task-list")
    async def task_list() -> TaskListOut:
        board = _Board(core, core.clock())
        # Pair Task 5
        unread = attention_store.unread_tasks(core)
        rows = [
            r.model_copy(update={"unread": r.task.id in unread}) for r in board.rows
        ]
        return TaskListOut(rows=rows, done_count=_done_count(core, board))
        # end Pair Task 5

    @router.post("/task-list/{task_id}/snooze")
    async def snooze(task_id: str, body: SnoozeIn) -> SnoozedOut:
        _task_or_404(core, task_id)
        now = core.clock()
        if body.until <= now:
            raise HTTPException(422, "until is in the past")
        until = min(body.until, now + SNOOZE_MAX)
        core.record_event(SUBJECT, task_id, "tasklist.snoozed", until=until.isoformat())
        return SnoozedOut(until=until.isoformat())

    def changes(kind: str, task_id: str) -> bool:
        """Whether the verb changes anything (a no-op records nothing). A
        manual Done is refused (409) unless the task is closed: an open task
        is closed with POST /api/tasks/{id}/close."""
        shelf = _shelves(core, task_id).get(task_id) or _Shelf()
        if kind == "settled":
            row = core.conn.execute(
                "SELECT status FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row["status"] not in CLOSED_STATUSES:
                raise HTTPException(409, "This task is still open: close it instead.")
            return not shelf.settled
        if kind == "unsettled":
            return shelf.settled
        if kind == "pinned":
            return shelf.pinned_at is None
        if kind == "unpinned":
            return shelf.pinned_at is not None
        if kind == "woken":
            until = shelf.snoozed_until
            return until is not None and until > core.clock()
        return True  # top: always moves it up

    def mark(kind: str):
        async def act(task_id: str) -> InboxOkOut:
            _task_or_404(core, task_id)
            if changes(kind, task_id):
                core.record_event(SUBJECT, task_id, f"tasklist.{kind}")
            return InboxOkOut(ok=True)

        return act

    for verb, kind in (
        ("wake", "woken"),
        ("pin", "pinned"),
        ("unpin", "unpinned"),
        ("top", "top"),
        ("done", "settled"),
        ("undone", "unsettled"),
    ):
        router.add_api_route(
            f"/task-list/{{task_id}}/{verb}",
            mark(kind),
            methods=["POST"],
            name=f"task_list_{verb}",
            response_model=InboxOkOut,
            responses={409: {"description": "the task is still open"}}
            if verb == "done"
            else None,
        )

    return router
