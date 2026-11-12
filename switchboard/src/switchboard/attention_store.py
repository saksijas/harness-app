"""The attention gate's records and in-memory presence (Pair Task 2)."""

import sqlite3
import weakref  # Pair Task 3
from dataclasses import dataclass, replace  # Pair Task 3: replace
from datetime import datetime
from typing import Literal  # Pair Task 3

from switchboard.attention import (
    CLOSE_EXEMPT,  # Pair Task 4
    DONE_EXEMPT,  # Pair Task 4
    Drop,
    Event,
    Interrupt,
    TaskFacts,
    Unread,
    decide,
)
from switchboard.core.models import Question  # Pair Task 3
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
    # Pair Task 3: the push the gate decided for this item when record_tx
    # made it ("now", "hold" or "none"); None for an item read back (a
    # repeated key, item_for_message), which was decided earlier.
    push: Literal["now", "hold", "none"] | None = None
    # end Pair Task 3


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

    # Pair Task 3
    def has(self, stream_id: str) -> bool:
        """A stream this daemon opened and has not dropped."""
        return stream_id in self._streams

    # end Pair Task 3

    # 086 T8
    def watching(self) -> bool:
        """Any dashboard stream is open (push_notify skips while one is)."""
        return bool(self._streams)

    # end 086 T8


# Pair Task 3: the daemon's one Presence. Every record_tx/gate without an
# explicit `presence` uses it, so no caller can decide "unknown presence"
# (push now) for a task the operator has open.
_PRESENCE: "weakref.WeakKeyDictionary[Core, Presence]" = weakref.WeakKeyDictionary()


def bind_presence(core: Core, presence: Presence | None) -> None:
    """The daemon's Presence for `core` (None: unbind)."""
    if presence is None:
        _PRESENCE.pop(core, None)
    else:
        _PRESENCE[core] = presence


def presence_of(core: Core) -> Presence:
    """The bound Presence, else an empty one (no stream known: push now)."""
    return _PRESENCE.get(core) or Presence()


# end Pair Task 3


def owner_task(core: Core, task_id: str | None) -> str | None:
    """The task an item reports under: itself (031 Task 14: a Pair reviewer
    child reported under its Pair task; Pair is retired, B-R21)."""
    return task_id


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
    # Pair Task 3: the daemon's Presence unless the caller passes one
    facts = task_facts(
        core, owner, now, presence if presence is not None else presence_of(core)
    )
    # end Pair Task 3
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
    # Pair Task 3: the push decision travels with the item it was made for
    return replace(_item(row), push=d.push if isinstance(d, Interrupt) else None)
    # end Pair Task 3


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


def mark_sent(
    core: Core,
    item_id: str,
    at: datetime,
    outcome: str = "sent",  # 086 T7: sent, rejected, withheld or dropped
) -> None:
    # 086 T7: a dropped message (send_loop raised) is only stamped: it stays
    # unsent, so a restart re-sends it (and the monitor counts it as unsent)
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown outcome {outcome!r}")
    if outcome == "dropped":
        with core.tx():
            core.conn.execute(
                "UPDATE attention_items SET outcome = 'dropped'"
                " WHERE id = ? AND sent_at IS NULL",
                (item_id,),
            )
        return
    # end 086 T7
    with core.tx():
        core.conn.execute(
            "UPDATE attention_items SET sent_at = ?, outcome = ? WHERE id = ?",
            (iso(at), outcome, item_id),  # 086 T7: the outcome
        )
        # Pair Task 4: a reply to the operator's own message or tap, and
        # the notice of an ended PR, are done once Telegram has them; so is
        # an item of a cancelled task (close_for_task_tx kept it open only
        # until it was sent). A `done` task (a delivery whose PR is open)
        # keeps its PR's items open (OPEN_AFTER_DONE) until the PR ends
        # (poller._ended); its other items close once sent.
        core.conn.execute(
            "UPDATE attention_items SET closed_at = ? WHERE id = ?"
            " AND closed_at IS NULL AND (event_kind IN ("
            + ",".join("?" * len(CLOSED_WHEN_SENT))
            + ") OR task_id IN (SELECT id FROM tasks WHERE status = 'cancelled')"
            " OR (task_id IN (SELECT id FROM tasks WHERE status = 'done')"
            " AND (event_kind NOT IN (" + ",".join("?" * len(OPEN_AFTER_DONE)) + ")"
            # Pair Task 21: a PR's items stay open only while its watch
            # lives; with no live watch (never watched, stopped, timed out)
            # nothing would ever close them
            " OR (event_kind IN ("
            + ",".join("?" * len(WATCH_ITEMS))
            + ") AND task_id NOT IN (SELECT task_id FROM pr_watches"
            " WHERE state != 'stopped' AND task_id IS NOT NULL)))))",
            # end Pair Task 21
            (
                iso(at),
                item_id,
                *sorted(CLOSED_WHEN_SENT),
                *sorted(OPEN_AFTER_DONE),
                *sorted(WATCH_ITEMS),  # Pair Task 21
            ),
        )
        # end Pair Task 4


