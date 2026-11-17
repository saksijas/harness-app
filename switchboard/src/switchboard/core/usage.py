"""M4R Task 4: usage recording, task budgets and agent time (M4R spec §7).

Core is the only writer, on the event-loop thread: `record` runs inside
RunManager's `usage` callback and `add_agent_seconds` in the daemon's tick,
each in one `core.tx()`. Numbers come only from the runtimes' structured
messages (`UsageSample`), never from agent text.

- `record`: a `running_total` sample becomes a delta against the last total
  of its segment (the previous row in insertion order: Claude's seq is epoch
  microseconds, Codex's restarts per session), less the `delta` samples
  already counted since that total (Claude's per-turn fallback, which the
  next total includes), never below 0. A total that went down is a reset
  the runtime did not report: it starts segment `<segment>~<n>` with its own
  values, never a negative delta, and later samples under the base name
  record into the latest `~n` part. A reported cost is a running total of
  its segment (Claude's `total_cost_usd`; Task 2 sends None with a token
  delta). Codex reports no cost: it is priced with `budget.codex_usd_per_mtok`
  (`estimated`), else `cost_source: none`; any other sample without a cost is
  `none` too. Either way the task's cost is incomplete for good.
- Segments as Tasks 2 and 3 send them: Claude the session id (a resumed
  session continues its totals, so its first sample is a delta; a
  ConversationResetMessage rolls the name itself), Codex the thread id.
  M4R Task 16 fix: a segment's last total is looked up across the task's
  runs, not within one run: a correction, fix-up, rebuild or retry resumes
  the previous build run's session in a NEW run, and its first sample
  carries that session's totals so far (counted again in full before).
- Tokens toward the cap: uncached input + output + cache writes (R13).
  Cache reads are recorded, never counted; reasoning is inside output.
- A seq a segment already has (a Codex thread resumed after a daemon
  restart counts from 1 again) is stored under the segment's next free seq;
  the runtime's own numbers, its seq included, stay in `raw_json.sample`.
- `add_agent_seconds`: agent time is the time any run of the task is
  `starting` or `running` (R12). Waiting for the operator, for capacity or
  between steps adds nothing; neither does a daemon outage (no tick ran,
  and a new Core's first tick only sets the baseline).
- No event per sample: the rows are the record. A broken sample is refused
  here (ValueError) and RunManager drops it with one `run.usage_dropped`.
"""

import json
import logging
import math
import weakref
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from switchboard.config import BudgetSettings
from switchboard.core.models import Run
from switchboard.core.service import Core
from switchboard.core.store import new_id
from switchboard.runtimes.base import UsageSample

__all__ = [
    "AGENT_STATUSES",
    "CAP_KINDS",
    "MAX_TICK_GAP_SECONDS",
    "Budget",
    "CapHit",
    "UsageSample",
    "add_agent_seconds",
    "budget",
    "cap_reached",
    "counted_tokens",
    "dropped_facts",
    "last_tick",
    "record",
    "top_runs",
]

log = logging.getLogger(__name__)

CapKind = Literal["minutes", "tokens", "cost_usd"]
CAP_KINDS: tuple[CapKind, ...] = ("minutes", "tokens", "cost_usd")  # check order
COUNTERS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)
AGENT_STATUSES = ("starting", "running")
# 3 x app.TICK_SECONDS (10 s): a stalled loop or a suspended laptop never
# adds hours at once (test_usage pins the relation).
MAX_TICK_GAP_SECONDS = 30.0
RESET_MARK = "~"
MAX_SEGMENT = 200
MAX_COUNT = 2**53  # past this a count is not a token count
MAX_RAW = 8192  # characters of the runtime's raw numbers kept per row


