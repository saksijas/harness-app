"""The native task rows (migration 58; 091 Task 1). Every `*_tx` writer needs
`core.tx()`; reads take the connection. Nothing here starts a run.

- `native_tasks`: one per native task (a plain manual task): its brief, its
  reviewers, direct mode, and its park and plan-approval state;
- `native_prs`: each PR the task's session opened;
- `native_wakes`: what waits for the session (a review, CI, a merge), at most
  one per (task, key).
"""

import json
import sqlite3
from dataclasses import dataclass

from switchboard.core.service import Core


def _in_tx(core: Core, who: str) -> None:
    if not core.conn.in_transaction:
        raise AssertionError(f"{who} needs core.tx()")


def _names(raw: str | None) -> tuple[str, ...]:
    return tuple(str(x) for x in json.loads(raw)) if raw else ()


@dataclass(frozen=True)
class NativeTask:
    task_id: str
    brief: str
    reviewers: tuple[str, ...]
    direct: bool
    parked_at: str | None
    park_reason: str | None
    waiting_on: tuple[str, ...]
    nudged_at: str | None
    stopped_short_at: str | None
    plan_approved_at: str | None
    plan_approved_by: str | None
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "NativeTask":
        return cls(
            task_id=row["task_id"],
            brief=row["brief"],
            reviewers=_names(row["reviewers_json"]),
            direct=bool(row["direct"]),
            parked_at=row["parked_at"],
            park_reason=row["park_reason"],
            waiting_on=_names(row["waiting_on_json"]),
            nudged_at=row["nudged_at"],
            stopped_short_at=row["stopped_short_at"],
            plan_approved_at=row["plan_approved_at"],
            plan_approved_by=row["plan_approved_by"],
            created_at=row["created_at"],
        )


@dataclass(frozen=True)
class NativePr:
    id: str
    task_id: str
    slug: str
    number: int
    url: str
    role: str
    draft: bool
    opened_at: str
    title: str = ""  # 091 Task 8

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "NativePr":
        return cls(
            id=row["id"],
            task_id=row["task_id"],
            slug=row["slug"],
            number=int(row["number"]),
            url=row["url"],
            role=row["role"],
            draft=bool(row["draft"]),
            opened_at=row["opened_at"],
            title=row["title"] or "",  # 091 Task 8
        )


@dataclass(frozen=True)
class NativeWake:
    id: str
    task_id: str
    key: str
    kind: str
    text: str
    created_at: str
    delivered_at: str | None
    run_id: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "NativeWake":
        return cls(
            id=row["id"],
            task_id=row["task_id"],
            key=row["key"],
            kind=row["kind"],
            text=row["text"],
            created_at=row["created_at"],
            delivered_at=row["delivered_at"],
            run_id=row["run_id"],
        )


# --- native_tasks ------------------------------------------------------------------


def insert_task_tx(
    core: Core,
    task_id: str,
    *,
    brief: str,
    reviewers: tuple[str, ...],
    direct: bool,
) -> NativeTask:
    _in_tx(core, "insert_task_tx")
    core.conn.execute(
        "INSERT INTO native_tasks (task_id, brief, reviewers_json, direct,"
        " created_at) VALUES (?, ?, ?, ?, ?)",
        (task_id, brief, json.dumps(list(reviewers)), int(direct), core.now()),
    )
    got = for_task(core, task_id)
    assert got is not None
    return got


def for_task(core: Core, task_id: str) -> NativeTask | None:
    row = core.conn.execute(
        "SELECT * FROM native_tasks WHERE task_id = ?", (task_id,)
    ).fetchone()
    return NativeTask.from_row(row) if row is not None else None


# 091 Task 4: park state (`service.park`); the PR rows are Task 3's (below).


def park_tx(
    core: Core, task_id: str, reason: str, waiting_on: list[str] | tuple[str, ...]
) -> None:
    """Parked now: the reason and what it waits on; both nudge marks cleared."""
    _in_tx(core, "park_tx")
    core.conn.execute(
        "UPDATE native_tasks SET parked_at = ?, park_reason = ?, waiting_on_json = ?,"
        " nudged_at = NULL, stopped_short_at = NULL WHERE task_id = ?",
        (core.now(), reason, json.dumps(list(waiting_on)), task_id),
    )


def unpark_tx(core: Core, task_id: str) -> None:
    """No longer parked (a wake was delivered); both nudge marks cleared."""
    _in_tx(core, "unpark_tx")
    core.conn.execute(
        "UPDATE native_tasks SET parked_at = NULL, park_reason = NULL,"
        " waiting_on_json = NULL, nudged_at = NULL, stopped_short_at = NULL"
        " WHERE task_id = ?",
        (task_id,),
    )


def mark_nudged_tx(core: Core, task_id: str) -> None:
    _in_tx(core, "mark_nudged_tx")
    core.conn.execute(
        "UPDATE native_tasks SET nudged_at = ? WHERE task_id = ?",
        (core.now(), task_id),
    )


