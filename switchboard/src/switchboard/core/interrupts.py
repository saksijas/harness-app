"""034 Task 2: interrupts per day, from Core's own rows (spec 2026-11-03-034).

An interrupt is what reached the operator as something to look at now:
- every `attention_items` row the gate decided `interrupt`
  (`attention.decide`), except a reply to the operator's own message
  (`chat.reply`) and a silent one (`pr.merged` rows from before 075, which
  made a merged PR unread);
- every operator-facing question, run or workflow (a question's item is
  written only when a channel posts it), except one the orchestrator still
  holds (orchestrator first, not escalated).

Each is counted once by its gate key (`attention_store.question_key` for a
question), on the UTC day it was first recorded. This is the per-day form of
the eval metric `evals.metrics.interrupts`. The target is 5 or fewer a day.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from switchboard.core.models import Question, held_by_orchestrator
from switchboard.core.service import Core

TARGET_PER_DAY = 5
DAYS = 7
NOT_COUNTED = ("chat.reply",)


@dataclass(frozen=True)
class Day:
    day: str  # YYYY-MM-DD, UTC
    count: int


@dataclass(frozen=True)
class Interrupts:
    days: list[Day]  # oldest first; the last is today
    today: int
    target: int = TARGET_PER_DAY


def _day(stamp: str) -> date | None:
    try:
        at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return (at.astimezone(UTC) if at.tzinfo else at).date()
    except (TypeError, ValueError):
        return None


def first_seen(core: Core, since: date) -> dict[str, date]:
    """Each interrupt's key and the UTC day it was first recorded, for keys
    first seen on or after `since` (a key first seen earlier is not counted
    again later)."""
    from switchboard.attention_store import question_key

    seen: dict[str, date] = {}

    def add(key: str, stamp: str) -> None:
        d = _day(stamp)
        if d is not None and (key not in seen or d < seen[key]):
            seen[key] = d

    marks = ",".join("?" * len(NOT_COUNTED))
    for row in core.conn.execute(
        "SELECT key, created_at FROM attention_items WHERE decision = 'interrupt'"
        f" AND silent = 0 AND event_kind NOT IN ({marks})",
        NOT_COUNTED,
    ):
        add(row["key"], row["created_at"])
    questions = [
        Question.from_row(r) for r in core.conn.execute("SELECT * FROM questions")
    ] + [
        Question.from_workflow_row(r)
        for r in core.conn.execute("SELECT * FROM workflow_questions")
    ]
    for q in questions:
        if not held_by_orchestrator(q):
            add(question_key(q), q.created_at)
    return {k: d for k, d in seen.items() if d >= since}


def per_day(core: Core, days: int = DAYS) -> Interrupts:
    today = core.clock().astimezone(UTC).date()
    start = today - timedelta(days=days - 1)
    counts = {start + timedelta(days=n): 0 for n in range(days)}
    for d in first_seen(core, start).values():
        if d in counts:
            counts[d] += 1
    shown = [Day(d.isoformat(), n) for d, n in sorted(counts.items())]
    return Interrupts(days=shown, today=shown[-1].count)
