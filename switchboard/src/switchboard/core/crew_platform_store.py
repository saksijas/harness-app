"""What the platform repo's `crew needs` last said, and what the operator did
about it (088 T6). The refresh job saves a snapshot; the desk API reads it, so
a request never runs crew.py. Sync, over `core.conn`; writes in `core.tx()`
(the shape of persona_store). Timestamps arrive as ISO strings from the
caller."""

from switchboard.core.crew_platform import NeedsDoc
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


def skip(core: Core, ask_id: str, marker: str) -> None:
    """Skip an ask until its comment count (the marker) changes."""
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
