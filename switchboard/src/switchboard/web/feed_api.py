"""Pair Task 21: the Feed (Look L3).

One stream threaded by task, read from rows that already exist: the
attention gate's items (`attention_items`, decisions `interrupt` and
`unread`, Tasks 2 to 5) and the `task.worktree` events. An entry is one of
`FeedKind`: a turn finished, waiting on the operator (shown only after
WAITING_DELAY, and only while its item is open), a worktree created, a PR
opened or merged. Any other kind is not a feed entry.

A thread is one task (Deliver and manual tasks; a helper child and a Pair
task have no thread of their own). Threads with a live run are `pinned`
whatever their age; the rest come newest first, paged by `before`. Each
thread wears its task card's dot (Task 16) and its unread mark
(`attention_store.unread_tasks`); opening it in the dashboard is
`POST /api/tasks/{id}/ack` (Task 5).

The entry text is Core's own sentence; the only agent text is `preview`,
the run's newest message at or before the entry, through
`cards.preview_text` (two plain lines). The dashboard renders both as text.
"""

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from switchboard import attention_store
from switchboard.config import Config
from switchboard.core.models import Task
from switchboard.core.service import Core
from switchboard.inbox import _when
from switchboard.status import role_name
from switchboard.web.cards import LIVE_RUN, Dot, cards_for, preview_text

WAITING_DELAY = timedelta(seconds=60)
ENTRIES_PER_THREAD = 5
FeedKind = Literal[
    "turn_finished", "waiting", "worktree_created", "pr_opened", "pr_merged"
]  # fmt: skip
FEED_KINDS: dict[str, FeedKind] = {
    "run.turn_finished": "turn_finished",
    "deliver.plan_approval": "waiting",
    "plan_mode.ready": "waiting",
    "permission.asked": "waiting",
    "decision.asked": "waiting",
    "agent.escalate": "waiting",
    "routine.escalated": "waiting",
    "budget.cap": "waiting",
    "gate.grant": "waiting",
    "gate.helper_proposal": "waiting",
    "gate.linear_held": "waiting",
    "pr.ready": "pr_opened",
    "review.ready": "pr_opened",
    "pr.merged": "pr_merged",
}
WORKTREE_EVENT = "task.worktree"
_SCAN = 50  # run.message rows looked back for a preview

# "Waiting for you: <what>"
_WAITING_WORDS = {
    "deliver.plan_approval": "Plan ready",
    "plan_mode.ready": "Plan ready",
    "permission.asked": "Permission to use a tool",
    "decision.asked": "A decision",
    "agent.escalate": "A question",
    "routine.escalated": "A question",
    "budget.cap": "Budget cap reached",
    "gate.grant": "A permission grant",
    "gate.helper_proposal": "A proposed task",
    "gate.linear_held": "A Linear update held",
}
# Entries of one second (the clock reads whole seconds) in the order a task
# lives them: its worktree, its turns, a wait, its PR opened, then merged.
_LIFE: tuple[FeedKind, ...] = (
    "worktree_created", "turn_finished", "waiting", "pr_opened", "pr_merged",
)  # fmt: skip
_NAMED_ROLES = frozenset({"build", "plan", "review", "stack_review"})


def entry_kind(event_kind: str) -> FeedKind | None:
    """The feed entry an attention kind (or the `task.worktree` event) is;
    None: not a feed entry."""
    if event_kind == WORKTREE_EVENT:
        return "worktree_created"
    return FEED_KINDS.get(event_kind)


class FeedEntryOut(BaseModel):
    id: str  # the attention item's id, or `ev_<event id>`
    kind: FeedKind
    at: str
    text: str
    preview: str


class FeedThreadOut(BaseModel):
    task_id: str
    title: str
    repo: str
    branch: str | None
    dot: Dot
    running: bool
    unread: bool
    last_at: str
    more: int  # entries past the ENTRIES_PER_THREAD shown
    entries: list[FeedEntryOut]  # newest first


class FeedOut(BaseModel):
    pinned: list[FeedThreadOut]
    threads: list[FeedThreadOut]
    unread: int
    next_before: str | None


class FeedUnreadOut(BaseModel):
    unread: int


# --- one read pass -----------------------------------------------------------------


class _Raw:
    """One entry before its text and preview: what it is and where it came from."""

    def __init__(
        self,
        id: str,
        kind: FeedKind,
        at: datetime,
        source: str,
        key: str,
        data: dict,
        seq: int,
    ) -> None:
        self.id, self.kind, self.at, self.source, self.key, self.data = (
            id, kind, at, source, key, data,
        )  # fmt: skip
        self.seq = seq  # its row's insertion order within its table

    def order(self) -> tuple[datetime, int, int]:
        """Newest last; within one second, in the order a task lives."""
        return (self.at, _LIFE.index(self.kind), self.seq)


