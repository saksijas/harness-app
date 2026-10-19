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
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from switchboard import attention_store
from switchboard.config import Config
from switchboard.core.models import Task
from switchboard.core.service import Core
from switchboard.core.store import iso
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


# Every read below is bounded (fix round 1): a page never reads the whole
# history. Items and worktree events are read by time through their indexes
# (store.READ_INDEXES), the threads of a page by a widening time window, each
# thread's entries by its task, and the previews from a few runs' newest
# messages.
_WAIT_KINDS = sorted(k for k, v in FEED_KINDS.items() if v == "waiting")
_KINDS = sorted(FEED_KINDS)
_ITEMS = (
    "task_id IS NOT NULL AND decision IN ('interrupt', 'unread')"
    f" AND event_kind IN ({','.join('?' * len(_KINDS))})"
    # a wait counts only while open and once it has waited WAITING_DELAY
    f" AND (event_kind NOT IN ({','.join('?' * len(_WAIT_KINDS))})"
    " OR (closed_at IS NULL AND created_at <= ?))"
)
_WORKTREES = "subject_type = 'task' AND kind = 'task.worktree'"
WINDOW = timedelta(days=1)  # the first look back; it widens 4x until full
_BATCH = 20  # rows read per thread and source (five shown, ties kept)
_RUNS = 3  # a thread's newest runs read for the previews of non-turn entries


def _stamp(at: datetime) -> str:
    """A time as Core stores it (UTC, whole seconds)."""
    return iso(at.astimezone(UTC))


def _item_args(now: datetime) -> tuple:
    return (*_KINDS, *_WAIT_KINDS, _stamp(now - WAITING_DELAY))


def _last_times(core: Core, now: datetime, since: str | None) -> dict[str, str]:
    """Each task's newest entry time among the entries at or after `since`
    (every entry: None)."""
    out: dict[str, str] = {}
    lower = " AND created_at >= ?" if since else ""
    for r in core.conn.execute(
        # by time, not by task (SQLite has no statistics to choose it)
        "SELECT task_id AS t, MAX(created_at) AS at FROM attention_items"
        f" INDEXED BY attention_items_created WHERE {_ITEMS}{lower}"
        " GROUP BY task_id",
        (*_item_args(now), *([since] if since else [])),
    ):
        out[r["t"]] = r["at"]
    lower = " AND at >= ?" if since else ""
    for r in core.conn.execute(
        "SELECT subject_id AS t, MAX(at) AS at FROM events"
        f" INDEXED BY events_task_worktree WHERE {_WORKTREES}{lower}"
        " GROUP BY subject_id",
        tuple([since] if since else []),
    ):
        if r["at"] > out.get(r["t"], ""):
            out[r["t"]] = r["at"]
    return out


def _oldest(core: Core) -> str | None:
    """The oldest entry time there is (two index reads)."""
    a = core.conn.execute(
        "SELECT MIN(created_at) FROM attention_items INDEXED BY attention_items_created"
    ).fetchone()[0]
    b = core.conn.execute(
        f"SELECT MIN(at) FROM events INDEXED BY events_task_worktree WHERE {_WORKTREES}"
    ).fetchone()[0]
    got = [x for x in (a, b) if x]
    return min(got) if got else None


def _tasks(core: Core, ids: list[str]) -> dict[str, Task]:
    """The threaded tasks among `ids`."""
    out: dict[str, Task] = {}
    for i in range(0, len(ids), 500):  # old SQLite caps bound variables
        chunk = ids[i : i + 500]
        q = ",".join("?" * len(chunk))
        for row in core.conn.execute(f"SELECT * FROM tasks WHERE id IN ({q})", chunk):
            task = Task.from_row(row)
            if _threaded(task):
                out[task.id] = task
    return out


def _live(core: Core) -> dict[str, datetime]:
    """Tasks with a live run: their newest run activity."""
    live: dict[str, datetime] = {}
    marks = ",".join("?" * len(LIVE_RUN))
    for r in core.conn.execute(
        "SELECT task_id, last_activity_at, created_at FROM runs"
        f" WHERE status IN ({marks})",
        LIVE_RUN,
    ):
        at = _when(r["last_activity_at"] or r["created_at"])
        live[r["task_id"]] = max(at, live.get(r["task_id"], at))
    return live