# Pair Task 4
CLOSED_WHEN_SENT = frozenset({"chat.reply", "pr.merged", "prwatch.closed"})
# Final notices a closed task still sends (attention.CLOSE_EXEMPT and
# DONE_EXEMPT): close_for_task_tx leaves them open until they are sent.
KEEP_UNTIL_SENT = CLOSE_EXEMPT | DONE_EXEMPT
# Items of a `done` task that stay open after they are sent: the PR is still
# open and may still need the operator (fix round 1).
OPEN_AFTER_DONE = frozenset({"pr.ready", "review.ready"} | DONE_EXEMPT)
# Pair Task 21: the OPEN_AFTER_DONE items end with the PR's watch (fix round
# 1: a held Linear write-back too; the operator's Allow, `outbox.retry`,
# closes it sooner). Nothing else would ever close them.
WATCH_ITEMS = OPEN_AFTER_DONE
# end Pair Task 21
# 086 T7: a test message is done once Telegram has it (never an Inbox item)
CLOSED_WHEN_SENT = CLOSED_WHEN_SENT | {"notify.test"}
OUTCOMES = frozenset({"sent", "rejected", "withheld", "dropped"})
# end 086 T7


def question_key(q: Question) -> str:
    """The attention key of a question: its body's `attention_key` (a
    repeated blocker's, `blocker:…`) or `question:<id>`."""
    key = q.body.get("attention_key") if isinstance(q.body, dict) else None
    return str(key) if key else f"question:{q.id}"


def close_key_tx(core: Core, key: str, why: str) -> bool:
    """Inside core.tx(): the item of `key` is over (its question answered or
    cancelled). True when an open item was closed. Raw SQL, so Core can call
    it lazily from inside its own transactions."""
    del why  # the caller's own event says why (question.answered, ...)
    cur = core.conn.execute(
        "UPDATE attention_items SET closed_at = ? WHERE key = ?"
        " AND closed_at IS NULL",
        (core.now(), key),
    )
    return cur.rowcount > 0


def open_interrupts(core: Core) -> list[Item]:
    """Interrupts still waiting for the operator (what an Inbox read of the
    items shows): open, and never a reply, which closes when sent."""
    marks = ",".join("?" * len(CLOSED_WHEN_SENT))
    rows = core.conn.execute(
        "SELECT * FROM attention_items WHERE decision = 'interrupt'"
        f" AND closed_at IS NULL AND event_kind NOT IN ({marks})"
        " ORDER BY created_at, rowid",
        tuple(sorted(CLOSED_WHEN_SENT)),
    )
    return [_item(r) for r in rows]


# end Pair Task 4


