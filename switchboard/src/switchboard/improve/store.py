"""The self-improvement rows (migration 19): findings and model spend. Every
`*_tx` helper needs `core.tx()`; reads take the connection. Nothing here talks
to a model."""

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from switchboard.core.store import iso, new_id


def _in_tx(conn: sqlite3.Connection, who: str) -> None:
    if not conn.in_transaction:
        raise AssertionError(f"{who} needs core.tx()")


def week_of(now: datetime) -> str:
    """The ISO week (in UTC) a spend counts into, e.g. `2026-W42`. A naive
    datetime is refused: its week would depend on the host's zone."""
    if now.tzinfo is None:
        raise ValueError("week_of needs a timezone-aware datetime")
    year, week, _ = now.astimezone(UTC).isocalendar()
    return f"{year}-W{week:02d}"


def upsert_finding_tx(
    conn: sqlite3.Connection,
    *,
    source: str,
    kind: str,
    fingerprint: str,
    title: str,
    summary: str,
    detail_md: str,
    evidence: dict[str, Any],
    est_usd_saved: float | None = None,
    est_minutes_saved: float | None = None,
    now: datetime,
) -> tuple[str, bool]:
    """Insert a `new` finding, or return the existing one for the fingerprint
    untouched (so a dismissed finding never comes back as `new`). Returns
    (id, created)."""
    _in_tx(conn, "upsert_finding_tx")
    row = conn.execute(
        "SELECT id, state, evidence_json FROM improve_findings WHERE fingerprint = ?",
        (fingerprint,),
    ).fetchone()
    if row is not None:
        # Pair Task 4 (noise fix 2): a finding still `new` takes the new
        # evidence's sessions; any other state is left as it is.
        # asks Task 1: an asks finding merges by question ids instead.
        if row["state"] == "new" and source == "asks":
            _merge_asks_tx(
                conn, row, evidence, now,
                title=title, summary=summary, detail_md=detail_md,
            )  # fmt: skip
        elif row["state"] == "new":
            _merge_sessions_tx(conn, row, evidence, now)
        # end Pair Task 4
        return str(row["id"]), False
    fid = new_id("imp")
    at = iso(now)
    conn.execute(
        "INSERT INTO improve_findings (id, source, kind, fingerprint, title,"
        " summary, detail_md, evidence_json, est_usd_saved, est_minutes_saved,"
        " state, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,'new',?,?)",
        (fid, source, kind, fingerprint, title, summary, detail_md,
         json.dumps(evidence, sort_keys=True), est_usd_saved, est_minutes_saved,
         at, at),
    )  # fmt: skip
    return fid, True


# Pair Task 4 (noise fix 2)
def _merge_sessions_tx(
    conn: sqlite3.Connection, row: sqlite3.Row, evidence: dict[str, Any], now: datetime
) -> None:
    """Join `evidence`'s session ids into the finding's. The counts
    (occurrences, tokens, cost) are summed only over sessions counted once:
    a re-mine that saw every known session too brings the whole total; one
    that saw none of them is added; a partial overlap keeps the larger."""
    old = json.loads(row["evidence_json"] or "{}")
    known = {str(i) for i in old.get("session_ids") or []}
    incoming = {str(i) for i in evidence.get("session_ids") or []}
    if incoming <= known:
        return
    merged = {**old, "session_ids": sorted(known | incoming)}
    merged["sessions"] = len(merged["session_ids"])
    for k in ("occurrences", "tokens", "usd"):
        if k not in evidence:
            continue
        a, b = float(old.get(k) or 0), float(evidence[k] or 0)
        total = b if incoming >= known else a + b if not incoming & known else max(a, b)
        merged[k] = round(total, 4) if k == "usd" else int(total)
    conn.execute(
        "UPDATE improve_findings SET evidence_json = ?, updated_at = ? WHERE id = ?",
        (json.dumps(merged, sort_keys=True), iso(now), row["id"]),
    )


# end Pair Task 4


# asks Task 1
def _merge_asks_tx(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    evidence: dict[str, Any],
    now: datetime,
    *,
    title: str,
    summary: str,
    detail_md: str,
) -> None:
    """A re-run of the asks check into a `new` asks finding. Each run counts
    its whole window again, so by question ids, as `_merge_sessions_tx`: no
    new id, nothing changes; every known id seen too, the run's count; none
    of them (the window moved on), the sum; a partial overlap, the larger.
    The labeller's title and summary stay; Core's own (a grant idea, or one
    not labelled yet) follow the new count. The offer and the label mark are
    kept as they were."""
    old = json.loads(row["evidence_json"] or "{}")
    known = {str(i) for i in old.get("question_ids") or []}
    incoming = {str(i) for i in evidence.get("question_ids") or []}
    if incoming <= known:
        return
    a, b = int(old.get("count") or 0), int(evidence.get("count") or 0)
    count = b if incoming >= known else a + b if not incoming & known else max(a, b)
    keep = {k: old[k] for k in ("labelled", "offer") if k in old}
    merged = {**evidence, **keep, "count": count}
    sets, args = (
        ["evidence_json = ?", "detail_md = ?"],
        [json.dumps(merged, sort_keys=True), detail_md],
    )
    if old.get("offer") or not old.get("labelled"):
        sets += ["title = ?", "summary = ?"]
        args += [title, summary]
    conn.execute(
        f"UPDATE improve_findings SET {', '.join(sets)}, updated_at = ? WHERE id = ?",
        (*args, iso(now), row["id"]),
    )


