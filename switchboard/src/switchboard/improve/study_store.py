"""The Research Scout's study queue (032 Task 1, migration 44). Every `*_tx`
helper needs `core.tx()`; reads take the connection. Nothing here talks to a
model or the network.

A row is one study of one project (`kind='repo'`) or page (`kind='web'`):
`queued` -> `studying` (its task) -> `studied` | `failed`. A url is open
(queued or studying) at most once (a partial unique index); a studied or
failed one may be queued again as a new row (a follow-up, a retry)."""

import sqlite3
from datetime import datetime

from switchboard.core.store import iso, new_id
from switchboard.improve.store import _in_tx

OPEN = ("queued", "studying")


def open_row(conn: sqlite3.Connection, url: str) -> sqlite3.Row | None:
    return conn.execute(  # type: ignore[no-any-return]
        "SELECT * FROM improve_studies WHERE url = ?"
        " AND state IN ('queued','studying')",
        (url,),
    ).fetchone()


def queue_tx(
    conn: sqlite3.Connection,
    *,
    url: str,
    kind: str,
    source: str,
    now: datetime,
    prev_report: str | None = None,
) -> tuple[str, bool]:
    """(id, created): a new `queued` row, or the open row of the same url
    untouched."""
    _in_tx(conn, "queue_tx")
    row = open_row(conn, url)
    if row is not None:
        return str(row["id"]), False
    sid = new_id("stu")
    at = iso(now)
    conn.execute(
        "INSERT INTO improve_studies (id, url, kind, source, state, prev_report,"
        " created_at, updated_at) VALUES (?,?,?,?,'queued',?,?,?)",
        (sid, url, kind, source, prev_report, at, at),
    )
    return sid, True


def next_queued(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """The oldest queued study (a capped week's leftovers come first)."""
    return conn.execute(  # type: ignore[no-any-return]
        "SELECT * FROM improve_studies WHERE state = 'queued'"
        " ORDER BY created_at, rowid LIMIT 1"
    ).fetchone()


def studying(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(  # type: ignore[no-any-return]
        "SELECT * FROM improve_studies WHERE state = 'studying'"
        " ORDER BY started_at, rowid LIMIT 1"
    ).fetchone()


def for_task(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
    """The study whose run is task `task_id` (any state), or None."""
    return conn.execute(  # type: ignore[no-any-return]
        "SELECT * FROM improve_studies WHERE task_id = ?", (task_id,)
    ).fetchone()


def get(conn: sqlite3.Connection, study_id: str) -> sqlite3.Row | None:
    return conn.execute(  # type: ignore[no-any-return]
        "SELECT * FROM improve_studies WHERE id = ?", (study_id,)
    ).fetchone()


def claim_tx(
    conn: sqlite3.Connection,
    study_id: str,
    *,
    task_id: str,
    sha: str | None,
    now: datetime,
) -> bool:
    """`queued` -> `studying` with its task, only while still queued and no
    other study is studying (one at a time): the compare-and-set."""
    _in_tx(conn, "claim_tx")
    at = iso(now)
    cur = conn.execute(
        "UPDATE improve_studies SET state = 'studying', task_id = ?, sha = ?,"
        " started_at = ?, updated_at = ? WHERE id = ? AND state = 'queued'"
        " AND NOT EXISTS (SELECT 1 FROM improve_studies WHERE state = 'studying')",
        (task_id, sha, at, at, study_id),
    )
    return cur.rowcount == 1


def finish_tx(
    conn: sqlite3.Connection,
    study_id: str,
    state: str,
    *,
    now: datetime,
    reason: str | None = None,
    report: str | None = None,
    expect: tuple[str, ...] = OPEN,
) -> bool:
    """An open study to `studied` or `failed` (with a short Core-made reason
    or the report path). False when it is no longer in `expect`."""
    _in_tx(conn, "finish_tx")
    if state not in ("studied", "failed"):
        raise ValueError(f"finish_tx: {state!r}")
    at = iso(now)
    marks = ",".join("?" * len(expect))
    cur = conn.execute(
        "UPDATE improve_studies SET state = ?, reason = ?, report = ?,"
        " studied_at = CASE WHEN ? = 'studied' THEN ? ELSE studied_at END,"
        f" updated_at = ? WHERE id = ? AND state IN ({marks})",
        (state, reason, report, state, at, at, study_id, *expect),
    )
    return cur.rowcount == 1


def rows(conn: sqlite3.Connection, limit: int = 50) -> list[sqlite3.Row]:
    """Newest first, for the Improve page."""
    return conn.execute(
        "SELECT * FROM improve_studies ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (limit,),
    ).fetchall()


def last_studied(conn: sqlite3.Connection) -> dict[str, str]:
    """url -> the newest `studied_at` of a studied row."""
    return {
        r["url"]: r["at"]
        for r in conn.execute(
            "SELECT url, MAX(studied_at) AS at FROM improve_studies"
            " WHERE state = 'studied' GROUP BY url"
        )
    }


def known_urls(conn: sqlite3.Connection) -> set[str]:
    """Every url ever queued (any state): discovery never queues them again."""
    return {r["url"] for r in conn.execute("SELECT DISTINCT url FROM improve_studies")}