# Pair Task 21
def close_watch_items_tx(core: Core, task_id: str, why: str) -> int:
    """Inside core.tx(): the PR watch of `task_id` ended without a merge or a
    close (the operator stopped it, it timed out): the task's PR items
    (`WATCH_ITEMS`) close, except a notice still on its way to Telegram (an
    unsent, unseeded interrupt with a Telegram row), which `mark_sent`
    closes once sent. Raw SQL, so Core can call it inside its own
    transaction. Returns how many closed."""
    kinds = sorted(WATCH_ITEMS)
    marks = ",".join("?" * len(kinds))
    cur = core.conn.execute(
        "UPDATE attention_items SET closed_at = ? WHERE task_id = ?"
        f" AND closed_at IS NULL AND event_kind IN ({marks})"
        " AND NOT (decision = 'interrupt' AND sent_at IS NULL AND seeded = 0"
        " AND message_id IN (SELECT id FROM messages WHERE channel = 'telegram'))",
        (core.now(), task_id, *kinds),
    )
    if cur.rowcount:
        core._event("task", task_id, "attention.closed", why=why, items=cur.rowcount)
    return cur.rowcount


# end Pair Task 21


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
    """Inside core.tx(): the task is over, nothing of it stays open.

    Pair Task 4: except a final notice still on its way to Telegram (an
    unsent, unseeded interrupt with a message row whose kind a closed task
    still sends: "PR opened", the merged PR...): closing it would make the
    channel drop it (`_wanted`). It closes once sent (`mark_sent`)."""
    marks = ",".join("?" * len(KEEP_UNTIL_SENT))
    cur = core.conn.execute(
        "UPDATE attention_items SET closed_at = ? WHERE task_id = ?"
        " AND closed_at IS NULL AND NOT (decision = 'interrupt'"
        " AND sent_at IS NULL AND seeded = 0"
        " AND message_id IN (SELECT id FROM messages WHERE channel = 'telegram')"
        f" AND event_kind IN ({marks}))",
        (core.now(), task_id, *sorted(KEEP_UNTIL_SENT)),
    )
    if cur.rowcount:  # Pair Task 4: an event only when something closed
        core._event("task", task_id, "attention.closed", why=why, items=cur.rowcount)


# end Pair Task 2

# Pair Task 3: the question classifier (ruling F19: Task 5's Inbox calls it
# too, so one question is one item) and the Telegram channel's reads.

_RUN_QUESTION_KINDS = {
    "permission": "permission.asked",
    "decision": "decision.asked",
    "approval": "plan_mode.ready",
    "routine": "routine.escalated",
}
_FAILURE_KINDS = {"budget": "budget.cap", "stalled": "stall.second"}
# Pair Task 14 x 3: the stuck and crash questions carry their own items (one
# item, one push): a repeated blocker is `deliver.stuck_repeat`; a crash that
# reaches the operator is past its automatic retry, so `crash.second`.
_FAILURE_KINDS |= {"stuck_repeat": "deliver.stuck_repeat", "crash": "crash.second"}
# end Pair Task 14 x 3
# Pair Task 18
_FAILURE_KINDS["config_error"] = "config_error"
# end Pair Task 18


# 031 Task 3: body.compose -> event kind (Task 8 classifies cap and idle).
_COMPOSE_KINDS = {
    "plan": "compose.plan_ready",
    "ask": "compose.ask",
    "cap": "compose.cap",
    "idle": "compose.idle",
    "wakes": "compose.wakes",  # 057 D4
}
# end 031 Task 3


def _question_kind(q: Question) -> str:
    if q.kind == "failure":
        return _FAILURE_KINDS.get(str(q.body.get("error_kind")), "agent.escalate")
    if q.run_id is None and q.kind == "approval":
        # 031 Task 3 (F13a): a composed task's questions are its own kinds,
        # never Deliver's plan approval.
        compose = q.body.get("compose")
        if compose in _COMPOSE_KINDS:
            return _COMPOSE_KINDS[compose]
        # end 031 Task 3
        if q.body.get("gate") == "plan":
            return "deliver.plan_approval"
        return "decision.asked"
    return _RUN_QUESTION_KINDS.get(q.kind, "decision.asked")