@dataclass(frozen=True)
class Budget:
    """A task's usage against its caps. A cap of None is off (setting 0)."""

    task_id: str
    minutes: float  # agent time
    tokens: int
    cost_usd: float
    cost_complete: bool  # False: some usage had no price (Codex unpriced)
    cap_minutes: float | None
    cap_tokens: int | None
    cap_cost_usd: float | None
    # The `budget_extensions` part of each cap (Task 12's Extend).
    extended_minutes: float = 0.0
    extended_tokens: int = 0
    extended_cost_usd: float = 0.0
    cap_question_id: str | None = None  # Task 12: one cap question per task


@dataclass(frozen=True)
class CapHit:
    kind: CapKind
    used: float
    cap: float


# --- recording -----------------------------------------------------------


def _is_count(value: Any) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and (0 <= value < MAX_COUNT)
    )


def _check(sample: UsageSample) -> None:
    """Refuse a sample no runtime should send (ValueError), before any write."""
    if sample.kind not in ("running_total", "delta"):
        raise ValueError("unknown sample kind")
    if not isinstance(sample.segment, str) or not (
        0 < len(sample.segment) <= MAX_SEGMENT
    ):
        raise ValueError("bad segment")
    if not _is_count(sample.seq):
        raise ValueError("bad seq")
    for name in COUNTERS:
        if not _is_count(getattr(sample, name)):
            raise ValueError(f"bad {name}")
    cost = sample.cost_usd
    if cost is not None and (
        isinstance(cost, bool)
        or not isinstance(cost, int | float)
        or not math.isfinite(cost)
        or cost < 0
    ):
        raise ValueError("bad cost_usd")
    if not isinstance(sample.raw, dict):
        raise ValueError("raw is not an object")


def _raw_json(sample: UsageSample) -> str:
    """The sample as the runtime sent it, plus its raw numbers (bounded).
    Raises (TypeError, ValueError) when raw is not JSON."""
    reported = {
        "kind": sample.kind,
        "segment": sample.segment,
        "seq": sample.seq,
        "cost_usd": sample.cost_usd,
        **{name: getattr(sample, name) for name in COUNTERS},
    }
    raw = json.dumps(sample.raw, sort_keys=True, allow_nan=False)
    kept: Any = sample.raw if len(raw) <= MAX_RAW else {"truncated_chars": len(raw)}
    return json.dumps({"sample": reported, "raw": kept}, sort_keys=True)


def _current_segment(core: Core, task_id: str, segment: str) -> str:
    """The segment the runtime's `segment` records into now: itself, or the
    latest `<segment>~<n>` a missed reset started (in any run of the task:
    M4R Task 16 fix)."""
    row = core.conn.execute(
        "SELECT segment FROM run_usage WHERE task_id = ? AND (segment = ?"
        " OR substr(segment, 1, ?) = ?) ORDER BY rowid DESC LIMIT 1",
        (task_id, segment, len(segment) + 1, segment + RESET_MARK),
    ).fetchone()
    return segment if row is None else row["segment"]


def _reset_segment(core: Core, task_id: str, segment: str) -> str:
    (n,) = core.conn.execute(
        "SELECT COUNT(DISTINCT segment) FROM run_usage WHERE task_id = ?"
        " AND substr(segment, 1, ?) = ?",
        (task_id, len(segment) + 1, segment + RESET_MARK),
    ).fetchone()
    return f"{segment}{RESET_MARK}{n + 1}"


@dataclass
class _Baseline:
    """What a new sample of a segment is measured against, newest first:
    the last running total and the last reported cost as the runtime sent
    them (`raw_json.sample`), and the `delta` rows counted since that total
    (since the segment began when it has none)."""

    total: dict[str, Any] | None = None
    cost: float | None = None
    since_total: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(COUNTERS, 0)
    )