def _entries(core: Core, now: datetime) -> dict[str, list[_Raw]]:
    """Every feed entry, by task, newest first."""
    out: dict[str, list[_Raw]] = {}
    kinds = sorted(FEED_KINDS)
    marks = ",".join("?" * len(kinds))
    shown_before = now - WAITING_DELAY
    for r in core.conn.execute(
        "SELECT rowid, id, task_id, event_kind, key, closed_at, created_at"
        " FROM attention_items WHERE task_id IS NOT NULL"
        f" AND decision IN ('interrupt', 'unread') AND event_kind IN ({marks})",
        kinds,
    ):
        kind = FEED_KINDS[r["event_kind"]]
        at = _when(r["created_at"])
        if kind == "waiting" and (r["closed_at"] is not None or at > shown_before):
            continue  # answered (or over), or not waited long enough yet
        out.setdefault(r["task_id"], []).append(
            _Raw(r["id"], kind, at, r["event_kind"], r["key"], {}, r["rowid"])
        )
    for r in core.conn.execute(
        "SELECT id, at, subject_id, data_json FROM events"
        " WHERE subject_type = 'task' AND kind = ?",
        (WORKTREE_EVENT,),
    ):
        data = json.loads(r["data_json"] or "{}")
        out.setdefault(r["subject_id"], []).append(
            _Raw(
                f"ev_{r['id']}", "worktree_created", _when(r["at"]),
                WORKTREE_EVENT, "", data if isinstance(data, dict) else {}, r["id"],
            )
        )  # fmt: skip
    for rows in out.values():
        rows.sort(key=_Raw.order, reverse=True)
    return out


def _number(core: Core, e: _Raw) -> int | None:
    """The PR number of a "PR opened" (the delivery's receipt) or "PR
    merged" (its watch) entry."""
    if e.source == "pr.ready" and e.key.startswith("pr_ready:"):
        row = core.conn.execute(
            "SELECT json_extract(data_json, '$.number') AS n FROM events"
            " WHERE subject_type = 'workflow' AND subject_id = ?"
            " AND kind = 'workflow.delivered' ORDER BY id DESC LIMIT 1",
            (e.key.split(":", 1)[1],),
        ).fetchone()
        return row["n"] if row and isinstance(row["n"], int) else None
    if e.source == "pr.merged" and e.key.startswith("prwatch:"):
        row = core.conn.execute(
            "SELECT number FROM pr_watches WHERE id = ?", (e.key.split(":")[1],)
        ).fetchone()
        return int(row["number"]) if row else None
    return None


def _turn_run(e: _Raw) -> str | None:
    """`turn:<run id>:<n>`: the run whose turn finished."""
    parts = e.key.split(":")
    return parts[1] if len(parts) >= 2 and parts[0] == "turn" else None


def _text(core: Core, e: _Raw, roles: dict[str, str]) -> str:
    if e.kind == "turn_finished":
        role = roles.get(_turn_run(e) or "")
        who = role_name(role) if role in _NAMED_ROLES else "The agent"
        return f"{who} finished its turn"
    if e.kind == "waiting":
        return f"Waiting for you: {_WAITING_WORDS.get(e.source, 'A question')}"
    if e.kind == "worktree_created":
        branch = e.data.get("branch")
        return f"Worktree created on {branch}" if branch else "Worktree created"
    if e.source == "review.ready":
        return "Stack review ready"
    n = _number(core, e)
    pr = f"PR #{n}" if n is not None else "PR"
    return f"{pr} {'merged' if e.kind == 'pr_merged' else 'opened'}"


def _preview(core: Core, run_ids: list[str], at: datetime) -> str:
    """The newest of the runs' messages at or before `at` that previews to
    something ("" when none)."""
    if not run_ids:
        return ""
    marks = ",".join("?" * len(run_ids))
    rows = core.conn.execute(
        "SELECT at, data_json FROM events WHERE subject_type = 'run'"
        f" AND subject_id IN ({marks}) AND kind = 'run.message'"
        " ORDER BY id DESC LIMIT ?",
        (*run_ids, _SCAN * 4),
    )
    for row in rows:
        if _when(row["at"]) > at:
            continue
        data = json.loads(row["data_json"] or "{}")
        said = data.get("text") if isinstance(data, dict) else None
        text = preview_text(str(said or ""))
        if text:
            return text
    return ""


def _threaded(task: Task) -> bool:
    """Deliver and manual tasks; a helper child and a Pair task have none."""
    return task.parent_id is None and task.workflow != "pair"


