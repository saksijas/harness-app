"""054 Task 1: the scorecard (spec 2026-11-03-054 §1).

One UTC day from Core's own rows, never from crew, GitHub or agent text:
- the gate k/n (034): each check's newest result recorded before the end of
  the day;
- PRs merged that day (the PR watcher's `merged` notice), and for them: fix
  rounds (`pr_watch.fixup_started` on their watch), tokens (the counted
  tokens of the PR's task and its children) and time to merge (the watch's
  creation to the merged notice, median);
- review findings by class: stack-review findings by kind, and the PR
  watcher's new review items as `pr_<kind>`;
- restacks (`compose.pr_retargeted`) and conflicts
  (`compose.pr_retarget_failed`, a restack that needs a hand);
- stops by reason code: runs that ended that day, coded as 052 sends crew
  (`crew_link.reason_code`);
- interrupts (034's count for the day).

`metrics` names them for `crew metric put` (`switchboard.<name>`); a row with
no value (nothing merged) is left out.
"""

from __future__ import annotations

import json
import re
import statistics
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from switchboard.core.service import Core

CLIENT = "switchboard"
TERMINAL = ("done", "stopped", "failed")
_BAD = re.compile(r"[^a-z0-9_.-]+")


@dataclass(frozen=True)
class Scorecard:
    day: str  # YYYY-MM-DD, UTC
    gate_passed: int
    gate_total: int
    merged: int
    fix_rounds: float | None
    findings: dict[str, int] = field(default_factory=dict)
    restacks: int = 0
    conflicts: int = 0
    stops: dict[str, int] = field(default_factory=dict)
    interrupts: int = 0
    tokens_per_merged_pr: int | None = None
    time_to_merge_min: float | None = None
    # 013 Task 5: plans that finished that day (medians; an estimate for
    # serial: the builds one after another)
    plan_wall_min: float | None = None
    plan_serial_min: float | None = None
    plan_tokens_per_pr: int | None = None


def _bounds(day: date) -> tuple[str, str]:
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return start.isoformat(), (start + timedelta(days=1)).isoformat()


def _when(stamp: str) -> datetime:
    at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _on(stamp: str | None, day: date) -> bool:
    if not stamp:
        return False
    try:
        return _when(stamp).astimezone(UTC).date() == day
    except ValueError:
        return False


def _gate(core: Core, day: date) -> tuple[int, int]:
    _, end = _bounds(day)
    end_at = _when(end)
    newest: dict[str, str] = {}
    for r in core.conn.execute(
        "SELECT check_id, result, recorded_at FROM gate_results ORDER BY id"
    ):
        try:
            if _when(r["recorded_at"]) < end_at:
                newest[r["check_id"]] = r["result"]
        except ValueError:
            continue
    ids = [r["id"] for r in core.conn.execute("SELECT id FROM gate_checks")]
    return sum(1 for i in ids if newest.get(i) == "pass"), len(ids)


def _merged(core: Core, day: date) -> list[dict[str, Any]]:
    rows = core.conn.execute(
        "SELECT w.id, w.task_id, w.created_at, n.at FROM pr_watch_notices n"
        " JOIN pr_watches w ON w.id = n.watch_id WHERE n.key = 'merged'"
    ).fetchall()
    return [dict(r) for r in rows if _on(r["at"], day)]


def _fixups(core: Core, watch_id: str) -> int:
    row = core.conn.execute(
        "SELECT count(*) FROM events WHERE subject_type = 'pr_watch'"
        " AND subject_id = ? AND kind = 'pr_watch.fixup_started'",
        (watch_id,),
    ).fetchone()
    return int(row[0])


def _tokens(core: Core, task_id: str) -> int:
    row = core.conn.execute(
        "SELECT COALESCE(SUM(input_tokens + output_tokens + cache_write_tokens), 0)"
        " FROM run_usage WHERE task_id IN"
        " (SELECT id FROM tasks WHERE id = ? OR parent_id = ?)",
        (task_id, task_id),
    ).fetchone()
    return int(row[0])


def _findings(core: Core, day: date) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in core.conn.execute("SELECT kind, created_at FROM stack_findings"):
        if _on(r["created_at"], day):
            out[r["kind"]] = out.get(r["kind"], 0) + 1
    for r in core.conn.execute(
        "SELECT kind, created_at FROM pr_watch_items WHERE baseline = 0 AND ignored = 0"
    ):
        if _on(r["created_at"], day):
            k = f"pr_{r['kind']}"
            out[k] = out.get(k, 0) + 1
    return out


def _events_on(core: Core, kind: str, day: date) -> int:
    rows = core.conn.execute("SELECT at FROM events WHERE kind = ?", (kind,))
    return sum(1 for r in rows if _on(r["at"], day))