def _baseline(core: Core, task_id: str, segment: str) -> _Baseline:
    """The segment's baseline across the task's runs (M4R Task 16 fix: a
    later run resuming the session continues its totals)."""
    base = _Baseline()
    for row in core.conn.execute(
        "SELECT * FROM run_usage WHERE task_id = ? AND segment = ? ORDER BY rowid DESC",
        (task_id, segment),
    ):
        sent = json.loads(row["raw_json"]).get("sample") or {}
        if base.total is None:
            if sent.get("kind") == "running_total":
                base.total = sent
            else:  # recorded as is: these counts are already in the task
                for name in COUNTERS:
                    base.since_total[name] += int(row[name])
        if base.cost is None and sent.get("cost_usd") is not None:
            base.cost = float(sent["cost_usd"])
        if base.total is not None and base.cost is not None:
            break
    return base


def _free_seq(core: Core, run_id: str, segment: str, seq: int) -> int:
    taken = core.conn.execute(
        "SELECT 1 FROM run_usage WHERE run_id = ? AND segment = ? AND seq = ?",
        (run_id, segment, seq),
    ).fetchone()
    if taken is None:
        return seq
    (top,) = core.conn.execute(
        "SELECT MAX(seq) FROM run_usage WHERE run_id = ? AND segment = ?",
        (run_id, segment),
    ).fetchone()
    return int(top) + 1


def _estimate(counts: dict[str, int], settings: BudgetSettings) -> float | None:
    prices = settings.codex_usd_per_mtok
    if prices is None:
        return None
    # Cache writes (none from Codex today) at the uncached input price.
    return (
        (counts["input_tokens"] + counts["cache_write_tokens"]) * prices.input
        + counts["cache_read_tokens"] * prices.cached_input
        + counts["output_tokens"] * prices.output
    ) / 1_000_000


def counted_tokens(counts: dict[str, int]) -> int:
    """Tokens toward the cap: uncached input + output + cache writes."""
    return (
        counts["input_tokens"] + counts["output_tokens"] + counts["cache_write_tokens"]
    )


def record(core: Core, run: Run, sample: UsageSample, settings: BudgetSettings) -> None:
    """Record one usage sample of `run`: a `run_usage` row of deltas and the
    task's `task_budgets` totals, in one transaction. Raises ValueError (or
    TypeError for raw that is not JSON) for a broken sample, writing nothing."""
    _check(sample)
    raw_json = _raw_json(sample)
    with core.tx():
        segment = _current_segment(core, run.task_id, sample.segment)
        base = _baseline(core, run.task_id, segment)
        counts = {name: int(getattr(sample, name)) for name in COUNTERS}
        cost = None if sample.cost_usd is None else float(sample.cost_usd)
        went_down = False
        if sample.kind == "running_total":
            if base.total is not None:
                counts = {n: counts[n] - int(base.total.get(n) or 0) for n in COUNTERS}
                went_down = min(counts.values()) < 0
            # The total includes the delta samples counted since the last
            # one: count them once (never below 0 if it grew by less).
            counts = {n: max(counts[n] - base.since_total[n], 0) for n in COUNTERS}
        if cost is not None and base.cost is not None:
            cost -= base.cost
            went_down = went_down or cost < 0
        if went_down:
            # A reset the runtime did not report: a new segment, its own
            # values (M4R spec §7.1), never a negative delta.
            segment = _reset_segment(core, run.task_id, sample.segment)
            counts = {name: int(getattr(sample, name)) for name in COUNTERS}
            cost = None if sample.cost_usd is None else float(sample.cost_usd)
            seq = sample.seq
        else:
            seq = _free_seq(core, run.id, segment, sample.seq)
        source = "reported"
        if cost is None:
            # Codex reports no cost; any other runtime without one is unknown
            # too, never priced with Codex's prices.
            cost = _estimate(counts, settings) if run.runtime == "codex" else None
            source = "none" if cost is None else "estimated"
        now = core.now()
        core.conn.execute(
            "INSERT INTO run_usage (id, run_id, task_id, runtime, account, segment,"
            " seq, input_tokens, output_tokens, cache_read_tokens,"
            " cache_write_tokens, reasoning_tokens, cost_usd, cost_source,"
            " raw_json, recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                new_id("ru"),
                run.id,
                run.task_id,
                run.runtime,
                run.account,
                segment,
                seq,
                *(counts[name] for name in COUNTERS),
                cost,
                source,
                raw_json,
                now,
            ),
        )
        core.conn.execute(
            "INSERT INTO task_budgets (task_id, tokens, cost_usd, cost_complete,"
            " updated_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT(task_id) DO UPDATE"
            " SET tokens = tokens + excluded.tokens,"
            " cost_usd = cost_usd + excluded.cost_usd,"
            " cost_complete = MIN(cost_complete, excluded.cost_complete),"
            " updated_at = excluded.updated_at",
            (
                run.task_id,
                counted_tokens(counts),
                cost or 0.0,
                0 if source == "none" else 1,
                now,
            ),
        )