def _threads(
    core: Core, now: datetime
) -> tuple[dict[str, list[_Raw]], dict[str, datetime], dict[str, Task]]:
    """Every thread's raw entries, the live tasks (their newest run activity)
    and the threaded tasks: those with an entry or a live run."""
    raw = _entries(core, now)
    live: dict[str, datetime] = {}
    marks = ",".join("?" * len(LIVE_RUN))
    for r in core.conn.execute(
        "SELECT task_id, last_activity_at, created_at FROM runs"
        f" WHERE status IN ({marks})",
        LIVE_RUN,
    ):
        at = _when(r["last_activity_at"] or r["created_at"])
        live[r["task_id"]] = max(at, live.get(r["task_id"], at))
    ids = list(dict.fromkeys([*raw, *live]))
    tasks: dict[str, Task] = {}
    for i in range(0, len(ids), 500):  # old SQLite caps bound variables
        chunk = ids[i : i + 500]
        q = ",".join("?" * len(chunk))
        for row in core.conn.execute(f"SELECT * FROM tasks WHERE id IN ({q})", chunk):
            task = Task.from_row(row)
            if _threaded(task):
                tasks[task.id] = task
    return raw, live, tasks


def feed(
    core: Core,
    config: Config,
    now: datetime,
    *,
    before: datetime | None,
    limit: int,
) -> FeedOut:
    """The Feed's page (see the module doc). `before`: the older pages, by
    the previous page's `next_before` (no pinned threads then)."""
    raw, live, tasks = _threads(core, now)

    def last_at(tid: str) -> datetime:
        got = [e.at for e in raw.get(tid, [])[:1]]
        if tid in live:
            got.append(live[tid])
        return max(got) if got else _when(tasks[tid].created_at)

    unread_all = attention_store.unread_tasks(core)
    pinned_ids = sorted(
        (t for t in tasks if t in live), key=lambda t: (last_at(t), t), reverse=True
    )
    rest = sorted(
        (t for t in tasks if t not in live and raw.get(t)),
        key=lambda t: (last_at(t), t),
        reverse=True,
    )
    if before is not None:
        pinned_ids = []
        rest = [t for t in rest if last_at(t) < before]
    page = rest[:limit]
    # a cursor is a time: threads that share the page's last time stay on it
    while page and len(page) < len(rest):
        if last_at(rest[len(page)]) != last_at(page[-1]):
            break
        page.append(rest[len(page)])
    next_before = (
        last_at(page[-1]).isoformat() if page and len(page) < len(rest) else None
    )

    wanted = [*pinned_ids, *page]
    cards = {c.task_id: c for c in cards_for(core, config, wanted, now)}
    roles: dict[str, str] = {}
    runs_of: dict[str, list[str]] = {tid: [] for tid in wanted}
    if wanted:
        q = ",".join("?" * len(wanted))
        for r in core.conn.execute(
            f"SELECT id, task_id, role FROM runs WHERE task_id IN ({q})"
            " ORDER BY created_at, rowid",
            wanted,
        ):
            roles[r["id"]] = r["role"]
            runs_of[r["task_id"]].append(r["id"])

    def build(tid: str) -> FeedThreadOut:
        task = tasks[tid]
        card = cards.get(tid)
        shown = raw.get(tid, [])[:ENTRIES_PER_THREAD]
        entries = []
        for e in shown:
            run = _turn_run(e) if e.kind == "turn_finished" else None
            entries.append(
                FeedEntryOut(
                    id=e.id,
                    kind=e.kind,
                    at=e.at.isoformat(),
                    text=_text(core, e, roles),
                    preview=_preview(core, [run] if run else runs_of[tid], e.at),
                )
            )
        return FeedThreadOut(
            task_id=tid,
            title=task.title,
            repo=task.repo,
            branch=card.branch if card is not None else task.branch,
            dot=card.dot if card is not None else "neutral",
            running=tid in live,
            unread=tid in unread_all,
            last_at=last_at(tid).isoformat(),
            more=max(0, len(raw.get(tid, [])) - ENTRIES_PER_THREAD),
            entries=entries,
        )

    return FeedOut(
        pinned=[build(t) for t in pinned_ids],
        threads=[build(t) for t in page],
        unread=len(unread_all & tasks.keys()),
        next_before=next_before,
    )


def feed_unread(core: Core, now: datetime) -> int:
    """Threads whose task is unread (the nav badge; FeedOut.unread)."""
    _, _, tasks = _threads(core, now)
    return len(attention_store.unread_tasks(core) & tasks.keys())


def feed_router(core: Core, config: Callable[[], Config]) -> APIRouter:
    """`config()` is the live config (a reload replaces it). SQLite stays on
    the event-loop thread (home_api, Ruling R8)."""
    router = APIRouter()

    @router.get("/feed", responses={422: {"description": "a bad before or limit"}})
    async def get_feed(
        before: str | None = None, limit: int = Query(30, ge=1, le=100)
    ) -> FeedOut:
        at: datetime | None = None
        if before is not None:
            try:
                at = _when(before)
            except ValueError as exc:
                raise HTTPException(422, "before is not an ISO time.") from exc
        return feed(core, config(), core.clock(), before=at, limit=limit)

    @router.get("/feed/unread")
    async def get_feed_unread() -> FeedUnreadOut:
        return FeedUnreadOut(unread=feed_unread(core, core.clock()))

    return router