def _stops(core: Core, day: date) -> dict[str, int]:
    from switchboard.core.crew_link import reason_code

    latest: dict[str, tuple[str, dict[str, Any], str]] = {}
    for r in core.conn.execute(
        "SELECT subject_id, at, data_json FROM events WHERE subject_type = 'run'"
        " AND kind = 'run.status' ORDER BY id"
    ):
        try:
            data = json.loads(r["data_json"])
        except ValueError:
            continue
        if data.get("status") in TERMINAL:
            latest[r["subject_id"]] = (str(data["status"]), data, r["at"])
    out: dict[str, int] = {}
    for status, data, stamp in latest.values():
        if _on(stamp, day):
            code, _ = reason_code(status, data)
            out[code] = out.get(code, 0) + 1
    return out


def _interrupts(core: Core, day: date) -> int:
    from switchboard.core import interrupts

    return sum(1 for d in interrupts.first_seen(core, day).values() if d == day)


def compute(core: Core, day: date | None = None) -> Scorecard:
    if day is None:
        day = core.clock().astimezone(UTC).date()
    passed, total = _gate(core, day)
    merged = _merged(core, day)
    fix = [_fixups(core, m["id"]) for m in merged]
    tokens = [_tokens(core, m["task_id"]) for m in merged if m["task_id"]]
    minutes = []
    for m in merged:
        try:
            minutes.append(
                (_when(m["at"]) - _when(m["created_at"])).total_seconds() / 60
            )
        except ValueError:
            continue
    return Scorecard(
        day=day.isoformat(),
        gate_passed=passed,
        gate_total=total,
        merged=len(merged),
        fix_rounds=round(sum(fix) / len(fix), 2) if fix else None,
        findings=_findings(core, day),
        restacks=_events_on(core, "compose.pr_retargeted", day),
        conflicts=_events_on(core, "compose.pr_retarget_failed", day),
        stops=_stops(core, day),
        interrupts=_interrupts(core, day),
        tokens_per_merged_pr=sum(tokens) // len(tokens) if tokens else None,
        time_to_merge_min=round(statistics.median(minutes), 1) if minutes else None,
        **_plans(core, day),  # 013 Task 5
    )


def _plans(core: Core, day: date) -> dict[str, Any]:
    from switchboard.core import plan_stats

    return plan_stats.day_metrics(core, *_bounds(day))


def metric_name(name: str) -> str:
    """`switchboard.<name>` within crew's name pattern: lower case, and every
    other character as `_`."""
    clean = _BAD.sub("_", name.lower()).strip("_.") or "x"
    return f"{CLIENT}.{clean}"


def metrics(card: Scorecard) -> dict[str, float]:
    m: dict[str, float] = {
        "gate_passed": card.gate_passed,
        "gate_total": card.gate_total,
        "gate_rate": card.gate_passed / card.gate_total if card.gate_total else 0,
        "merged": card.merged,
        "restacks": card.restacks,
        "conflicts": card.conflicts,
        "interrupts": card.interrupts,
    }
    if card.fix_rounds is not None:
        m["fix_rounds"] = card.fix_rounds
    if card.tokens_per_merged_pr is not None:
        m["tokens_per_merged_pr"] = card.tokens_per_merged_pr
    if card.time_to_merge_min is not None:
        m["time_to_merge_min"] = card.time_to_merge_min
    for k in ("plan_wall_min", "plan_serial_min", "plan_tokens_per_pr"):  # 013
        if (v := getattr(card, k)) is not None:
            m[k] = v
    for k, v in card.findings.items():
        m[f"findings.{k}"] = v
    for k, v in card.stops.items():
        m[f"stops.{k}"] = v
    out: dict[str, float] = {}
    for k, v in m.items():
        name = metric_name(k)
        out[name] = out.get(name, 0) + float(v)
    return out


def _dict(d: dict[str, int]) -> str:
    return ", ".join(f"{k} {v}" for k, v in sorted(d.items())) or "none"


def _or_none(v: Any, unit: str = "") -> str:
    return "no merge" if v is None else f"{v:g}{unit}"


def text(card: Scorecard) -> str:
    """The scorecard as plain text (`switchboard scorecard`)."""
    return "\n".join(
        [
            f"Scorecard {card.day} (UTC)",
            f"Gate {card.gate_passed}/{card.gate_total}",
            f"Merged PRs: {card.merged}",
            f"Fix rounds per delivery: {_or_none(card.fix_rounds)}",
            f"Findings: {_dict(card.findings)}",
            f"Restacks: {card.restacks}, conflicts: {card.conflicts}",
            f"Stops: {_dict(card.stops)}",
            f"Interrupts: {card.interrupts}",
            f"Tokens per merged PR: {_or_none(card.tokens_per_merged_pr)}",
            f"Time to merge: {_or_none(card.time_to_merge_min, ' min')}",
            *_plan_line(card),  # 013 Task 5
        ]
    )


def _plan_line(card: Scorecard) -> list[str]:
    if card.plan_wall_min is None:
        return []
    return [
        f"Plans: {card.plan_wall_min:g} min wall-clock against about"
        f" {card.plan_serial_min:g} min serial (median); tokens per merged plan"
        f" PR: {_or_none(card.plan_tokens_per_pr)}"
    ]
