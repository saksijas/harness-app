"""056 Task 2: the spend read layer (core/spend.py; spec 2026-11-03-056 D4-D7).

Failure modes, written before the code (AGENTS.md):
1. a figure comes from anything but `run_usage` and `agent_usage`, or loses
   its source (reported, estimated, none);
2. a row with no price reads as $0 (it is unknown, and counted as such);
3. a sample recorded on another UTC day (or week) counts in this one; a run
   that spans midnight is not split;
4. cache reads count toward "tokens";
5. top spenders are not ordered by dollars then tokens, or miss a session;
6. a child task's spend is not its parent's in "by task"; the trend is not
   seven days ending today.
"""

from datetime import UTC, date, datetime, timedelta

import pytest

from switchboard.core import agent_sessions as ag
from switchboard.core import spend

T0 = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)  # a Wednesday


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


@pytest.fixture
def c(core):
    core.clock = Clock()
    return core


def a_run(core, title="Fix login", parent=None, account="claude-a", runtime="claude"):
    task = core.create_task(title, "app")
    if parent:
        with core.tx():
            core.conn.execute(
                "UPDATE tasks SET parent_id = ? WHERE id = ?", (parent, task.id)
            )
    run = core.create_run(task.id, runtime, "build", account, "/w", "b")
    return task, run


N = iter(range(10_000))


def usage(core, run, *, i=0, o=0, cr=0, cw=0, cost=None, source=None, when=T0):
    src = source or ("none" if cost is None else "reported")
    with core.tx():
        core.conn.execute(
            "INSERT INTO run_usage(id, run_id, task_id, runtime, account, segment,"
            " seq, input_tokens, output_tokens, cache_read_tokens,"
            " cache_write_tokens, reasoning_tokens, cost_usd, cost_source,"
            " raw_json, recorded_at) VALUES (?,?,?,?,?,'s',?,?,?,?,?,0,?,?,'{}',?)",
            (f"u{next(N)}", run.id, run.task_id, run.runtime, run.account,
             next(N), i, o, cr, cw, cost, src, when.isoformat()),
        )  # fmt: skip


def session(core, kind, label, *, cost, i=0, o=0, task_id=None, when=T0):
    a = ag.start(core, kind=kind, label=label, task_id=task_id, account="claude-b")
    t, core.clock.t = core.clock.t, when
    ag.add_usage(core, a, ag.Usage(i, o, 0, 0), cost)
    core.clock.t = t
    return a


def test_rows_carry_tokens_cost_and_source(c):
    t, r = a_run(c)
    usage(c, r, i=10, o=20, cr=1000, cw=5, cost=0.5)
    usage(c, r, i=1, o=1, cost=0.25)
    a = session(c, "judge", "PR judge o/a#1", cost=0.1, i=7, o=3)
    start, end = spend.bounds("day", T0)
    got = {row.agent_id: row for row in spend.rows(c, start, end)}
    run_row = got[r.id]
    assert (run_row.source, run_row.role, run_row.label, run_row.task_id) == (
        "run",
        "task · code",
        "Fix login",
        t.id,
    )
    assert (run_row.input_tokens, run_row.output_tokens, run_row.cache_read_tokens,
            run_row.cache_write_tokens) == (11, 21, 1000, 5)  # fmt: skip
    assert run_row.tokens == 11 + 21 + 5  # cache reads never counted
    assert run_row.cost_usd == 0.75 and run_row.cost_source == "reported"
    s = got[a]
    assert (s.source, s.role, s.account, s.cost_usd, s.tokens) == (
        "session",
        "judge",
        "claude-b",
        0.1,
        10,
    )


def test_unknown_cost_is_not_zero(c):
    _, r = a_run(c, runtime="codex", account="codex-a")
    usage(c, r, i=100, o=100)  # Codex, unpriced
    _, r2 = a_run(c, "Priced", runtime="codex", account="codex-a")
    usage(c, r2, i=10, o=10, cost=0.02, source="estimated")
    s = spend.summary(c, "day", T0)
    rows = {x["agent_id"]: x for x in s["top"]}
    assert rows[r.id]["cost_usd"] is None
    assert rows[r.id]["cost_source"] == "none"
    assert rows[r2.id]["cost_source"] == "estimated"
    assert s["totals"]["cost_usd"] == pytest.approx(0.02)
    assert s["totals"]["unpriced"] == 1
    assert s["totals"]["by_source"] == {"estimated": pytest.approx(0.02)}


