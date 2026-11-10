"""Review-outcome learning Task 3: the weekly brief (spec 2026-11-04-review-
outcome-learning D7).

One ISO week (UTC, Monday 00:00 to the next Monday) of `review_outcomes` and
`review_conversations`: counts per outcome, per reviewer runtime the
false-positive rate (withdrawn / all), miss rate (late / all), rounds per PR
and review tokens per merged PR, and the top withdrawn and late patterns
(severity on file kind) with examples linking their PRs.

The brief is an artifact for the operator (`switchboard review learn`, the
Home card, `GET /api/review/learning`), never a change: instruction changes
come only as crew rule proposals the operator approves (054).
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from typing import Any

from switchboard.core.service import Core

TOP = 5
EXAMPLES = 3
OUTCOMES = ("fixed", "withdrawn", "stood", "late")
NOTE = "Instruction changes come only as crew rule proposals you approve."
_WEEK = re.compile(r"^(\d{4})-W(\d{2})$")


def week_bounds(week: str | None, now: datetime) -> tuple[str, datetime, datetime]:
    """(`YYYY-Www`, start, end) of the ISO week; None: `now`'s week."""
    if week is None:
        y, w, _ = now.astimezone(UTC).isocalendar()
    else:
        m = _WEEK.fullmatch(week)
        if m is None:
            raise ValueError(f"week must be YYYY-Www, not {week!r}")
        y, w = int(m[1]), int(m[2])
    try:
        monday = date.fromisocalendar(y, w, 1)
    except ValueError as exc:
        raise ValueError(f"no ISO week {week!r}") from exc
    start = datetime(monday.year, monday.month, monday.day, tzinfo=UTC)
    return f"{y}-W{w:02d}", start, start + timedelta(days=7)


def _in(stamp: str, start: datetime, end: datetime) -> bool:
    try:
        at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    return start <= at < end


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def _patterns(rows: list[Any]) -> list[dict[str, Any]]:
    groups: dict[str, list[Any]] = {}
    for r in rows:
        groups.setdefault(f"{r['severity']} on {r['file_kind']}", []).append(r)
    ranked = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:TOP]
    return [
        {
            "pattern": key,
            "count": len(rs),
            "examples": [
                {
                    "pr_url": r["pr_url"],
                    "number": r["number"],
                    "n": r["n"],
                    "text": r["text"],
                    "runtime": r["reviewer_runtime"],
                    "path": r["path"],
                }
                for r in rs[:EXAMPLES]
            ],
        }
        for key, rs in ranked
    ]


def build(core: Core, week: str | None = None) -> dict[str, Any]:
    name, start, end = week_bounds(week, core.clock())
    rows = [
        r
        for r in core.conn.execute(
            "SELECT * FROM review_outcomes ORDER BY recorded_at, number, n"
        )
        if _in(r["recorded_at"], start, end)
    ]
    convs = [
        r
        for r in core.conn.execute("SELECT * FROM review_conversations")
        if _in(r["recorded_at"], start, end)
    ]
    counts = {"total": len(rows)} | {
        o: sum(1 for r in rows if r["outcome"] == o) for o in OUTCOMES
    }
    runtimes: dict[str, dict[str, Any]] = {}
    for rt in sorted({r["reviewer_runtime"] for r in rows}
                     | {c["reviewer_runtime"] for c in convs}):  # fmt: skip
        rs = [r for r in rows if r["reviewer_runtime"] == rt]
        cs = [c for c in convs if c["reviewer_runtime"] == rt]
        merged = [c for c in cs if c["merged"]]
        runtimes[rt] = {
            "findings": len(rs),
            "fp_rate": _rate(sum(r["outcome"] == "withdrawn" for r in rs), len(rs)),
            "miss_rate": _rate(sum(r["outcome"] == "late" for r in rs), len(rs)),
            "rounds_per_pr": (
                round(sum(c["rounds"] for c in cs) / len(cs), 2) if cs else None
            ),
            "tokens_per_merged_pr": (
                round(sum(c["review_tokens"] for c in merged) / len(merged), 1)
                if merged
                else None
            ),
        }
    return {
        "week": name,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "counts": counts,
        "conversations": len(convs),
        "runtimes": runtimes,
        "withdrawn": _patterns([r for r in rows if r["outcome"] == "withdrawn"]),
        "late": _patterns([r for r in rows if r["outcome"] == "late"]),
        "note": NOTE,
    }


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v * 100:.0f}%"


def _num(v: float | None) -> str:
    return "n/a" if v is None else f"{v:g}"


def _section(title: str, patterns: list[dict[str, Any]]) -> list[str]:
    out = [f"## {title}", ""]
    if not patterns:
        return [*out, "None.", ""]
    for p in patterns:
        out.append(f"- **{p['pattern']}**: {p['count']}")
        for e in p["examples"]:
            where = f" `{e['path']}`" if e["path"] else ""
            out.append(
                f"  - [PR #{e['number']}]({e['pr_url']}) finding #{e['n']}"
                f" ({e['runtime']}){where}: {e['text']}"
            )
    return [*out, ""]


def markdown(b: dict[str, Any]) -> str:
    c = b["counts"]
    lines = [f"# Review learning, {b['week']}", ""]
    if not c["total"] and not b["conversations"]:
        return "\n".join([*lines, "No review conversation ended this week.", "",
                          NOTE, ""])  # fmt: skip
    lines += [
        f"{b['conversations']} conversation(s), {c['total']} finding(s):"
        f" {c['fixed']} fixed, {c['withdrawn']} withdrawn, {c['stood']} stood,"
        f" {c['late']} late.",
        "",
        "| Reviewer | Findings | False positives | Missed | Rounds/PR"
        " | Review tokens/merged PR |",
        "|---|---|---|---|---|---|",
    ]
    for rt, m in b["runtimes"].items():
        lines.append(
            f"| {rt} | {m['findings']} | {_pct(m['fp_rate'])} |"
            f" {_pct(m['miss_rate'])} | {_num(m['rounds_per_pr'])} |"
            f" {_num(m['tokens_per_merged_pr'])} |"
        )
    lines.append("")
    lines += _section("Top withdrawn (likely false positives)", b["withdrawn"])
    lines += _section("Top late (missed in an earlier round)", b["late"])
    return "\n".join([*lines, NOTE, ""])