def _thread_entries(core: Core, tid: str, now: datetime) -> tuple[list[_Raw], int]:
    """The task's newest entries (newest first, at most _BATCH per source)
    and how many it has in all."""
    rows: list[_Raw] = []
    for r in core.conn.execute(
        "SELECT rowid, id, event_kind, key, created_at FROM attention_items"
        f" WHERE task_id = ? AND {_ITEMS} ORDER BY created_at DESC, rowid DESC"
        " LIMIT ?",
        (tid, *_item_args(now), _BATCH),
    ):
        rows.append(
            _Raw(
                r["id"], FEED_KINDS[r["event_kind"]], _when(r["created_at"]),
                r["event_kind"], r["key"], {}, r["rowid"],
            )
        )  # fmt: skip
    for r in core.conn.execute(
        "SELECT id, at, data_json FROM events WHERE subject_type = 'task'"
        " AND subject_id = ? AND kind = ? ORDER BY id DESC LIMIT ?",
        (tid, WORKTREE_EVENT, _BATCH),
    ):
        data = json.loads(r["data_json"] or "{}")
        rows.append(
            _Raw(
                f"ev_{r['id']}", "worktree_created", _when(r["at"]),
                WORKTREE_EVENT, "", data if isinstance(data, dict) else {}, r["id"],
            )
        )  # fmt: skip
    rows.sort(key=_Raw.order, reverse=True)
    n = core.conn.execute(
        f"SELECT COUNT(*) FROM attention_items WHERE task_id = ? AND {_ITEMS}",
        (tid, *_item_args(now)),
    ).fetchone()[0]
    n += core.conn.execute(
        "SELECT COUNT(*) FROM events WHERE subject_type = 'task'"
        " AND subject_id = ? AND kind = ?",
        (tid, WORKTREE_EVENT),
    ).fetchone()[0]
    return rows, int(n)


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


class _Messages:
    """Previews from a thread's runs: per (run, time), the newest message at
    or before that time that previews to something. The time bound is in the
    query, so an older entry gets its own message however much the run said
    since; each (run, time) is read once."""

    def __init__(self, core: Core) -> None:
        self.core = core
        self.seen: dict[tuple[str, str], tuple[str, str] | None] = {}

    def _newest(self, run_id: str, upto: str) -> tuple[str, str] | None:
        key = (run_id, upto)
        if key not in self.seen:
            self.seen[key] = None
            for r in self.core.conn.execute(
                "SELECT at, data_json FROM events WHERE subject_type = 'run'"
                " AND subject_id = ? AND kind = 'run.message' AND at <= ?"
                " ORDER BY id DESC LIMIT ?",
                (run_id, upto, _SCAN),
            ):
                data = json.loads(r["data_json"] or "{}")
                said = data.get("text") if isinstance(data, dict) else None
                text = preview_text(str(said or ""))
                if text:
                    self.seen[key] = (r["at"], text)
                    break
        return self.seen[key]

    def preview(self, run_ids: list[str], at: datetime) -> str:
        """The newest message of `run_ids` at or before `at` ("" when none)."""
        upto = _stamp(at)
        got = [m for rid in run_ids if (m := self._newest(rid, upto)) is not None]
        return max(got)[1] if got else ""


def _threaded(task: Task) -> bool:
    """Deliver and manual tasks; a helper child and a Pair task have none."""
    return task.parent_id is None and task.workflow != "pair"