def dropped_facts(sample: Any, exc: BaseException) -> dict[str, Any]:
    """The `run.usage_dropped` event's data: the reason and where the sample
    claimed to belong, bounded; never the sample's raw numbers."""
    segment = getattr(sample, "segment", None)
    seq = getattr(sample, "seq", None)
    return {
        "reason": f"{type(exc).__name__}: {exc}"[:300],
        "segment": segment[:MAX_SEGMENT] if isinstance(segment, str) else None,
        "seq": seq if _is_count(seq) else None,
    }


# --- agent time ------------------------------------------------------------

# The previous tick per Core (one per daemon process), in memory only: a
# restarted daemon's first tick sets the baseline and adds nothing.
_last_tick: "weakref.WeakKeyDictionary[Core, datetime]" = weakref.WeakKeyDictionary()


def last_tick(core: Core) -> datetime | None:
    """The time of `core`'s previous agent-time tick; None before the first."""
    return _last_tick.get(core)


def add_agent_seconds(
    core: Core, now: datetime, *, max_gap: float = MAX_TICK_GAP_SECONDS
) -> float:
    """Once per tick: add the time since the previous tick (at most
    `max_gap`) to `task_budgets.agent_seconds` of every task with a run in
    `starting` or `running`. Returns the seconds added to each such task (0:
    the first tick, a clock that went back, or no live run)."""
    previous = _last_tick.get(core)
    if previous is None:
        _last_tick[core] = now
        return 0.0
    elapsed = min((now - previous).total_seconds(), max_gap)
    tasks = [
        row["task_id"]
        for row in core.conn.execute(
            "SELECT DISTINCT task_id FROM runs WHERE status IN"
            f" ({','.join('?' * len(AGENT_STATUSES))}) ORDER BY task_id",
            AGENT_STATUSES,
        )
    ]
    if elapsed <= 0 or not tasks:
        _last_tick[core] = now
        return 0.0
    stamp = core.now()
    with core.tx():
        core.conn.executemany(
            "INSERT INTO task_budgets (task_id, agent_seconds, updated_at)"
            " VALUES (?, ?, ?) ON CONFLICT(task_id) DO UPDATE"
            " SET agent_seconds = agent_seconds + excluded.agent_seconds,"
            " updated_at = excluded.updated_at",
            [(task_id, elapsed, stamp) for task_id in tasks],
        )
    # Only after the write: a failed tick's time is added by the next one
    # (still at most max_gap).
    _last_tick[core] = now
    return elapsed


# --- budgets and caps ---------------------------------------------------------