def mark_stopped_short_tx(core: Core, task_id: str) -> None:
    _in_tx(core, "mark_stopped_short_tx")
    core.conn.execute(
        "UPDATE native_tasks SET stopped_short_at = ? WHERE task_id = ?",
        (core.now(), task_id),
    )


def clear_stop_marks_tx(core: Core, task_id: str) -> None:
    _in_tx(core, "clear_stop_marks_tx")
    core.conn.execute(
        "UPDATE native_tasks SET nudged_at = NULL, stopped_short_at = NULL"
        " WHERE task_id = ?",
        (task_id,),
    )


# end 091 Task 4


# --- native_prs (091 Task 3) ---------------------------------------------------------


def add_pr_tx(
    core: Core,
    task_id: str,
    *,
    slug: str,
    number: int,
    url: str,
    role: str,
    draft: bool,
    title: str = "",  # 091 Task 8
) -> NativePr | None:
    """The PR's row, new; None when the PR is already recorded (UNIQUE(slug,
    number)), for this task or any other."""
    from switchboard.core.store import new_id

    _in_tx(core, "add_pr_tx")
    cur = core.conn.execute(
        "INSERT INTO native_prs (id, task_id, slug, number, url, role, draft,"
        " opened_at, title) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(slug, number) DO NOTHING",
        (
            new_id("np"),
            task_id,
            slug,
            number,
            url,
            role,
            int(draft),
            core.now(),
            title,
        ),
    )
    if cur.rowcount == 0:
        return None
    return pr_for(core, slug, number)


def prs(core: Core, task_id: str) -> list[NativePr]:
    """The task's PRs, oldest first."""
    rows = core.conn.execute(
        "SELECT * FROM native_prs WHERE task_id = ? ORDER BY opened_at, rowid",
        (task_id,),
    ).fetchall()
    return [NativePr.from_row(r) for r in rows]


def pr_for(core: Core, slug: str, number: int) -> NativePr | None:
    row = core.conn.execute(
        "SELECT * FROM native_prs WHERE slug = ? AND number = ?", (slug, number)
    ).fetchone()
    return NativePr.from_row(row) if row is not None else None


# 091 Task 8: a recorded draft PR turned ready
def set_draft_tx(core: Core, slug: str, number: int, draft: bool) -> None:
    _in_tx(core, "set_draft_tx")
    core.conn.execute(
        "UPDATE native_prs SET draft = ? WHERE slug = ? AND number = ?",
        (int(draft), slug, number),
    )


# end 091 Task 8


# --- native_wakes (091 Task 5) -------------------------------------------------------


def add_wake_tx(core: Core, task_id: str, *, key: str, kind: str, text: str) -> bool:
    """A wake for the task's session; False when the task has `key` already
    (delivered or not)."""
    from switchboard.core.store import new_id

    _in_tx(core, "add_wake_tx")
    cur = core.conn.execute(
        "INSERT INTO native_wakes (id, task_id, key, kind, text, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(task_id, key) DO NOTHING",
        (new_id("nw"), task_id, key, kind, text, core.now()),
    )
    return cur.rowcount > 0


def wake(core: Core, task_id: str, key: str) -> NativeWake | None:
    row = core.conn.execute(
        "SELECT * FROM native_wakes WHERE task_id = ? AND key = ?", (task_id, key)
    ).fetchone()
    return NativeWake.from_row(row) if row is not None else None


def undelivered(core: Core, task_id: str) -> list[NativeWake]:
    """The task's wakes not delivered yet, oldest first."""
    rows = core.conn.execute(
        "SELECT * FROM native_wakes WHERE task_id = ? AND delivered_at IS NULL"
        " ORDER BY created_at, rowid",
        (task_id,),
    ).fetchall()
    return [NativeWake.from_row(r) for r in rows]


def tasks_with_undelivered(core: Core) -> list[str]:
    """Each task with a wake not delivered yet, oldest wake first."""
    rows = core.conn.execute(
        "SELECT task_id, MIN(rowid) AS first FROM native_wakes"
        " WHERE delivered_at IS NULL GROUP BY task_id ORDER BY first"
    ).fetchall()
    return [r["task_id"] for r in rows]


def deliver_tx(core: Core, ids: list[str] | tuple[str, ...], run_id: str) -> None:
    """The wakes `ids` were handed to the session of `run_id`, now."""
    _in_tx(core, "deliver_tx")
    now = core.now()
    for wake_id in ids:
        core.conn.execute(
            "UPDATE native_wakes SET delivered_at = ?, run_id = ?"
            " WHERE id = ? AND delivered_at IS NULL",
            (now, run_id, wake_id),
        )


def set_plan_approved_tx(core: Core, task_id: str, by: str) -> None:
    """The plan is approved (the first approval stands)."""
    _in_tx(core, "set_plan_approved_tx")
    core.conn.execute(
        "UPDATE native_tasks SET plan_approved_at = ?, plan_approved_by = ?"
        " WHERE task_id = ? AND plan_approved_at IS NULL",
        (core.now(), by, task_id),
    )


# end 091 Task 5