def event_for_question(core: Core, q: Question, *, seeded: bool = False) -> Event:
    """A pending question as an attention event: blocking (R6), keyed by the
    question, under the task of its run or its workflow. `seeded`: restored
    at startup, never decided before (shown, not pushed)."""
    if q.run_id is not None:
        row = core.conn.execute(
            "SELECT task_id FROM runs WHERE id = ?", (q.run_id,)
        ).fetchone()
    else:
        row = core.conn.execute(
            "SELECT task_id FROM workflows WHERE id = ?", (q.workflow_id,)
        ).fetchone()
    # Pair Task 14 x 3: a decision and the builder's blocker on the same
    # issue share the blocker's key (`attention_key` in the body, `blocker:…`),
    # so the second question is the first one's item: no second push.
    # end Pair Task 14 x 3
    # Pair Task 18 (F11): a config error's item is keyed by the check and its
    # cause (`config_error:{repo}:{name}:{line}`, its body's `attention_key`),
    # one across deliveries.
    # end Pair Task 18
    return Event(
        kind=_question_kind(q),
        # Pair Task 4 (fix round 1): question_key is the one key rule, so
        # closing an answered question by question_key closes this item.
        key=question_key(q),
        task_id=str(row["task_id"]) if row else None,
        at=core.clock(),
        seeded=seeded,
        blocking=True,
    )


def item_for_key(core: Core, key: str) -> Item | None:
    row = core.conn.execute(
        "SELECT * FROM attention_items WHERE key = ?", (key,)
    ).fetchone()
    return _item(row) if row else None


def get_item(core: Core, item_id: str) -> Item | None:
    row = core.conn.execute(
        "SELECT * FROM attention_items WHERE id = ?", (item_id,)
    ).fetchone()
    return _item(row) if row else None


def replaced(core: Core, item_id: str) -> bool:
    row = core.conn.execute(
        "SELECT replaced_by FROM attention_items WHERE id = ?", (item_id,)
    ).fetchone()
    return bool(row and row["replaced_by"])


def unsent_interrupts(core: Core) -> list[Item]:
    """R8: interrupts decided live and never sent (a restart sends each
    once), with the message that carries them: the open ones, and those a
    newer interrupt of their task replaced while they were held (the
    channel skips one whose question is no longer pending)."""
    rows = core.conn.execute(
        "SELECT * FROM attention_items WHERE decision = 'interrupt'"
        " AND sent_at IS NULL AND seeded = 0"
        " AND (closed_at IS NULL OR replaced_by IS NOT NULL)"
        " AND message_id IS NOT NULL ORDER BY created_at, rowid"
    )
    return [_item(r) for r in rows]


# end Pair Task 3


# 086 T7: the notification monitor's reads (core/notify_watch.py)
def unsent_older_than(core: Core, at: datetime) -> list[Item]:
    """Interrupts decided live, still open and never sent, made before `at`
    (the index `attention_items_unsent` serves it). A dropped message is
    among them; a seeded one (shown, never pushed) is not."""
    rows = core.conn.execute(
        "SELECT * FROM attention_items WHERE decision = 'interrupt'"
        " AND sent_at IS NULL AND closed_at IS NULL AND seeded = 0"
        " AND created_at < ? ORDER BY created_at, rowid",
        (iso(at),),
    )
    return [_item(r) for r in rows]


# end 086 T7


# 086 T8: the web push job's read (core/web_push.py)
@dataclass(frozen=True)
class Blocking:
    id: str
    created_at: str


def blocking_since(core: Core, at: datetime | None) -> list[Blocking]:
    """Open blocking interrupts decided live (not seeded), made at or after
    `at` (None: all of them), oldest first."""
    rows = core.conn.execute(
        "SELECT id, created_at FROM attention_items WHERE decision = 'interrupt'"
        " AND blocking = 1 AND seeded = 0 AND closed_at IS NULL"
        " AND created_at >= ? ORDER BY created_at, rowid",
        (iso(at) if at is not None else "",),
    )
    return [Blocking(id=r["id"], created_at=r["created_at"]) for r in rows]


# end 086 T8