def budget(core: Core, task_id: str, settings: BudgetSettings) -> Budget:
    """`task_id`'s usage and effective caps: the setting plus every
    `budget_extensions` row of that kind; a setting of 0 is off (None), and
    an extension never turns an off cap on. Reads only."""
    row = core.conn.execute(
        "SELECT agent_seconds, tokens, cost_usd, cost_complete, cap_question_id"
        " FROM task_budgets WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    # P2c Task 6: the helper children's usage counts against the parent
    row = _with_helpers(core, task_id, row)
    # end P2c Task 6
    extended = dict.fromkeys(CAP_KINDS, 0.0)
    for ext in core.conn.execute(
        "SELECT kind, SUM(amount) AS amount FROM budget_extensions"
        " WHERE task_id = ? GROUP BY kind",
        (task_id,),
    ):
        if ext["kind"] in extended:
            extended[ext["kind"]] = float(ext["amount"] or 0.0)

    def cap(setting: float, kind: CapKind) -> float | None:
        return None if setting <= 0 else float(setting) + extended[kind]

    cap_tokens = cap(settings.max_task_tokens, "tokens")
    return Budget(
        task_id=task_id,
        minutes=0.0 if row is None else float(row["agent_seconds"]) / 60,
        tokens=0 if row is None else int(row["tokens"]),
        cost_usd=0.0 if row is None else float(row["cost_usd"]),
        cost_complete=True if row is None else bool(row["cost_complete"]),
        # 088 T13: a crew loop runs until it or the tick stops it
        cap_minutes=None
        if _crew_loop_task(core, task_id)
        else cap(settings.max_task_minutes, "minutes"),
        # end 088 T13
        cap_tokens=None if cap_tokens is None else round(cap_tokens),
        cap_cost_usd=cap(settings.max_task_cost_usd, "cost_usd"),
        extended_minutes=extended["minutes"],
        extended_tokens=round(extended["tokens"]),
        extended_cost_usd=extended["cost_usd"],
        cap_question_id=None if row is None else row["cap_question_id"],
    )


# 088 T13
def _crew_loop_task(core: Core, task_id: str) -> bool:
    from switchboard.core import crew_loops

    return crew_loops.loop_for_task(core, task_id) is not None


# end 088 T13


# P2c Task 6: helper usage counts against the parent's caps (one level down).
# P2c Task 5 fix round 1 (ruling R8): only read-only helper children (a
# review, research or test request's), as `RunManager._is_helper_child`; an
# `implement` proposal the operator started is a delivery of its own.
HELPER_CHILDREN = (
    "SELECT t.id FROM tasks t JOIN helper_requests h ON h.child_task_id = t.id"
    " AND h.kind IN ('review', 'research', 'test') WHERE t.parent_id = ?"
)


def _with_helpers(
    core: Core, task_id: str, own: Mapping[str, Any] | None
) -> Mapping[str, Any] | None:
    """The task's `task_budgets` row with its helper children's agent time,
    tokens and cost added (`tasks.parent_id = task_id`); the question id and
    the extensions stay the parent's. The child's own row is not changed: its
    report and digest keep showing its own numbers. A task with no children
    gets `own` back."""
    kids = core.conn.execute(
        "SELECT SUM(b.agent_seconds) AS agent_seconds, SUM(b.tokens) AS tokens,"
        " SUM(b.cost_usd) AS cost_usd, MIN(b.cost_complete) AS cost_complete"
        f" FROM task_budgets b WHERE b.task_id IN ({HELPER_CHILDREN})",  # R8
        (task_id,),
    ).fetchone()
    # 031 Task 8 (F12): and a composed task's agents (its child tasks)
    own = _plus(core, task_id, own)
    # end 031 Task 8
    if kids["tokens"] is None:
        return own
    return {
        "agent_seconds": (0 if own is None else own["agent_seconds"])
        + kids["agent_seconds"],
        "tokens": (0 if own is None else own["tokens"]) + kids["tokens"],
        "cost_usd": (0 if own is None else own["cost_usd"]) + kids["cost_usd"],
        "cost_complete": min(
            1 if own is None else own["cost_complete"], kids["cost_complete"]
        ),
        "cap_question_id": None if own is None else own["cap_question_id"],
    }


# end P2c Task 6

# 031 Task 8 (F12, F11): a composed task's agents are its child tasks; their
# agent time, tokens and cost count against the composed task's budget, and
# an agent's own row keeps its own numbers. Apart from HELPER_CHILDREN, so a
# helper's roll-up is read exactly as before.
COMPOSED_CHILDREN = "SELECT agent_id FROM compose_agents WHERE task_id = ?"


def _plus(
    core: Core, task_id: str, own: Mapping[str, Any] | None
) -> Mapping[str, Any] | None:
    """`own` with the composed task's agents' usage added (as
    `_with_helpers` adds helpers'); `own` itself when it has none."""
    kids = core.conn.execute(
        "SELECT SUM(b.agent_seconds) AS agent_seconds, SUM(b.tokens) AS tokens,"
        " SUM(b.cost_usd) AS cost_usd, MIN(b.cost_complete) AS cost_complete"
        f" FROM task_budgets b WHERE b.task_id IN ({COMPOSED_CHILDREN})",
        (task_id,),
    ).fetchone()
    if kids["tokens"] is None:
        return own
    return {
        "agent_seconds": (0 if own is None else own["agent_seconds"])
        + kids["agent_seconds"],
        "tokens": (0 if own is None else own["tokens"]) + kids["tokens"],
        "cost_usd": (0 if own is None else own["cost_usd"]) + kids["cost_usd"],
        "cost_complete": min(
            1 if own is None else own["cost_complete"], kids["cost_complete"]
        ),
        "cap_question_id": None if own is None else own["cap_question_id"],
    }


# end 031 Task 8


def cap_reached(b: Budget) -> CapHit | None:
    """The first cap `b` has reached (used >= cap), in the order minutes,
    tokens, cost; None when every cap is under or off. An incomplete cost is
    checked on what is known."""
    for kind, used, cap in (
        ("minutes", b.minutes, b.cap_minutes),
        ("tokens", b.tokens, b.cap_tokens),
        ("cost_usd", b.cost_usd, b.cap_cost_usd),
    ):
        if cap is not None and used >= cap:
            return CapHit(kind, float(used), float(cap))
    return None


def top_runs(core: Core, task_id: str, n: int = 3) -> list[dict[str, Any]]:
    """The task's `n` runs with the most counted tokens, for the cap
    question's body: run id, step kind (None for a manual run), runtime,
    account, tokens and cost (None when none of it was priced)."""
    rows = core.conn.execute(
        "SELECT u.run_id,"
        # P2c Task 6; 031 Task 8: a composed task's agent is 'agent:<capability>'
        " COALESCE(s.kind, 'helper:' || hr.kind, 'agent:' || ca.capability)"
        " AS step_kind,"
        " r.runtime, r.account,"
        " SUM(u.input_tokens + u.output_tokens + u.cache_write_tokens) AS tokens,"
        " SUM(u.cost_usd) AS cost_usd"
        " FROM run_usage u JOIN runs r ON r.id = u.run_id"
        " LEFT JOIN workflow_steps s ON s.id = r.step_id"
        " LEFT JOIN helper_requests hr ON hr.child_task_id = r.task_id"
        " LEFT JOIN compose_agents ca ON ca.agent_id = r.task_id"  # 031 Task 8
        " WHERE (u.task_id = ? OR u.task_id IN"  # P2c Task 6: and its helpers
        f" ({HELPER_CHILDREN})"  # P2c Task 5 fix round 1 (R8)
        f" OR u.task_id IN ({COMPOSED_CHILDREN}))"  # 031 Task 8: its agents
        " GROUP BY u.run_id"
        " ORDER BY tokens DESC, r.created_at, r.rowid LIMIT ?",
        (task_id, task_id, task_id, max(n, 0)),
    )
    return [
        {
            "run_id": row["run_id"],
            "step_kind": row["step_kind"],
            "runtime": row["runtime"],
            "account": row["account"],
            "tokens": int(row["tokens"]),
            "cost_usd": None if row["cost_usd"] is None else float(row["cost_usd"]),
        }
        for row in rows
    ]
