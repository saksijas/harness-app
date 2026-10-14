"""Review outcomes per prompt digest, derived at read time (P3 Task 8).

No table: a row is computed from what the engine already stores.

A *finding* is a packet of an accepted-or-stale review verdict that went into a
correction (a build step whose `correction_set` has `source: review` and that
verdict as `source_id`). Its outcome:

- **dismissed**: the operator overrode it (the cap question was answered
  `publish_draft` with the finding among its unresolved packets), or the
  re-review dropped it (marked it `resolved` after the builder disputed it,
  so nothing was changed for it);
- **fixed**: a later review marked it `resolved` and the builder had claimed
  it fixed;
- **posted**: otherwise (it went to the builder and is still open: carried
  into another correction, or the workflow has not got further).

`prompt_digest` is the one on the reviewer run's `run.created` event; a run
from before Task 8 has none and is grouped as "unlabelled". Only `core.conn`
is used, so a read-only connection is enough.
"""

import json
from datetime import datetime, timedelta
from typing import Any

UNLABELLED = "unlabelled"
OUTCOMES = ("posted", "fixed", "dismissed")


def parse_since(text: str) -> timedelta:
    """`30d`, `12h`, `2w` -> a timedelta."""
    units = {"h": 1 / 24, "d": 1, "w": 7}
    text = text.strip().lower()
    if len(text) < 2 or text[-1] not in units or not text[:-1].isdigit():
        raise ValueError(f"--since must look like 30d, 12h or 2w, not {text!r}")
    return timedelta(days=int(text[:-1]) * units[text[-1]])


def _json(text: str | None) -> Any:
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def _run_digests(conn: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    rows = conn.execute(
        "SELECT subject_id, data_json FROM events WHERE kind = 'run.created'"
    )
    for r in rows:
        digest = (_json(r["data_json"]) or {}).get("prompt_digest")
        if digest:
            out[r["subject_id"]] = digest
    return out


def _overridden(conn: Any) -> set[str]:
    """Packet refs on a cap question the operator answered `publish_draft`."""
    refs: set[str] = set()
    rows = conn.execute(
        "SELECT body_json, answer_json FROM workflow_questions"
        " WHERE status = 'answered' AND answer_json IS NOT NULL"
    )
    for r in rows:
        answer = _json(r["answer_json"]) or {}
        if answer.get("action") != "publish_draft":
            continue
        body = _json(r["body_json"]) or {}
        draft = ((body.get("plan") or {}).get("publish_draft") or {}).get("input")
        for p in (draft or {}).get("unresolved") or []:
            if p.get("ref"):
                refs.add(str(p["ref"]))
    return refs


def review_outcomes(core: Any, *, since: datetime | None = None) -> list[dict]:
    """[{prompt_digest, finding, outcome}] for review findings made since
    `since` (None: all), oldest first."""
    conn = core.conn
    digests = _run_digests(conn)
    overridden = _overridden(conn)
    sent: set[str] = set()  # ids of the verdicts that went into a correction
    claims: dict[str, str] = {}  # packet ref -> the builder's claim
    for r in conn.execute("SELECT input_json FROM workflow_steps WHERE kind = 'build'"):
        cs = (_json(r["input_json"]) or {}).get("correction_set")
        if isinstance(cs, dict) and cs.get("source") == "review":
            sent.add(str(cs.get("source_id")))
    for r in conn.execute(
        "SELECT o.body_json FROM step_outputs o"
        " WHERE o.kind = 'build_report' AND o.status = 'accepted'"
        " ORDER BY o.created_at, o.rowid"
    ):
        for a in (_json(r["body_json"]) or {}).get("addressed") or []:
            claims[str(a.get("packet_id"))] = str(a.get("status"))
    resolved: set[str] = set()
    for r in conn.execute("SELECT resolved_json FROM verdicts"):
        for x in _json(r["resolved_json"]) or []:
            if x.get("status") == "resolved":
                resolved.add(str(x.get("packet_id")))
    rows: list[dict] = []
    for v in conn.execute("SELECT * FROM verdicts ORDER BY created_at, rowid"):
        if v["id"] not in sent:
            continue
        if since is not None and datetime.fromisoformat(v["created_at"]) < since:
            continue
        digest = digests.get(v["run_id"] or "", UNLABELLED)
        for p in _json(v["packets_json"]) or []:
            ref = f"{v['id']}/{p['id']}"
            if ref in overridden:
                outcome = "dismissed"
            elif ref in resolved:
                outcome = "dismissed" if claims.get(ref) == "disputed" else "fixed"
            else:
                outcome = "posted"
            rows.append({"prompt_digest": digest, "finding": ref, "outcome": outcome})
    return rows


def by_prompt(rows: list[dict]) -> list[dict]:
    """One line per prompt digest: counts of each outcome, digest order."""
    table: dict[str, dict[str, int]] = {}
    for r in rows:
        counts = table.setdefault(r["prompt_digest"], dict.fromkeys(OUTCOMES, 0))
        counts[r["outcome"]] += 1
    return [{"prompt_digest": d, **c} for d, c in sorted(table.items())]
