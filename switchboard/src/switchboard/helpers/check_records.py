"""028 Task 2: the base results and the classes of a `test` request.

`base_checks` caches one base run per (repo, base SHA, command digest), so a
builder that asks for `test` five times pays for the base run once; the
first result is kept (INSERT OR IGNORE). `check_classes` holds one row per
failed required command of a request: its class and the head, base and
confirm results (spec 2026-11-03-028 §7). Failing ids are the candidate's
text: stored as `parsed` JSON, never hashed into a receipt.
"""

import json
import sqlite3
from typing import Any

from switchboard.helpers.failure_class import CLASSES, Classified, Side


def _need_tx(core: Any, what: str) -> None:
    if not core.conn.in_transaction:
        raise AssertionError(f"{what} needs core.tx()")


def _ids_json(ids: tuple[str, ...] | None) -> str | None:
    return None if ids is None else json.dumps(list(ids))


def get_base(
    conn: sqlite3.Connection, repo: str, base_sha: str, digest: str
) -> Side | None:
    row = conn.execute(
        "SELECT * FROM base_checks WHERE repo = ? AND base_sha = ? AND cmd_digest = ?",
        (repo, base_sha, digest),
    ).fetchone()
    if row is None:
        return None
    if row["status"] == "broken":
        return Side.not_run()
    ids = row["failing_ids_json"]
    return Side(
        row["exit_code"],
        bool(row["timed_out"]),
        False,
        row["env_cause"],
        None if ids is None else tuple(json.loads(ids)),
    )


def put_base_tx(
    core: Any,
    *,
    repo: str,
    base_sha: str,
    digest: str,
    name: str,
    side: Side,
    output_sha256: str | None,
    duration_ms: int | None,
) -> None:
    _need_tx(core, "put_base_tx")
    core.conn.execute(
        "INSERT OR IGNORE INTO base_checks (repo, base_sha, cmd_digest, name,"
        " status, exit_code, timed_out, env_cause, failing_ids_json,"
        " output_sha256, duration_ms, at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            repo,
            base_sha,
            digest,
            name,
            "broken" if side.could_not_run else "ran",
            side.exit_code,
            int(side.timed_out),
            side.env_cause,
            _ids_json(side.ids),
            output_sha256,
            duration_ms,
            core.now(),
        ),
    )


def record_class_tx(
    core: Any,
    *,
    helper_id: str,
    seq: int,
    name: str,
    head_sha: str,
    base_sha: str | None,
    classified: Classified,
    head: Side,
    base: Side | None,
    confirm: Side | None,
) -> None:
    _need_tx(core, "record_class_tx")
    core.conn.execute(
        "INSERT OR REPLACE INTO check_classes (helper_id, seq, name, head_sha,"
        " base_sha, class, head_exit, head_timed_out, base_exit, confirm_exit,"
        " new_ids_json, shared_ids_json, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            helper_id,
            seq,
            name,
            head_sha,
            base_sha,
            classified.cls,
            head.exit_code,
            int(head.timed_out),
            None if base is None else base.exit_code,
            None if confirm is None else confirm.exit_code,
            json.dumps(list(classified.new_ids)),
            json.dumps(list(classified.shared_ids)),
            core.now(),
        ),
    )


def class_counts(conn: sqlite3.Connection, helper_id: str) -> dict[str, int] | None:
    """Counts per class of one request, in class order; None without rows."""
    rows = conn.execute(
        "SELECT class, COUNT(*) AS n FROM check_classes WHERE helper_id = ?"
        " GROUP BY class",
        (helper_id,),
    ).fetchall()
    if not rows:
        return None
    got = {r["class"]: r["n"] for r in rows}
    return {c: got[c] for c in CLASSES if c in got}
