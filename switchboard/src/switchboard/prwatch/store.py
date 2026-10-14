"""The PR watcher's rows (migration 16): watches, comment/review items,
judgements and notice dedupe. Every `*_tx` helper needs `core.tx()`; reads
take the connection. Nothing here talks to GitHub."""

import json
import sqlite3
from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

from switchboard.config import PrWatchSettings
from switchboard.core.store import iso, new_id

StopReason = Literal["merged", "closed", "operator", "timeout"]


class ItemLike(Protocol):
    """What `upsert_items_tx` reads of a fetched comment or review (Task 1's
    `GhItem` satisfies it)."""

    kind: str
    gh_id: int
    author: str
    association: str
    body: str
    created_at: str
    path: str | None
    line: int | None
    commit_id: str | None
    in_reply_to: int | None
    review_state: str | None


@dataclass(frozen=True)
class WatchRow:
    id: str
    url: str
    slug: str
    number: int
    task_id: str | None
    origin: str
    state: str
    stop_reason: str | None
    pr_state: str | None
    head_sha: str | None
    head_seen_at: str | None
    base_ref: str | None
    head_ref: str | None
    checks: str
    checks_json: str
    errors: int
    last_error: str | None
    next_poll_at: str
    last_poll_at: str | None
    deadline_at: str
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "WatchRow":
        return cls(**{f.name: row[f.name] for f in fields(cls)})


def _in_tx(conn: sqlite3.Connection, who: str) -> None:
    if not conn.in_transaction:
        raise AssertionError(f"{who} needs core.tx()")


def _event(
    conn: sqlite3.Connection, now: datetime, watch_id: str, kind: str, **data: Any
) -> None:
    conn.execute(
        "INSERT INTO events (at, subject_type, subject_id, kind, data_json)"
        " VALUES (?, 'pr_watch', ?, ?, ?)",
        (iso(now), watch_id, kind, json.dumps(data, sort_keys=True)),
    )


def get_watch(conn: sqlite3.Connection, watch_id: str) -> WatchRow | None:
    row = conn.execute("SELECT * FROM pr_watches WHERE id = ?", (watch_id,)).fetchone()
    return WatchRow.from_row(row) if row else None


def live_watches(conn: sqlite3.Connection) -> list[WatchRow]:
    """Watching or parked, oldest first."""
    rows = conn.execute(
        "SELECT * FROM pr_watches WHERE state != 'stopped' ORDER BY created_at, rowid"
    )
    return [WatchRow.from_row(r) for r in rows]


def due_watches(conn: sqlite3.Connection, now: datetime) -> list[WatchRow]:
    """Watching (not parked) and past `next_poll_at`, most overdue first."""
    rows = conn.execute(
        "SELECT * FROM pr_watches WHERE state = 'watching' AND next_poll_at <= ?"
        " ORDER BY next_poll_at, rowid",
        (iso(now),),
    )
    return [WatchRow.from_row(r) for r in rows]


# P2 final
def parked_past_deadline(conn: sqlite3.Connection, now: datetime) -> list[WatchRow]:
    rows = conn.execute(
        "SELECT * FROM pr_watches WHERE state = 'parked' AND deadline_at <= ?"
        " ORDER BY rowid",
        (iso(now),),
    )
    return [WatchRow.from_row(r) for r in rows]


# end P2 final


def watch_for_task(conn: sqlite3.Connection, task_id: str) -> WatchRow | None:
    """The task's newest watch (live first)."""
    row = conn.execute(
        "SELECT * FROM pr_watches WHERE task_id = ?"
        " ORDER BY state = 'stopped', created_at DESC, rowid DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    return WatchRow.from_row(row) if row else None


# P2 Task 5
def watch_for_pr(conn: sqlite3.Connection, slug: str, number: int) -> WatchRow | None:
    """The PR's newest watch (live first)."""
    row = conn.execute(
        "SELECT * FROM pr_watches WHERE slug = ? AND number = ?"
        " ORDER BY state = 'stopped', created_at DESC, rowid DESC LIMIT 1",
        (slug, number),
    ).fetchone()
    return WatchRow.from_row(row) if row else None


# P2 final
LOGIN_KV = "prwatch.login"

# The one definition of an open item (alias `i`; one `?`: Switchboard's own
# gh login, '' when not known yet): not baseline, not ignored, not by our
# login, verdict not `fixed`; not a reply under a root that is `fixed`; not a
# review with an empty body (an empty APPROVED review included).
OPEN_ITEM_SQL = (
    "i.baseline = 0 AND i.ignored = 0 AND COALESCE(i.verdict, '') != 'fixed'"
    " AND i.author != ?"
    " AND NOT (i.kind = 'review' AND TRIM(i.body) = '')"
    " AND NOT (i.kind = 'review_comment' AND i.in_reply_to IS NOT NULL"
    " AND EXISTS (SELECT 1 FROM pr_watch_items r WHERE r.watch_id = i.watch_id"
    " AND r.kind = 'review_comment' AND r.gh_id = i.in_reply_to"
    " AND r.verdict = 'fixed'))"
)


def own_login(conn: sqlite3.Connection) -> str:
    """Switchboard's gh login as the poller last read it ('' before that)."""
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (LOGIN_KV,)).fetchone()
    return row["value"] if row else ""


