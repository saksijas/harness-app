"""The attention gate's records and in-memory presence (Pair Task 2)."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from switchboard.attention import (
    Drop,
    Event,
    Interrupt,
    TaskFacts,
    Unread,
    decide,
)
from switchboard.core.models import Question
from switchboard.core.service import Core
from switchboard.core.store import iso, new_id

# Pair Task 2


@dataclass(frozen=True)
class Item:
    id: str
    task_id: str | None
    kind: str
    key: str
    decision: str
    blocking: bool
    seeded: bool
    silent: bool
    message_id: str | None
    sent_at: str | None
    closed_at: str | None


def _item(row: sqlite3.Row) -> Item:
    return Item(
        id=row["id"],
        task_id=row["task_id"],
        kind=row["event_kind"],
        key=row["key"],
        decision=row["decision"],
        blocking=bool(row["blocking"]),
        seeded=bool(row["seeded"]),
        silent=bool(row["silent"]),
        message_id=row["message_id"],
        sent_at=row["sent_at"],
        closed_at=row["closed_at"],
    )


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class Presence:
    """Which task each connected dashboard stream is looking at. In memory,
    per daemon; focus is per stream and ends when the stream moves or drops."""

    def __init__(self) -> None:
        self._streams: dict[str, str | None] = {}

    def _lost(self, before: str | None) -> list[str]:
        if before is not None and before not in self._streams.values():
            return [before]
        return []

    def focus(self, stream_id: str, task_id: str | None) -> list[str]:
        before = self._streams.get(stream_id)
        self._streams[stream_id] = task_id
        return self._lost(before)

    def drop(self, stream_id: str) -> list[str]:
        if stream_id not in self._streams:
            return []
        before = self._streams.pop(stream_id)
        return self._lost(before)

    def focused(self, task_id: str) -> bool | None:
        if not self._streams:
            return None
        return task_id in self._streams.values()


def owner_task(core: Core, task_id: str | None) -> str | None:
    """A Pair reviewer child reports under its Pair task."""
    if task_id is None:
        return None
    row = core.conn.execute(
        "SELECT w.task_id FROM pair_state p JOIN workflows w ON w.id = p.workflow_id"
        " WHERE p.reviewer_task_id = ?",
        (task_id,),
    ).fetchone()
    return str(row["task_id"]) if row else task_id


def task_facts(
    core: Core, task_id: str | None, now: datetime, presence: Presence
) -> TaskFacts | None:
    if task_id is None:
        return None
    row = core.conn.execute(
        "SELECT status, acknowledged_at FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    last = core.conn.execute(
        "SELECT MAX(sent_at) AS at FROM attention_items WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    open_i = core.conn.execute(
        "SELECT key FROM attention_items WHERE task_id = ? AND decision = 'interrupt'"
        " AND closed_at IS NULL",
        (task_id,),
    ).fetchone()
    return TaskFacts(
        status=row["status"] if row else None,
        acknowledged_at=_dt(row["acknowledged_at"]) if row else None,
        focused=presence.focused(task_id),
        last_push_at=_dt(last["at"]),
        open_interrupt_key=open_i["key"] if open_i else None,
    )


def record_tx(
    core: Core,
    event: Event,
    *,
    message_id: str | None = None,
    presence: Presence | None = None,
) -> Item:
    """Inside core.tx(). INSERT OR IGNORE by key: a repeat returns the first
    item. An interrupt closes the task's open interrupt as replaced."""
    existing = core.conn.execute(
        "SELECT * FROM attention_items WHERE key = ?", (event.key,)
    ).fetchone()
    if existing:
        return _item(existing)
    owner = owner_task(core, event.task_id)
    now = core.clock()
    facts = task_facts(core, owner, now, presence or Presence())
    d = decide(event, facts, now)
    item_id = new_id("at")
    stamp = iso(now)
    decision = (
        "interrupt"
        if isinstance(d, Interrupt)
        else "unread"
        if isinstance(d, Unread)
        else "drop"
    )
    closed = stamp if isinstance(d, Drop) else None
    replaced_id: str | None = None
    if isinstance(d, Interrupt) and owner is not None:
        old = core.conn.execute(
            "SELECT id FROM attention_items WHERE task_id = ?"
            " AND decision = 'interrupt' AND closed_at IS NULL",
            (owner,),
        ).fetchone()
        if old:
            replaced_id = old["id"]
            core.conn.execute(
                "UPDATE attention_items SET closed_at = ? WHERE id = ?",
                (stamp, replaced_id),
            )
    core.conn.execute(
        "INSERT INTO attention_items(id, task_id, event_kind, key, decision,"
        " blocking, seeded, silent, message_id, closed_at, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            item_id,
            owner,
            event.kind,
            event.key,
            decision,
            int(event.blocking),
            int(event.seeded),
            int(isinstance(d, Interrupt) and d.silent),
            message_id,
            closed,
            stamp,
        ),
    )
    if replaced_id:
        core.conn.execute(
            "UPDATE attention_items SET replaced_by = ? WHERE id = ?",
            (item_id, replaced_id),
        )
    row = core.conn.execute(
        "SELECT * FROM attention_items WHERE id = ?", (item_id,)
    ).fetchone()
    return _item(row)