def _page(
    core: Core, now: datetime, before: datetime | None, limit: int, live: set[str]
) -> tuple[list[tuple[str, str]], bool, dict[str, Task]]:
    """The stream's threads older than `before`: [(task id, last time)]
    newest first, at most `limit` plus those tied with the last, whether
    more follow, and their tasks. The look back starts at WINDOW and widens
    until it holds more than `limit` threads or reaches the oldest entry."""
    anchor = before or now
    cap = _stamp(before) if before is not None else None
    oldest = _oldest(core)
    span = WINDOW
    while True:
        since = _stamp(anchor - span)
        whole = oldest is None or since <= oldest
        times = _last_times(core, now, None if whole else since)
        ids = [
            t for t, at in times.items() if t not in live and (cap is None or at < cap)
        ]
        tasks = _tasks(core, ids)
        ranked = sorted(((times[t], t) for t in tasks), reverse=True)
        if len(ranked) > limit or whole:
            break
        span *= 4
    page = ranked[:limit]
    # a cursor is a time: threads that share the page's last time stay on it
    while page and len(page) < len(ranked) and ranked[len(page)][0] == page[-1][0]:
        page.append(ranked[len(page)])
    return [(t, at) for at, t in page], len(page) < len(ranked), tasks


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
    live = _live(core)
    page, more, tasks = _page(core, now, before, limit, set(live))
    pinned_ids: list[str] = []
    if before is None:
        tasks.update(_tasks(core, list(live)))
        pinned_ids = [t for t in live if t in tasks]
    entries = {
        t: _thread_entries(core, t, now) for t in [*pinned_ids, *(t for t, _ in page)]
    }

    def last_at(tid: str) -> datetime:
        got = [e.at for e in entries[tid][0][:1]]
        if tid in live:
            got.append(live[tid])
        return max(got) if got else _when(tasks[tid].created_at)

    pinned_ids.sort(key=lambda t: (last_at(t), t), reverse=True)
    wanted = [*pinned_ids, *(t for t, _ in page)]
    cards = {c.task_id: c for c in cards_for(core, config, wanted, now)}
    unread_all = attention_store.unread_tasks(core)

    def build(tid: str) -> FeedThreadOut:
        task = tasks[tid]
        card = cards.get(tid)
        rows, total = entries[tid]
        shown = rows[:ENTRIES_PER_THREAD]
        runs = core.conn.execute(
            "SELECT id, role, created_at FROM runs WHERE task_id = ?"
            " ORDER BY created_at DESC, rowid DESC",
            (tid,),
        ).fetchall()
        roles = {r["id"]: r["role"] for r in runs}
        said = _Messages(core)
        out = []
        for e in shown:
            run = _turn_run(e) if e.kind == "turn_finished" else None
            if run is None:  # the task's newest runs started by then
                started = [r["id"] for r in runs if _when(r["created_at"]) <= e.at]
                ids = started[:_RUNS]
            else:
                ids = [run]
            out.append(
                FeedEntryOut(
                    id=e.id,
                    kind=e.kind,
                    at=e.at.isoformat(),
                    text=_text(core, e, roles),
                    preview=said.preview(ids, e.at),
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
            more=max(0, total - ENTRIES_PER_THREAD),
            entries=out,
        )

    return FeedOut(
        pinned=[build(t) for t in pinned_ids],
        threads=[build(t) for t, _ in page],
        unread=feed_unread(core, now),
        next_before=last_at(page[-1][0]).isoformat() if page and more else None,
    )


def feed_unread(core: Core, now: datetime) -> int:
    """Threads whose task is unread (the nav badge; FeedOut.unread): an
    unread task with a thread (an entry or a live run). Starts from
    `unread_tasks` and checks only those."""
    unread = sorted(attention_store.unread_tasks(core))
    if not unread:
        return 0
    live = set(_live(core))
    n = 0
    for tid, task in _tasks(core, unread).items():
        del task
        if tid in live:
            n += 1
            continue
        has = (
            core.conn.execute(
                f"SELECT 1 FROM attention_items WHERE task_id = ? AND {_ITEMS} LIMIT 1",
                (tid, *_item_args(now)),
            ).fetchone()
            or core.conn.execute(
                "SELECT 1 FROM events WHERE subject_type = 'task' AND subject_id = ?"
                " AND kind = ? LIMIT 1",
                (tid, WORKTREE_EVENT),
            ).fetchone()
        )
        n += 1 if has else 0
    return n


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