def open_comment_count(conn: sqlite3.Connection, watch_id: str) -> int:
    """The watch's open items (see `OPEN_ITEM_SQL`)."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM pr_watch_items i WHERE i.watch_id = ? AND "
        + OPEN_ITEM_SQL,
        (watch_id, own_login(conn)),
    ).fetchone()
    return int(row["n"])


# end P2 final
# end P2 Task 5


def start_watch_tx(
    conn: sqlite3.Connection,
    *,
    slug: str,
    number: int,
    url: str,
    task_id: str | None,
    origin: Literal["delivery", "manual"],
    now: datetime,
    settings: PrWatchSettings,
) -> tuple[WatchRow, bool]:
    """The live watch of this PR, or a new one (`True`): due now, with a
    deadline `settings.deadline_days` out."""
    _in_tx(conn, "start_watch_tx")
    row = conn.execute(
        "SELECT * FROM pr_watches WHERE slug = ? AND number = ? AND state != 'stopped'",
        (slug, number),
    ).fetchone()
    if row is not None:
        return WatchRow.from_row(row), False
    watch_id = new_id("pw")
    stamp = iso(now)
    conn.execute(
        "INSERT INTO pr_watches (id, url, slug, number, task_id, origin, state,"
        " next_poll_at, deadline_at, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, 'watching', ?, ?, ?, ?)",
        (
            watch_id, url, slug, number, task_id, origin, stamp,
            iso(now + timedelta(days=settings.deadline_days)), stamp, stamp,
        ),
    )  # fmt: skip
    _event(
        conn, now, watch_id, "pr_watch.started",
        slug=slug, number=number, origin=origin, task_id=task_id,
    )  # fmt: skip
    watch = get_watch(conn, watch_id)
    assert watch is not None
    return watch, True


def stop_watch_tx(
    conn: sqlite3.Connection, watch_id: str, reason: StopReason, now: datetime
) -> bool:
    """Stop a live watch; False when it is unknown or already stopped."""
    _in_tx(conn, "stop_watch_tx")
    cur = conn.execute(
        "UPDATE pr_watches SET state = 'stopped', stop_reason = ?, updated_at = ?"
        " WHERE id = ? AND state != 'stopped'",
        (reason, iso(now), watch_id),
    )
    if cur.rowcount == 0:
        return False
    _event(conn, now, watch_id, "pr_watch.stopped", reason=reason)
    return True


def rewatch_tx(conn: sqlite3.Connection, watch_id: str, now: datetime) -> bool:
    """Parked back to watching, errors cleared, due now; False if not parked."""
    _in_tx(conn, "rewatch_tx")
    stamp = iso(now)
    cur = conn.execute(
        "UPDATE pr_watches SET state = 'watching', errors = 0, last_error = NULL,"
        " next_poll_at = ?, updated_at = ? WHERE id = ? AND state = 'parked'",
        (stamp, stamp, watch_id),
    )
    if cur.rowcount == 0:
        return False
    _event(conn, now, watch_id, "pr_watch.rewatched")
    return True


def upsert_items_tx(
    conn: sqlite3.Connection,
    watch_id: str,
    items: list[ItemLike],
    *,
    baseline: bool,
    cap: int,
) -> list[tuple[str, int]]:
    """Record fetched items (bodies cut to `cap`). Returns the `(kind, gh_id)`
    keys that were not stored before; known items are left untouched, so a
    verdict or `ignored` flag survives a re-poll. `baseline` marks the new
    ones as already seen (the first poll)."""
    _in_tx(conn, "upsert_items_tx")
    new: list[tuple[str, int]] = []
    for it in items:
        cur = conn.execute(
            "INSERT OR IGNORE INTO pr_watch_items (watch_id, kind, gh_id, author,"
            " association, body, created_at, path, line, commit_id, in_reply_to,"
            " review_state, baseline) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                watch_id, it.kind, it.gh_id, it.author, it.association,
                it.body[:cap], it.created_at, it.path, it.line, it.commit_id,
                it.in_reply_to, it.review_state, 1 if baseline else 0,
            ),
        )  # fmt: skip
        if cur.rowcount:
            new.append((it.kind, it.gh_id))
    return new