def test_days_are_utc_and_a_run_spanning_midnight_splits(c):
    _, r = a_run(c)
    usage(c, r, i=10, cost=1.0, when=T0.replace(hour=23, minute=59) - timedelta(days=1))
    usage(c, r, i=20, cost=2.0, when=T0.replace(hour=0, minute=1))
    today = spend.summary(c, "day", T0)
    assert today["totals"]["cost_usd"] == 2.0
    assert today["totals"]["input_tokens"] == 20
    week = spend.summary(c, "week", T0)  # Mon 2 Nov .. Sun 8 Nov
    assert week["start"] == "2026-11-02T00:00:00+00:00"
    assert week["totals"]["cost_usd"] == 3.0
    assert spend.period_usd(c, "week", T0) == 3.0


def test_top_spenders_by_dollars_then_tokens(c):
    _, big = a_run(c, "Big")
    _, small = a_run(c, "Small")
    _, free = a_run(c, "Lots of tokens, no price")
    usage(c, big, i=10, cost=5.0)
    usage(c, small, i=10, cost=1.0)
    usage(c, free, i=999)
    chat = session(c, "orchestrator", "Orchestrator chat", cost=3.0)
    order = [x["agent_id"] for x in spend.summary(c, "day", T0)["top"]]
    assert order == [big.id, chat, small.id, free.id]


def test_by_role_account_task_and_trend(c):
    parent, r1 = a_run(c, "Parent")
    _child, r2 = a_run(c, "Child", parent=parent.id, account="claude-b")
    usage(c, r1, i=10, cost=1.0)
    usage(c, r2, i=10, cost=2.0)
    usage(c, r1, i=5, cost=4.0, when=T0 - timedelta(days=3))
    session(c, "ask", "Ask: why", cost=0.5, task_id=parent.id)
    s = spend.summary(c, "day", T0)
    roles = {x["role"]: x["cost_usd"] for x in s["by_role"]}
    assert roles == {"task · code": 3.0, "ask": 0.5}
    accounts = {x["account"]: x["cost_usd"] for x in s["by_account"]}
    assert accounts == {"claude-a": 1.0, "claude-b": 2.5}
    [task] = s["by_task"]
    assert (task["task_id"], task["title"], task["cost_usd"]) == (
        parent.id,
        "Parent",
        3.5,
    )
    days = [d["day"] for d in s["trend"]]
    assert days == [(date(2026, 11, 4) - timedelta(days=n)).isoformat()
                    for n in range(6, -1, -1)]  # fmt: skip
    by_day = {d["day"]: d["cost_usd"] for d in s["trend"]}
    assert by_day["2026-11-01"] == 4.0 and by_day["2026-11-04"] == 3.5


def test_task_cost_includes_children_and_all_time(c):
    parent, r1 = a_run(c, "Parent")
    _child, r2 = a_run(c, "Child", parent=parent.id)
    usage(c, r1, cost=1.0, when=T0 - timedelta(days=10))
    usage(c, r2, cost=2.0)
    usage(c, r2, i=5)  # unpriced: not part of the known cost
    assert spend.task_cost(c, parent.id) == 3.0
    t3, _ = a_run(c, "Nothing priced")
    assert spend.task_cost(c, t3.id) is None


def test_role_metrics_for_the_learner(c):
    t1, r1 = a_run(c, "Merged")
    usage(c, r1, i=100, o=100, cw=100, cost=2.0)
    session(c, "judge", "PR judge", cost=0.5, i=10, o=10, task_id=t1.id)
    with c.tx():
        c.conn.execute(
            "INSERT INTO pr_watches(id, url, slug, number, task_id, origin, state,"
            " next_poll_at, deadline_at, created_at, updated_at) VALUES"
            " ('w1','u','o/a',1,?,'delivery','stopped',?,?,?,?)",
            (t1.id, *[T0.isoformat()] * 4),
        )
        c.conn.execute(
            "INSERT INTO pr_watch_notices(watch_id, key, at) VALUES ('w1','merged',?)",
            (T0.isoformat(),),
        )
    m = spend.role_metrics(c, T0.date())
    assert m["switchboard.spend_usd"] == 2.5
    assert m["switchboard.spend_usd.task_code"] == 2.0
    assert m["switchboard.spend_usd.judge"] == 0.5
    assert m["switchboard.tokens_per_merged_pr.task_code"] == 300
    assert m["switchboard.tokens_per_merged_pr.judge"] == 20
    empty = spend.role_metrics(c, T0.date() - timedelta(days=5))
    assert empty == {"switchboard.spend_usd": 0.0}
