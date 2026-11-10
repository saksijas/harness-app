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
from datetime import UTC, datetime

from fastapi import APIRouter
from pydantic import BaseModel

from switchboard import attention_store, inbox
from switchboard.config import Config
from switchboard.core import spend  # 037 Task 1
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


def _at(text: str) -> datetime:
    """An ISO time as Core writes it (a zoneless one is UTC)."""
    at = datetime.fromisoformat(text)
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _candidates(
    core: Core, now: datetime, items: list[inbox.InboxItem], unread: set[str]
) -> tuple[list[str], set[str], set[str]]:
    """(the ids to read, newest first; the open ones; the ones whose PR is
    still watched, a closed delivery among them). Open tasks, news, open
    Interrupts, watched PRs, and closed tasks that settled inside
    DONE_KEEP: one query, filtered in SQL (the board refreshes on every run
    event, so it never reads the whole history)."""
    since = iso(now - DONE_KEEP)
    closed = ",".join("?" for _ in CLOSED_STATUSES)
    stops = ",".join("?" for _ in STOP_KINDS)
    listed = sorted({i.task_id for i in items if i.task_id} | unread)
    marks = ",".join("?" for _ in listed) or "NULL"
    # A delivery closes its task when the PR opens; it is not settled while
    # the PR is watched, so it stays on the board like an open task.
    rows = core.conn.execute(
        "SELECT t.id, t.status, EXISTS (SELECT 1 FROM pr_watches w"
        " WHERE w.task_id = t.id AND w.state != 'stopped') AS watched"
        " FROM tasks t"
        f" WHERE t.status NOT IN ({closed})"
        " OR t.id IN (SELECT task_id FROM pr_watches WHERE state != 'stopped'"
        "  OR updated_at >= ?)"
        " OR t.id IN (SELECT subject_id FROM events WHERE subject_type = 'task'"
        "  AND kind = 'task.status' AND at >= ?)"
        " OR t.id IN (SELECT task_id FROM attention_items"
        "  WHERE decision = 'interrupt' AND closed_at IS NULL"
        f"  AND event_kind IN ({stops}) AND key NOT LIKE 'question:%')"
        f" OR t.id IN ({marks})"
        " ORDER BY t.created_at DESC, t.rowid DESC",
        (*CLOSED_STATUSES, since, since, *sorted(STOP_KINDS), *listed),
    ).fetchall()
    open_ids = {r["id"] for r in rows if r["status"] not in CLOSED_STATUSES}
    watched = {r["id"] for r in rows if r["watched"]}
    return [r["id"] for r in rows], open_ids, watched


def _kept(card: CardOut, now: datetime, is_open: bool, always: set[str]) -> bool:
    if card.state == "needs_you" or card.unread or card.task_id in always:
        return True
    if card.state == "done":
        if card.settled_at is None:
            return is_open
        return now - _at(card.settled_at) <= DONE_KEEP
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
    got = cards_pass(core, ids, now, items, unread=unread, children=children)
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
            # the child's item, acted on from the parent's card: its button,
            # its question, and its snooze and clear under the parent's
            # "Open task"
            kid = needy[0]
            own = [m for m in card.menu if m.action == "open_task"]
            theirs = [m for m in kid.menu if m.action != "open_task"]
            card = card.model_copy(
                update={
                    "state": "needs_you", "dot": kid.dot, "primary": kid.primary,
                    "menu": own + theirs, "preview": kid.preview,
                    "preview_kind": kid.preview_kind,
                }
            )  # fmt: skip
            waiting[card.task_id] = got.waiting.get(kid.task_id, "")
        if not _kept(card, now, card.task_id in open_ids, pulled | watched):
            continue
        columns[card.state].append(card)

    # Needs you: waiting longest first; the rest: newest activity first. The
    # sorts are stable over the newest-first read.
    def since(card: CardOut) -> datetime:
        at = waiting.get(card.task_id)
        return _at(at) if at else now

    columns["needs_you"].sort(key=since)
    for name in ("working", "done", "idle"):
        columns[name].sort(key=lambda c: c.age_seconds)
    counts = BoardCountsOut(**{c: len(columns[c]) for c in COLUMNS})
    if not idle:
        columns["idle"] = []
    # 037 Task 1: each card's cost, one batched read for the shown cards
    shown = [c.task_id for name in COLUMNS for c in columns[name]]
    costs = spend.task_costs(core, shown)
    for name in COLUMNS:
        columns[name] = [
            c.model_copy(update={"cost_usd": costs.get(c.task_id)})
            for c in columns[name]
        ]
    # end 037 Task 1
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
