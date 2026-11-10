"""055 Task 1: the review conversation's rows (migration 39, spec D3).

`gh_review_rounds`: one row per verdict Core posted, unique per (PR,
reviewed SHA), which is what makes a post idempotent. `gh_review_findings`:
one row per finding, numbered per PR and never reused; "open" means not
`accepted` (it still needs an answer or a recheck). `gh_review_seen`: the
PR items (`<kind>:<gh id>`) a conversation pass already read. Readers are
plain SELECTs; the `_tx` writers need `core.tx()`.
"""

import sqlite3
from dataclasses import dataclass, fields
from typing import Any, Self

from switchboard.core.service import Core
from switchboard.core.store import new_id


@dataclass(frozen=True)
class Round:
    id: str
    task_id: str
    slug: str
    number: int
    round: int
    reviewed_sha: str
    verdict: str  # approve | changes
    review_id: int | None
    reviewer_agent: str | None
    state: str  # builder | recheck | approved | capped | done
    recheck_head: str | None
    posted_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


@dataclass(frozen=True)
class Finding:
    slug: str
    number: int
    n: int
    task_id: str
    source: str  # reviewer | operator
    severity: str
    path: str | None
    line: int | None
    text: str
    comment_id: int | None
    state: str  # open | answered | accepted
    answer_kind: str | None  # delta | disagree | process (070: declined)
    answer_sha: str | None
    answer_text: str | None
    round: int

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))

    @property
    def where(self) -> str:
        if self.path and self.line:
            return f"{self.path}:{self.line}"
        return self.path or "general"


_ROUND_COLS = frozenset(f.name for f in fields(Round)) - {"id"}
_FINDING_COLS = frozenset(f.name for f in fields(Finding))


def _need_tx(core: Core, who: str) -> None:
    if not core.conn.in_transaction:
        raise AssertionError(f"{who} needs core.tx()")


def _set(cols: dict[str, Any], allowed: frozenset[str]) -> tuple[str, list[Any]]:
    bad = set(cols) - allowed
    if bad:
        raise ValueError(f"unknown columns {sorted(bad)}")
    return ", ".join(f"{k} = ?" for k in cols), list(cols.values())


# --- rounds -------------------------------------------------------------------


def round_at(
    conn: sqlite3.Connection, slug: str, number: int, sha: str
) -> Round | None:
    row = conn.execute(
        "SELECT * FROM gh_review_rounds WHERE slug = ? AND number = ?"
        " AND reviewed_sha = ?",
        (slug, number, sha),
    ).fetchone()
    return Round.from_row(row) if row else None


def latest_round(conn: sqlite3.Connection, slug: str, number: int) -> Round | None:
    row = conn.execute(
        "SELECT * FROM gh_review_rounds WHERE slug = ? AND number = ?"
        " ORDER BY round DESC, posted_at DESC LIMIT 1",
        (slug, number),
    ).fetchone()
    return Round.from_row(row) if row else None


def changes_rounds(conn: sqlite3.Connection, slug: str, number: int) -> int:
    """The `changes` verdicts posted on the PR (the cap counts these)."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM gh_review_rounds WHERE slug = ? AND number = ?"
        " AND verdict = 'changes'",
        (slug, number),
    ).fetchone()
    return int(row["n"])


def add_round_tx(core: Core, **cols: Any) -> Round:
    _need_tx(core, "add_round_tx")
    cols = {"posted_at": core.now(), "recheck_head": None, **cols}
    _set(cols, _ROUND_COLS)
    rid = new_id("rr")
    keys = ["id", *cols]
    core.conn.execute(
        f"INSERT INTO gh_review_rounds ({', '.join(keys)})"
        f" VALUES ({', '.join('?' for _ in keys)})",
        [rid, *cols.values()],
    )
    row = core.conn.execute(
        "SELECT * FROM gh_review_rounds WHERE id = ?", (rid,)
    ).fetchone()
    return Round.from_row(row)


def set_round_tx(core: Core, round_id: str, **cols: Any) -> None:
    _need_tx(core, "set_round_tx")
    sql, vals = _set(cols, _ROUND_COLS)
    core.conn.execute(
        f"UPDATE gh_review_rounds SET {sql} WHERE id = ?", [*vals, round_id]
    )


def rounds_for_task(conn: sqlite3.Connection, task_id: str) -> list[Round]:
    rows = conn.execute(
        "SELECT * FROM gh_review_rounds WHERE task_id = ? ORDER BY round, posted_at",
        (task_id,),
    )
    return [Round.from_row(r) for r in rows]


# --- findings -----------------------------------------------------------------


def findings(
    conn: sqlite3.Connection, slug: str, number: int, *, open_only: bool = False
) -> list[Finding]:
    sql = "SELECT * FROM gh_review_findings WHERE slug = ? AND number = ?"
    if open_only:
        sql += " AND state != 'accepted'"
    rows = conn.execute(sql + " ORDER BY n", (slug, number))
    return [Finding.from_row(r) for r in rows]


def finding(conn: sqlite3.Connection, slug: str, number: int, n: int) -> Finding | None:
    row = conn.execute(
        "SELECT * FROM gh_review_findings WHERE slug = ? AND number = ? AND n = ?",
        (slug, number, n),
    ).fetchone()
    return Finding.from_row(row) if row else None


def next_n(conn: sqlite3.Connection, slug: str, number: int) -> int:
    row = conn.execute(
        "SELECT MAX(n) AS n FROM gh_review_findings WHERE slug = ? AND number = ?",
        (slug, number),
    ).fetchone()
    return int(row["n"] or 0) + 1


def add_finding_tx(core: Core, **cols: Any) -> Finding:
    _need_tx(core, "add_finding_tx")
    _set(cols, _FINDING_COLS)
    keys = list(cols)
    core.conn.execute(
        f"INSERT INTO gh_review_findings ({', '.join(keys)})"
        f" VALUES ({', '.join('?' for _ in keys)})",
        list(cols.values()),
    )
    got = finding(core.conn, cols["slug"], cols["number"], cols["n"])
    assert got is not None
    return got


def set_finding_tx(core: Core, slug: str, number: int, n: int, **cols: Any) -> None:
    _need_tx(core, "set_finding_tx")
    sql, vals = _set(cols, _FINDING_COLS - {"slug", "number", "n"})
    core.conn.execute(
        f"UPDATE gh_review_findings SET {sql} WHERE slug = ? AND number = ? AND n = ?",
        [*vals, slug, number, n],
    )


# --- seen items ---------------------------------------------------------------


def seen(conn: sqlite3.Connection, slug: str, number: int, item: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM gh_review_seen WHERE slug = ? AND number = ? AND item = ?",
            (slug, number, item),
        ).fetchone()
        is not None
    )


def mark_seen_tx(core: Core, slug: str, number: int, item: str) -> None:
    _need_tx(core, "mark_seen_tx")
    core.conn.execute(
        "INSERT OR IGNORE INTO gh_review_seen (slug, number, item) VALUES (?, ?, ?)",
        (slug, number, item),
    )
