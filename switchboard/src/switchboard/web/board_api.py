"""Pair Task 17: Home as a board (`GET /api/board`; Look L1, ruling F18).

Four columns of the shared task card (`web/cards.py`): Needs you, Working,
Done and Idle. `home_api.py` stays Task 5's; this is a new read built on
`cards_pass`, in one pass: the Inbox is built once per request and every
card's reads are batched (the board refreshes on every run event).

Which tasks are on the board:
- every open task, every delivery whose PR is still watched (its task closed
  when the PR opened), every task with news (unread), and every task with an
  open Interrupt (its Inbox item or a stop row): what blocks a task is never
  off the board;
- a closed task only while it is news, or for DONE_KEEP after it settled
  (its PR merged or closed, or it was marked done): a read Done card leaves
  after 24 hours, an unread one stays until it is looked at;
- a helper child is never a card of its own: it folds under its parent
  (`cards_pass`), and a child on the board brings its parent with it. A
  parent whose folded child needs the operator is in Needs you, with the
  child's primary action (an implement proposal's Approve, a helper's
  question).

Order: Needs you oldest first (waiting longest), Working and Done newest
activity first, Idle newest first. With `idle=false` the Idle column is
empty but its count is real ("Show idle").
"""

from collections.abc import Callable
from datetime import datetime

from fastapi import APIRouter
from pydantic import BaseModel

from switchboard import attention_store, inbox
from switchboard.config import Config
from switchboard.core.capacity_view import capacity_dicts
from switchboard.core.service import Core
from switchboard.core.store import iso
from switchboard.web.cards import DONE_KEEP, STOP_KINDS, CardOut, cards_pass
from switchboard.web.home_api import CLOSED_STATUSES, helper_children
from switchboard.web.models import AccountCapacityOut

COLUMNS = ("needs_you", "working", "done", "idle")


class BoardColumnsOut(BaseModel):
    needs_you: list[CardOut]
    working: list[CardOut]
    done: list[CardOut]
    idle: list[CardOut]


class BoardCountsOut(BaseModel):
    needs_you: int
    working: int
    done: int
    idle: int


class BoardOut(BaseModel):
    columns: BoardColumnsOut
    counts: BoardCountsOut
    idle_shown: bool
    capacity: list[AccountCapacityOut]


def _candidates(
    core: Core, now: datetime, items: list[inbox.InboxItem], unread: set[str]
) -> tuple[list[str], set[str], set[str]]:
    """(the ids to read, newest first; the open ones; the ones whose PR is
    still watched, a closed delivery among them). Open tasks, news, open
    Interrupts, watched PRs, and closed tasks that settled inside
    DONE_KEEP."""
    since = iso(now - DONE_KEEP)
    marks = ",".join("?" for _ in CLOSED_STATUSES)
    rows = core.conn.execute(
        "SELECT id, status FROM tasks ORDER BY created_at DESC, rowid DESC"
    ).fetchall()
    open_ids = {r["id"] for r in rows if r["status"] not in CLOSED_STATUSES}
    stops = ",".join("?" for _ in STOP_KINDS)
    recent = {
        r["id"]
        for r in core.conn.execute(
            f"SELECT id FROM tasks WHERE status IN ({marks}) AND (id IN ("
            " SELECT subject_id FROM events WHERE subject_type = 'task'"
            " AND kind = 'task.status' AND at >= ?)"
            " OR id IN (SELECT task_id FROM pr_watches WHERE updated_at >= ?))",
            (*CLOSED_STATUSES, since, since),
        )
    }
    blocked = {i.task_id for i in items if i.task_id} | {
        r["task_id"]
        for r in core.conn.execute(
            "SELECT DISTINCT task_id FROM attention_items WHERE decision = 'interrupt'"
            f" AND closed_at IS NULL AND event_kind IN ({stops})"
            " AND key NOT LIKE 'question:%' AND task_id IS NOT NULL",
            tuple(sorted(STOP_KINDS)),
        )
    }
    # A delivery closes its task when the PR opens; it is not settled while
    # the PR is watched, so it stays on the board like an open task.
    watched = {
        r["task_id"]
        for r in core.conn.execute(
            "SELECT DISTINCT task_id FROM pr_watches WHERE state != 'stopped'"
            " AND task_id IS NOT NULL"
        )
    }
    wanted = open_ids | recent | blocked | unread | watched
    return [r["id"] for r in rows if r["id"] in wanted], open_ids, watched


def _kept(card: CardOut, now: datetime, is_open: bool, always: set[str]) -> bool:
    if card.state == "needs_you" or card.unread or card.task_id in always:
        return True
    if card.state == "done":
        if card.settled_at is None:
            return is_open
        return now - inbox._when(card.settled_at) <= DONE_KEEP
    return is_open


def board(core: Core, config: Config, now: datetime, *, idle: bool) -> BoardOut:
    """The board (see the module doc)."""
    del config  # the cards read only the database
    items = inbox.inbox_items(core, now=now)  # once per request
    unread = attention_store.unread_tasks(core)
    ids, open_ids, watched = _candidates(core, now, items, unread)
    # A helper child on the board brings its parent (it folds under it).
    children = helper_children(core)
    present = set(ids)
    pulled = {
        of.parent_id
        for kid, of in children.items()
        if kid in present and of.parent_id not in present
    }
    ids += sorted(pulled)
    got = cards_pass(core, ids, now, items)
    columns: dict[str, list[CardOut]] = {c: [] for c in COLUMNS}
    waiting: dict[str, str] = dict(got.waiting)
    for card in got.cards:
        if children.get(card.task_id) is not None:
            continue  # a child whose parent is gone: never its own card
        needy = [
            got.built[k.task_id]
            for k in card.children
            if k.task_id in got.built and got.built[k.task_id].state == "needs_you"
        ]
        if card.state != "needs_you" and needy:
            kid = needy[0]
            card = card.model_copy(
                update={"state": "needs_you", "dot": kid.dot, "primary": kid.primary}
            )
            waiting[card.task_id] = got.waiting.get(kid.task_id, "")
        if not _kept(card, now, card.task_id in open_ids, pulled | watched):
            continue
        columns[card.state].append(card)

    # Needs you: waiting longest first; the rest: newest activity first. The
    # sorts are stable over the newest-first read.
    def since(card: CardOut) -> datetime:
        at = waiting.get(card.task_id)
        return inbox._when(at) if at else now

    columns["needs_you"].sort(key=since)
    for name in ("working", "done", "idle"):
        columns[name].sort(key=lambda c: c.age_seconds)
    counts = BoardCountsOut(**{c: len(columns[c]) for c in COLUMNS})
    if not idle:
        columns["idle"] = []
    return BoardOut(
        columns=BoardColumnsOut(**columns),
        counts=counts,
        idle_shown=idle,
        capacity=capacity_dicts(core, now),  # type: ignore[arg-type]
    )


def board_router(core: Core, config: Callable[[], Config]) -> APIRouter:
    """`config()` is the live config (a reload replaces it)."""
    router = APIRouter()

    # SQLite stays on the event-loop thread (home_api, Ruling R8).
    @router.get("/board")
    async def get_board(idle: bool = False) -> BoardOut:
        return board(core, config(), core.clock(), idle=idle)

    return router
