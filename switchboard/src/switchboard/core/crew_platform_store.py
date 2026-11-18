"""What the platform repo's `crew needs` last said, and what the operator did
about it (088 T6). The refresh job saves a snapshot; the desk API reads it, so
a request never runs crew.py. Sync, over `core.conn`; writes in `core.tx()`
(the shape of persona_store). Timestamps arrive as ISO strings from the
caller."""

import hashlib
import json

from switchboard.core.crew_platform import NeedItem, NeedsDoc
from switchboard.core.service import Core

KEEP = 50


def save_snapshot(
    core: Core, at: str, doc: NeedsDoc | None, reason: str | None
) -> None:
    """A snapshot is ok when it carries a doc; otherwise it is a failure with
    its reason. Keeps the newest KEEP rows, plus the newest ok row even when
    a run of failures has pushed it out (latest() still needs its doc)."""
    ok = doc is not None
    text = doc.model_dump_json(by_alias=True) if doc is not None else "null"
    with core.tx() as conn:
        conn.execute(
            "INSERT INTO crew_needs_snapshots (at, ok, doc, reason)"
            " VALUES (?, ?, ?, ?)",
            (at, int(ok), text, None if ok else reason),
        )
        conn.execute(
            "DELETE FROM crew_needs_snapshots WHERE id NOT IN"
            " (SELECT id FROM crew_needs_snapshots ORDER BY id DESC LIMIT ?)"
            " AND id NOT IN (SELECT id FROM crew_needs_snapshots"
            " WHERE ok = 1 ORDER BY id DESC LIMIT 1)",
            (KEEP,),
        )


def latest(core: Core) -> tuple[NeedsDoc | None, str | None, str | None]:
    """(doc, as_of, stale_since): the newest ok row's doc and time, and the
    time of the oldest failure after it (None when the last run was ok)."""
    ok = core.conn.execute(
        "SELECT id, at, doc FROM crew_needs_snapshots WHERE ok = 1"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()
    after = ok["id"] if ok is not None else 0
    bad = core.conn.execute(
        "SELECT at FROM crew_needs_snapshots WHERE ok = 0 AND id > ?"
        " ORDER BY id LIMIT 1",
        (after,),
    ).fetchone()
    stale = bad["at"] if bad is not None else None
    if ok is None:
        return None, None, stale
    return NeedsDoc.model_validate_json(ok["doc"]), ok["at"], stale


# 088 T11
def stale_reason(core: Core) -> str | None:
    """Why the newest failure after the last ok snapshot failed (None when
    the last run was ok)."""
    ok = core.conn.execute(
        "SELECT id FROM crew_needs_snapshots WHERE ok = 1 ORDER BY id DESC LIMIT 1"
    ).fetchone()
    row = core.conn.execute(
        "SELECT reason FROM crew_needs_snapshots WHERE ok = 0 AND id > ?"
        " ORDER BY id DESC LIMIT 1",
        (ok["id"] if ok is not None else 0,),
    ).fetchone()
    return row["reason"] if row is not None else None


# end 088 T11
def skip_marker(item: NeedItem) -> str:
    """What an ask looks like now: its kind, question, default, due date and
    PR. `crew needs` carries no comment count, so a skip lasts until one of
    these changes (088 T7 decision; 088 R2: no recommendation)."""
    seen = item.model_dump(include={"kind", "question", "default", "by_date", "pr"})
    text = json.dumps(seen, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def skip(core: Core, ask_id: str, marker: str) -> None:
    """Skip an ask until its marker (`skip_marker`) changes."""
    with core.tx() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO crew_platform_marks"
            " (ask_id, kind, marker, at) VALUES (?, 'skipped', ?, ?)",
            (ask_id, marker, core.now()),
        )


def skipped(core: Core) -> set[tuple[str, str]]:
    return {
        (r["ask_id"], r["marker"])
        for r in core.conn.execute(
            "SELECT ask_id, marker FROM crew_platform_marks WHERE kind = 'skipped'"
        )
    }


def mark_sent(core: Core, ask_id: str, kind: str) -> bool:
    """True the first time an ask of this kind is marked sent, False after."""
    with core.tx() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO crew_platform_marks"
            " (ask_id, kind, marker, at) VALUES (?, 'sent', ?, ?)",
            (ask_id, kind, core.now()),
        )
        return cur.rowcount == 1