def gate(
    core: Core,
    event: Event,
    *,
    message_id: str | None = None,
    presence: Presence | None = None,
) -> Item:
    with core.tx():
        return record_tx(core, event, message_id=message_id, presence=presence)


def item_for_message(core: Core, message_id: str) -> Item | None:
    row = core.conn.execute(
        "SELECT * FROM attention_items WHERE message_id = ? ORDER BY created_at DESC",
        (message_id,),
    ).fetchone()
    return _item(row) if row else None


def mark_sent(core: Core, item_id: str, at: datetime) -> None:
    with core.tx():
        core.conn.execute(
            "UPDATE attention_items SET sent_at = ? WHERE id = ?", (iso(at), item_id)
        )


def held(core: Core, task_id: str) -> list[Item]:
    """Open interrupts not sent (a seeded one is shown, never pushed)."""
    rows = core.conn.execute(
        "SELECT * FROM attention_items WHERE task_id = ? AND decision = 'interrupt'"
        " AND closed_at IS NULL AND sent_at IS NULL AND seeded = 0"
        " ORDER BY created_at, id",
        (task_id,),
    )
    return [_item(r) for r in rows]


def acknowledge(core: Core, task_id: str, now: datetime) -> None:
    stamp = iso(now)
    with core.tx():
        core.conn.execute(
            "UPDATE tasks SET acknowledged_at = ? WHERE id = ?", (stamp, task_id)
        )
        core.conn.execute(
            "UPDATE attention_items SET closed_at = ? WHERE task_id = ?"
            " AND decision = 'unread' AND closed_at IS NULL AND created_at <= ?",
            (stamp, task_id, stamp),
        )


def unread_tasks(core: Core) -> set[str]:
    rows = core.conn.execute(
        "SELECT DISTINCT task_id FROM attention_items WHERE decision = 'unread'"
        " AND closed_at IS NULL AND task_id IS NOT NULL"
    )
    return {r["task_id"] for r in rows}


def close_for_task_tx(core: Core, task_id: str, why: str) -> None:
    """Inside core.tx(): the task is over, nothing of it stays open."""
    core.conn.execute(
        "UPDATE attention_items SET closed_at = ? WHERE task_id = ?"
        " AND closed_at IS NULL",
        (core.now(), task_id),
    )
    core._event("task", task_id, "attention.closed", why=why)


# end Pair Task 2


# Pair Task 5 (shim until Task 3)
def event_for_question(core: Core, q: Question) -> Event:
    """The gate's event for a question: always blocking (it waits for the
    operator). Task 3 owns the real mapping; this keeps the signature."""
    body = q.body if isinstance(q.body, dict) else {}
    if q.run_id is not None:
        task_id: str | None = core.get_run(q.run_id).task_id
    else:
        from switchboard.workflow import questions as wq

        task_id = wq.task_of(core, q).id
    if q.kind == "permission":
        kind = "permission.asked"
    elif q.kind == "failure":
        err = str(body.get("error_kind"))
        kind = {"budget": "budget.cap", "stalled": "deliver.stuck_repeat"}.get(
            err, "agent.escalate"
        )
    elif q.kind == "approval" and body.get("gate") == "plan":
        kind = "deliver.plan_approval"
    elif q.kind == "routine":
        kind = "routine.escalated"
    else:
        kind = "decision.asked"
    return Event(
        kind=kind,
        key=f"question:{q.id}",
        task_id=task_id,
        at=datetime.fromisoformat(q.created_at),
        blocking=True,
    )


# end Pair Task 5 (shim until Task 3)