# end asks Task 1


def set_state_tx(
    conn: sqlite3.Connection,
    finding_id: str,
    state: str,
    *,
    now: datetime,
    task_id: str | None = None,
    # P5a Task 7: a conditional write (a claim); None keeps the plain write.
    expect: tuple[str, ...] | None = None,
    # end P5a Task 7
) -> bool:
    """Move a finding to `state` (keeping its task unless one is given), only
    from a state in `expect` when given. False when there is no such finding
    or it is not in an expected state."""
    _in_tx(conn, "set_state_tx")
    guard, args = "", ()
    if expect:
        guard = f" AND state IN ({','.join('?' * len(expect))})"
        args = expect
    cur = conn.execute(
        "UPDATE improve_findings SET state = ?, task_id = COALESCE(?, task_id),"
        f" updated_at = ? WHERE id = ?{guard}",
        (state, task_id, iso(now), finding_id, *args),
    )
    return cur.rowcount == 1


def findings(
    conn: sqlite3.Connection, *, state: str | None = None
) -> list[sqlite3.Row]:
    """Oldest first; `state` filters."""
    if state is None:
        return conn.execute(
            "SELECT * FROM improve_findings ORDER BY created_at, rowid"
        ).fetchall()
    return conn.execute(
        "SELECT * FROM improve_findings WHERE state = ? ORDER BY created_at, rowid",
        (state,),
    ).fetchall()


def record_spend_tx(
    conn: sqlite3.Connection, *, source: str, model: str, usd: float, now: datetime
) -> None:
    _in_tx(conn, "record_spend_tx")
    conn.execute(
        "INSERT INTO improve_spend (source, model, usd, week, at) VALUES (?,?,?,?,?)",
        (source, model, usd, week_of(now), iso(now)),
    )


def week_spend(conn: sqlite3.Connection, week: str) -> float:
    row = conn.execute(
        "SELECT COALESCE(SUM(usd), 0) FROM improve_spend WHERE week = ?", (week,)
    ).fetchone()
    return float(row[0])


# P5a Task 4
# asks Task 1: of any of `sources` (was `unlabelled_miner`)
def unlabelled(
    conn: sqlite3.Connection, sources: tuple[str, ...], limit: int
) -> list[sqlite3.Row]:
    """`new` findings of `sources` the labeller has not labelled yet, oldest
    first. A grant idea is stored labelled (by Core), so it never shows."""
    marks = ",".join("?" * len(sources))
    return conn.execute(
        f"SELECT * FROM improve_findings WHERE source IN ({marks}) AND state = 'new'"
        " AND json_extract(evidence_json, '$.labelled') IS NULL"
        " ORDER BY created_at, rowid LIMIT ?",
        (*sources, limit),
    ).fetchall()


# end asks Task 1


def apply_label_tx(
    conn: sqlite3.Connection,
    finding_id: str,
    *,
    title: str,
    kind: str,
    summary: str,
    est_minutes_saved: float | None,
    now: datetime,
) -> bool:
    """Set a `new` finding's title, kind, summary and minutes estimate and
    mark it labelled (`evidence.labelled`), so it is not sent again. Nothing
    else changes; False when the finding is gone or no longer `new`.
    asks Task 3: never a finding with a grant offer (Core titles those)."""
    _in_tx(conn, "apply_label_tx")
    cur = conn.execute(
        "UPDATE improve_findings SET title = ?, kind = ?, summary = ?,"
        " est_minutes_saved = ?,"
        " evidence_json = json_set(evidence_json, '$.labelled', json('true')),"
        " updated_at = ? WHERE id = ? AND state = 'new'"
        " AND json_extract(evidence_json, '$.offer') IS NULL",  # asks Task 3
        (title, kind, summary, est_minutes_saved, iso(now), finding_id),
    )
    return cur.rowcount == 1


# end P5a Task 4


# 032 Task 4: the Research Scout's proposals (and the seam for 033)
def proposals(
    conn: sqlite3.Connection, *, state: str | None = None
) -> list[sqlite3.Row]:
    """Findings that are rated proposals (`evidence.proposal`), ranked: the
    rating first, then the newest. A proposal's outcome is its state
    (`started`, `dismissed`, `done`) next to its rating and kind."""
    where = "json_extract(evidence_json, '$.proposal.rating') IS NOT NULL"
    args: tuple[Any, ...] = ()
    if state is not None:
        where += " AND state = ?"
        args = (state,)
    return conn.execute(
        f"SELECT * FROM improve_findings WHERE {where} ORDER BY"
        " json_extract(evidence_json, '$.proposal.rating') DESC,"
        " created_at DESC, rowid DESC",
        args,
    ).fetchall()


# end 032 Task 4
