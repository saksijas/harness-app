"""034 Task 1: the gate checklist (spec 2026-11-03-034).

The gate's checks are rows of `gate_checks` (migration 35 seeds the eight:
034's six live checks and 030's L1 and L3). The operator records pass or
fail for each, with a note and an evidence link, through the API, Telegram
`/gate` or the orchestrator on the operator's own message. Results are
append-only; a check's state is its newest result, and the gate passes when
every check's newest result is a pass. A record is a `gate.recorded` event
and never an attention item: recording is not an interrupt.
"""

import sqlite3
from dataclasses import dataclass, field
from typing import Literal

from switchboard.core.service import Core

RESULTS = ("pass", "fail")
BY = ("operator", "orchestrator")
VIA = ("web", "telegram", "chat")
NOTE_MAX = 1000
URL_MAX = 500

Result = Literal["pass", "fail"]


class GateError(ValueError):
    """A record refused; the message says why, in words for the operator."""


@dataclass(frozen=True)
class GateResult:
    id: int
    check_id: str
    result: str
    note: str
    evidence_url: str | None
    by: str
    via: str
    message_id: str | None
    recorded_at: str


@dataclass(frozen=True)
class GateCheck:
    id: str
    position: int
    title: str
    how: str
    source: str
    latest: GateResult | None = None
    history: list[GateResult] = field(default_factory=list)  # newest first


@dataclass(frozen=True)
class GateView:
    checks: list[GateCheck]
    passed: int
    total: int
    passes: bool


def _result(row: sqlite3.Row) -> GateResult:
    return GateResult(
        id=int(row["id"]),
        check_id=row["check_id"],
        result=row["result"],
        note=row["note"],
        evidence_url=row["evidence_url"],
        by=row["by"],
        via=row["via"],
        message_id=row["message_id"],
        recorded_at=row["recorded_at"],
    )


def checks(core: Core) -> list[GateCheck]:
    rows = core.conn.execute(
        "SELECT id, position, title, how, source FROM gate_checks ORDER BY position"
    ).fetchall()
    return [
        GateCheck(r["id"], int(r["position"]), r["title"], r["how"], r["source"])
        for r in rows
    ]


def check_id_of(core: Core, text: str) -> str | None:
    """The check id `text` names, case-insensitively; None when unknown."""
    row = core.conn.execute(
        "SELECT id FROM gate_checks WHERE lower(id) = lower(?)", (text.strip(),)
    ).fetchone()
    return row["id"] if row else None


def view(core: Core) -> GateView:
    results: dict[str, list[GateResult]] = {}
    for row in core.conn.execute("SELECT * FROM gate_results ORDER BY id DESC"):
        results.setdefault(row["check_id"], []).append(_result(row))
    shown = []
    for c in checks(core):
        history = results.get(c.id, [])
        latest = history[0] if history else None
        shown.append(
            GateCheck(c.id, c.position, c.title, c.how, c.source, latest, history)
        )
    passed = sum(1 for c in shown if c.latest and c.latest.result == "pass")
    return GateView(shown, passed, len(shown), bool(shown) and passed == len(shown))


def _check_url(url: str | None, result: str) -> str | None:
    url = (url or "").strip() or None
    if url is None:
        if result == "pass":
            raise GateError("a pass needs an evidence link (a PR or task URL)")
        return None
    if not url.lower().startswith(("https://", "http://")) or any(
        ch.isspace() for ch in url
    ):
        raise GateError("the evidence link must be an http(s) URL")
    if len(url) > URL_MAX:
        raise GateError(f"the evidence link is longer than {URL_MAX} characters")
    return url


def record(
    core: Core,
    check_id: str,
    result: str,
    *,
    note: str = "",
    evidence_url: str | None = None,
    by: str,
    via: str,
    message_id: str | None = None,
) -> GateResult:
    """Record one result (GateError with the reason when refused)."""
    found = check_id_of(core, check_id)
    if found is None:
        known = ", ".join(c.id for c in checks(core))
        raise GateError(f"unknown check {check_id!r} (the checks: {known})")
    result = result.strip().lower()
    if result not in RESULTS:
        raise GateError("the result is pass or fail")
    if by not in BY:
        raise GateError(f"by is one of {', '.join(BY)}")
    if via not in VIA:
        raise GateError(f"via is one of {', '.join(VIA)}")
    note = (note or "").strip()
    if len(note) > NOTE_MAX:
        raise GateError(f"the note is longer than {NOTE_MAX} characters")
    url = _check_url(evidence_url, result)
    with core.tx():
        cur = core.conn.execute(
            "INSERT INTO gate_results(check_id, result, note, evidence_url, by,"
            " via, message_id, recorded_at) VALUES (?,?,?,?,?,?,?,?)",
            (found, result, note, url, by, via, message_id, core.now()),
        )
        row_id = int(cur.lastrowid or 0)
        core._event(
            "gate", found, "gate.recorded", result=result, by=by, via=via,
            result_id=row_id, message_id=message_id,
        )  # fmt: skip
    row = core.conn.execute(
        "SELECT * FROM gate_results WHERE id = ?", (row_id,)
    ).fetchone()
    return _result(row)


# 034 Task 4: the one text form (CLI `switchboard gate`, Telegram `/gate`)
MARK = {"pass": "✓", "fail": "✗", None: "·"}
RECORD_HINT = "Record: /gate <id> pass|fail [link] [note]"


def text(core: Core) -> str:
    """The gate as plain text: k/n, one line per check, the interrupts."""
    from switchboard.core import interrupts

    v = view(core)
    head = "passed" if v.passes else "not passed"
    lines = [f"Gate {v.passed}/{v.total} ({head})"]
    for c in v.checks:
        r = c.latest
        if r is None:
            lines.append(f"{MARK[None]} {c.id} {c.title}: not recorded")
            continue
        when = r.recorded_at[:16].replace("T", " ")
        line = f"{MARK[r.result]} {c.id} {c.title}: {r.result}, {when} UTC"
        line += f" by {r.by} via {r.via}"
        if r.evidence_url:
            line += f", {r.evidence_url}"
        if r.note:
            line += f" ({r.note})"
        lines.append(line)
    n = interrupts.per_day(core)
    week = " ".join(str(d.count) for d in n.days)
    lines.append(
        f"Interrupts today: {n.today} (target ≤ {n.target}). "
        f"Last {len(n.days)} days, oldest first: {week}"
    )
    return "\n".join(lines)


# end 034 Task 4
