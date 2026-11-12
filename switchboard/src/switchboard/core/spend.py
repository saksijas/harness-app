"""056 Task 2: token spend, one read layer (spec 2026-11-03-056 D4-D7, D13).

Who burns what, from what is recorded and nothing else:
- runs: `run_usage`, one row per runtime usage sample (M4R Task 4), each
  with its `cost_source` (`reported`, Codex `estimated` at the configured
  prices, or `none`);
- agent sessions: `agent_usage` (056 Task 1), one row per model call or
  turn of an orchestrator turn, judge, labeller, Ask or Explain.

A `Row` is one agent: a run (role from 048's `run_role`) or an agent
session (role = its kind). A cost with no price is unknown (None), never 0,
and the totals count those rows (`unpriced`). Windows are UTC: a day from
00:00, a week from Monday 00:00; a sample falls in the window it was
recorded in, so a run across midnight splits. "tokens" is input + output +
cache write, as the task caps count them (M4R R13); cache reads are shown,
never counted.

056 Task 3 adds the budget mode (`mode`, `model_for`, `window_limits`).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from switchboard.core.service import Core
from switchboard.core.store import iso

Period = Literal["day", "week"]
TOP = 10
TREND_DAYS = 7
COUNTERS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


@dataclass
class Row:
    agent_id: str
    source: Literal["run", "session"]
    role: str
    label: str
    task_id: str | None
    repo: str | None
    account: str | None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float | None = None  # None: no row of it had a price
    unpriced: int = 0  # usage rows without a price
    by_source: dict[str, float] = field(default_factory=dict)

    @property
    def tokens(self) -> int:
        return self.input_tokens + self.output_tokens + self.cache_write_tokens

    @property
    def cost_source(self) -> str:
        names = sorted(self.by_source) + (["none"] if self.unpriced else [])
        return "+".join(names) if names else "none"

    def add(self, r: Any, cost: float | None, n_unpriced: int, source: str) -> None:
        for k in COUNTERS:
            setattr(self, k, getattr(self, k) + int(r[k] or 0))
        self.unpriced += n_unpriced
        if cost is not None:
            self.cost_usd = (self.cost_usd or 0.0) + cost
            self.by_source[source] = self.by_source.get(source, 0.0) + cost

    def out(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id, "source": self.source, "role": self.role,
            "label": self.label, "task_id": self.task_id, "repo": self.repo,
            "account": self.account,
            **{k: getattr(self, k) for k in COUNTERS},
            "tokens": self.tokens, "cost_usd": self.cost_usd,
            "cost_source": self.cost_source,
        }  # fmt: skip


def _utc(now: datetime) -> datetime:
    return now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)


def day_start(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


def bounds(period: Period, now: datetime) -> tuple[datetime, datetime]:
    """The UTC day or week (from Monday) holding `now`."""
    today = _utc(now).date()
    if period == "day":
        start = day_start(today)
        return start, start + timedelta(days=1)
    start = day_start(today - timedelta(days=today.weekday()))
    return start, start + timedelta(days=7)


def _run_rows(core: Core, where: str, args: tuple[Any, ...]) -> list[Row]:
    from switchboard.web.agents_api import _RUNS, run_role

    sums = core.conn.execute(
        "SELECT run_id, cost_source, SUM(input_tokens) AS input_tokens,"
        " SUM(output_tokens) AS output_tokens,"
        " SUM(cache_read_tokens) AS cache_read_tokens,"
        " SUM(cache_write_tokens) AS cache_write_tokens,"
        " SUM(cost_usd) AS cost, SUM(cost_usd IS NULL) AS unpriced"
        f" FROM run_usage WHERE {where} GROUP BY run_id, cost_source",
        args,
    ).fetchall()
    if not sums:
        return []
    ids = sorted({r["run_id"] for r in sums})
    marks = ", ".join("?" * len(ids))
    meta = {
        r["id"]: r for r in core.conn.execute(f"{_RUNS} WHERE r.id IN ({marks})", ids)
    }
    out: dict[str, Row] = {}
    for s in sums:
        m = meta.get(s["run_id"])
        if m is None:
            continue
        row = out.get(s["run_id"])
        if row is None:
            row = out[s["run_id"]] = Row(
                agent_id=m["id"], source="run", role=run_role(m),
                label=m["t_title"], task_id=m["task_id"], repo=m["t_repo"],
                account=m["account"],
            )  # fmt: skip
        row.add(s, s["cost"], int(s["unpriced"] or 0), s["cost_source"])
    return list(out.values())


def _session_rows(core: Core, where: str, args: tuple[Any, ...]) -> list[Row]:
    out: dict[str, Row] = {}
    for s in core.conn.execute(
        "SELECT agent_id, kind, label, task_id, repo, account, source,"
        " SUM(COALESCE(input_tokens, 0)) AS input_tokens,"
        " SUM(COALESCE(output_tokens, 0)) AS output_tokens,"
        " SUM(COALESCE(cache_read_tokens, 0)) AS cache_read_tokens,"
        " SUM(COALESCE(cache_write_tokens, 0)) AS cache_write_tokens,"
        " SUM(cost_usd) AS cost, SUM(cost_usd IS NULL) AS unpriced"
        f" FROM agent_usage WHERE {where} GROUP BY agent_id, source",
        args,
    ):
        row = out.get(s["agent_id"])
        if row is None:
            row = out[s["agent_id"]] = Row(
                agent_id=s["agent_id"], source="session", role=s["kind"],
                label=s["label"], task_id=s["task_id"], repo=s["repo"],
                account=s["account"],
            )  # fmt: skip
        row.add(s, s["cost"], int(s["unpriced"] or 0), s["source"])
    return list(out.values())


def rows(core: Core, start: datetime, end: datetime) -> list[Row]:
    """Every agent with usage recorded in [start, end)."""
    a, b = iso(_utc(start)), iso(_utc(end))
    return _run_rows(core, "recorded_at >= ? AND recorded_at < ?", (a, b)) + (
        _session_rows(core, "at >= ? AND at < ?", (a, b))
    )


def _known(rs: list[Row]) -> float:
    return sum(r.cost_usd or 0.0 for r in rs)


def period_usd(core: Core, period: Period, now: datetime) -> float:
    """The known dollars of the UTC day or week holding `now` (the caps)."""
    return _known(rows(core, *bounds(period, now)))


def _rank(r: Row) -> tuple[float, int, str, str]:
    """Dollars, then tokens, high first; ties by label and id (stable)."""
    return (-(r.cost_usd or 0.0), -r.tokens, r.label, r.agent_id)


def _group(rs: list[Row], key: Any) -> list[dict[str, Any]]:
    acc: dict[Any, dict[str, Any]] = {}
    for r in rs:
        k = key(r)
        g = acc.setdefault(k, {"cost_usd": 0.0, "tokens": 0, "agents": 0,
                               "unpriced": 0})  # fmt: skip
        g["cost_usd"] += r.cost_usd or 0.0
        g["tokens"] += r.tokens
        g["agents"] += 1
        g["unpriced"] += r.unpriced
    return [
        {"key": k, **v}
        for k, v in sorted(acc.items(), key=lambda kv: (-kv[1]["cost_usd"],
                                                         -kv[1]["tokens"]))
    ]  # fmt: skip


def _top_task(core: Core, task_id: str | None, cache: dict[str, Any]) -> Any:
    """The task's top-level task row (its parent chain followed), or None."""
    seen = 0
    while task_id is not None and seen < 10:
        if task_id not in cache:
            cache[task_id] = core.conn.execute(
                "SELECT id, title, parent_id FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        row = cache[task_id]
        if row is None or row["parent_id"] is None:
            return row
        task_id, seen = row["parent_id"], seen + 1
    return None


def totals(rs: list[Row]) -> dict[str, Any]:
    by_source: dict[str, float] = defaultdict(float)
    for r in rs:
        for k, v in r.by_source.items():
            by_source[k] += v
    return {
        **{k: sum(getattr(r, k) for r in rs) for k in COUNTERS},
        "tokens": sum(r.tokens for r in rs),
        "cost_usd": _known(rs),
        "unpriced": sum(r.unpriced for r in rs),
        "agents": len(rs),
        "by_source": dict(by_source),
    }


def summary(
    core: Core, period: Period, now: datetime, *, top: int = TOP
) -> dict[str, Any]:
    start, end = bounds(period, now)
    rs = rows(core, start, end)
    cache: dict[str, Any] = {}
    tasks: dict[str, dict[str, Any]] = {}
    for r in rs:
        t = _top_task(core, r.task_id, cache)
        if t is None:
            continue
        g = tasks.setdefault(t["id"], {"task_id": t["id"], "title": t["title"],
                                       "cost_usd": 0.0, "tokens": 0})  # fmt: skip
        g["cost_usd"] += r.cost_usd or 0.0
        g["tokens"] += r.tokens
    today = _utc(now).date()
    trend = []
    for n in range(TREND_DAYS - 1, -1, -1):
        d = today - timedelta(days=n)
        day_rows = rows(core, day_start(d), day_start(d) + timedelta(days=1))
        trend.append({"day": d.isoformat(), "cost_usd": _known(day_rows),
                      "tokens": sum(r.tokens for r in day_rows)})  # fmt: skip
    return {
        "period": period,
        "start": iso(start),
        "end": iso(end),
        "totals": totals(rs),
        "top": [r.out() for r in sorted(rs, key=_rank)[:top]],
        "by_role": [{"role": g.pop("key"), **g} for g in _group(rs, lambda r: r.role)],
        "by_account": [
            {"account": g.pop("key"), **g}
            for g in _group(rs, lambda r: r.account or "unknown")
        ],
        "by_task": sorted(tasks.values(), key=lambda g: (-g["cost_usd"], -g["tokens"]))[
            :top
        ],
        "trend": trend,
        # 013 Task 5: plan runs with a task started in the period
        "plans": [s.out() for s in _plans(core, start, end)],
    }


def _plans(core: Core, start: datetime, end: datetime) -> list[Any]:
    from switchboard.core import plan_stats

    return plan_stats.started_between(core, iso(start), iso(end))


def _family(core: Core, task_id: str) -> list[str]:
    return [
        r["id"]
        for r in core.conn.execute(
            "SELECT id FROM tasks WHERE id = ? OR parent_id = ?", (task_id, task_id)
        )
    ]


def task_rows(core: Core, task_ids: list[str]) -> list[Row]:
    """All-time rows of these tasks."""
    if not task_ids:
        return []
    marks = ", ".join("?" * len(task_ids))
    where = f"task_id IN ({marks})"
    return _run_rows(core, where, tuple(task_ids)) + _session_rows(
        core, where, tuple(task_ids)
    )


# 083 S4: one read for many groups of task ids (the Scorecard's plans).
_CHUNK = 500


def task_rows_by(core: Core, groups: dict[str, list[str]]) -> dict[str, list[Row]]:
    """`task_rows` of each group, from one read per chunk of 500 ids instead of
    one per group. A row belongs to the groups holding its `task_id`; an agent
    whose usage names several tasks is one row, as in `task_rows`."""
    every = sorted({t for ids in groups.values() for t in ids})
    rows: list[Row] = []
    for i in range(0, len(every), _CHUNK):
        part = every[i : i + _CHUNK]
        where = f"task_id IN ({', '.join('?' * len(part))})"
        rows += _run_rows(core, where, tuple(part)) + _session_rows(
            core, where, tuple(part)
        )
    by_task: dict[str | None, list[Row]] = {}
    for r in rows:
        by_task.setdefault(r.task_id, []).append(r)
    return {
        key: [r for t in dict.fromkeys(ids) for r in by_task.get(t, [])]
        for key, ids in groups.items()
    }


def task_cost(core: Core, task_id: str) -> float | None:
    """The task's and its children's known dollars, all time; None when
    nothing of it had a price."""
    return task_costs(core, [task_id])[task_id]


# 037 Task 1: the board's cards, in one batched read
def task_costs(core: Core, task_ids: list[str]) -> dict[str, float | None]:
    """`task_cost` of each id, in a fixed number of reads (the board
    refreshes on every run event)."""
    if not task_ids:
        return {}
    marks = ", ".join("?" * len(task_ids))
    top_of: dict[str, set[str]] = defaultdict(set)
    for r in core.conn.execute(
        f"SELECT id, parent_id FROM tasks WHERE id IN ({marks})"
        f" OR parent_id IN ({marks})",
        (*task_ids, *task_ids),
    ):
        top_of[r["id"]].add(r["id"])
        if r["parent_id"] is not None:
            top_of[r["id"]].add(r["parent_id"])
    wanted = set(task_ids)
    out: dict[str, float | None] = dict.fromkeys(task_ids)
    for row in task_rows(core, sorted(top_of)):
        if row.cost_usd is None:
            continue
        for tid in top_of.get(row.task_id or "", set()) & wanted:
            out[tid] = (out[tid] or 0.0) + row.cost_usd
    return out


# end 037 Task 1


def role_metrics(core: Core, day: date) -> dict[str, float]:
    """For crew's learner (D13): the day's known dollars, in total and per
    role, and the counted tokens of the merged PRs' tasks per role, per
    merged PR (left out with no merge)."""
    from switchboard.core.scorecard import _merged, metric_name

    start = day_start(day)
    rs = rows(core, start, start + timedelta(days=1))
    out: dict[str, float] = {metric_name("spend_usd"): _known(rs)}
    for r in rs:
        name = metric_name(f"spend_usd.{r.role}")
        out[name] = out.get(name, 0.0) + (r.cost_usd or 0.0)
    merged = [m["task_id"] for m in _merged(core, day) if m["task_id"]]
    if merged:
        ids = sorted({t for m in merged for t in _family(core, m)})
        per_role: dict[str, int] = defaultdict(int)
        for r in task_rows(core, ids):
            per_role[r.role] += r.tokens
        for role, tokens in per_role.items():
            out[metric_name(f"tokens_per_merged_pr.{role}")] = tokens / len(merged)
    return out


# --- 056 Task 3: budget mode (spec D12) --------------------------------------

MODES = ("frugal", "normal", "wild")
MODE_KEY = "spend.budget_mode"  # the Home switch's override
# The config's mode and frugal model, kept at daemon start (config changes
# take effect on a restart), so every reader needs only Core.
CONFIG_KEY = "spend.budget_config"
FRUGAL_DEFAULT = "claude-haiku-5-5"
WINDOWS: dict[str, tuple[timedelta, float]] = {
    "normal": (timedelta(hours=24), 85.0),  # spare_quota.window_open's own
    "wild": (timedelta(days=7), 100.0),  # the whole weekly window
}


def remember_config(core: Core, settings: Any) -> None:
    import json

    core.set_kv(
        CONFIG_KEY,
        json.dumps({"mode": settings.budget_mode,
                    "frugal_model": settings.budget.frugal_model}),
    )  # fmt: skip


def _config(core: Core) -> dict[str, Any]:
    import json

    try:
        got = json.loads(core.get_kv(CONFIG_KEY) or "{}")
    except ValueError:
        got = {}
    return got if isinstance(got, dict) else {}


def mode(core: Core) -> str:
    """The Home override, else the config's, else normal."""
    for m in (core.get_kv(MODE_KEY), _config(core).get("mode")):
        if m in MODES:
            return str(m)
    return "normal"


def mode_source(core: Core) -> Literal["home", "config"]:
    return "home" if core.get_kv(MODE_KEY) in MODES else "config"


def set_mode(core: Core, value: str | None, *, by: str, via: str) -> None:
    """Set the Home override; None goes back to the config's mode."""
    if value is not None and value not in MODES:
        raise ValueError(f"budget mode must be one of {', '.join(MODES)}")
    with core.tx():
        core.set_kv_tx(MODE_KEY, value)
        core._event("spend", "budget", "spend.mode_changed", mode=value, by=by,
                    via=via)  # fmt: skip


def model_for(core: Core, model: str) -> str:
    """The model a helper, judge, labeller or Ask uses: frugal's cheaper one
    in frugal mode, else the configured one."""
    if mode(core) != "frugal":
        return model
    return str(_config(core).get("frugal_model") or FRUGAL_DEFAULT)


def window_limits(value: str) -> tuple[timedelta, float] | None:
    """(lead, max used %) of the spare-quota window; None: closed (frugal)."""
    return WINDOWS.get(value)


# end 056 Task 3


# --- 057 D7: the orchestrator's task wakes, for Home's Spend card -------------

WAKE_LABEL = "Orchestrator wake: task_event"  # orchestrator/agent._agent_wake


def wake_stats(core: Core, now: datetime) -> dict[str, Any]:
    """The UTC day's task wakes (agent sessions with usage), their average
    known dollars (None: no wake, or none priced), and the compose events
    folded into another wake (`coalesced`) or that woke nothing
    (`skipped`)."""
    start, end = bounds("day", now)
    a, b = iso(_utc(start)), iso(_utc(end))
    rs = _session_rows(core, "label = ? AND at >= ? AND at < ?", (WAKE_LABEL, a, b))
    priced = [r for r in rs if r.cost_usd is not None]
    counts = {
        kind: int(
            core.conn.execute(
                "SELECT COUNT(*) FROM events WHERE kind = ? AND at >= ? AND at < ?",
                (kind, a, b),
            ).fetchone()[0]
        )
        for kind in ("compose.wake_coalesced", "compose.wake_skipped")
    }
    return {
        "count": len(rs),
        "avg_usd": _known(priced) / len(priced) if priced else None,
        "coalesced": counts["compose.wake_coalesced"],
        "skipped": counts["compose.wake_skipped"],
    }


# end 057 D7


# --- 056 Task 5: as text (`switchboard spend`) ------------------------------


def _usd(v: float | None) -> str:
    return "no price" if v is None else f"${v:,.2f}"


def text(s: dict[str, Any]) -> str:
    t = s["totals"]
    head = (
        f"Spend today ({s['start'][:10]} UTC)"
        if s["period"] == "day"
        else f"Spend this week (from {s['start'][:10]} UTC)"
    )
    lines = [
        head,
        f"Total: {_usd(t['cost_usd'])} known"
        + (f" ({t['unpriced']} usage rows without a price)" if t["unpriced"] else "")
        + f"; tokens {t['tokens']:,} (in {t['input_tokens']:,}, out"
        f" {t['output_tokens']:,}, cache write {t['cache_write_tokens']:,};"
        f" cache read {t['cache_read_tokens']:,}, not counted)",
        "Top spenders:" if s["top"] else "Top spenders: none",
    ]
    for r in s["top"]:
        where = f"task {r['task_id']}" if r["task_id"] else "no task"
        lines.append(
            f"  {_usd(r['cost_usd']):>10}  {r['tokens']:>12,} tok  {r['role']}"
            f"  {r['label']}  {r['agent_id']} ({where}, {r['account'] or 'unknown'},"
            f" {r['cost_source']})"
        )
    for name, key, rows_ in (
        ("By role", "role", s["by_role"]),
        ("By account", "account", s["by_account"]),
    ):
        parts = [f"{g[key]} {_usd(g['cost_usd'])}" for g in rows_]
        lines.append(f"{name}: {', '.join(parts) or 'none'}")
    trend = ", ".join(f"{d['day'][5:]} {_usd(d['cost_usd'])}" for d in s["trend"])
    lines.append(f"Last 7 days: {trend}")
    return "\n".join(lines)


# end 056 Task 5
