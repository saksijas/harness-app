"""M4R Task 4: usage recording, task budgets and agent time (spec §7).

Failure modes, written before the code (AGENTS.md):
1. running totals are summed instead of turned into deltas: totals 100/10
   then 250/30 must record deltas 100/10 and 150/20, and the task's tokens
   count input + output + cache writes only (cache reads are recorded,
   never counted);
2. a total that goes down (a reset the runtime did not report) becomes a
   negative delta, or later samples are compared with the old segment
   again: it must start segment `<segment>~1` with its own values, the next
   sample is a delta inside `~1`, and a second reset makes `~2`;
3. a `delta` sample is differenced or re-segmented instead of recorded as is;
4. Claude's `total_cost_usd` is summed: it is a running total per
   connection in both sample kinds (the SDK's ConversationResetMessage), so
   0.10 then 0.25 is task cost 0.25 (deltas 0.10, 0.15), and a cost that
   goes down starts a new segment instead of a negative delta;
5. Codex cost (None) is taken as zero: without `codex_usd_per_mtok` the row
   is `cost_source: none` and the task's cost is incomplete for good; with
   prices it is `estimated` at the exact figure; a Claude sample without a
   cost is never priced with Codex prices;
6. two runs of a task do not make one task total, or one task's usage
   leaks into another's;
7. agent time counts the first tick (no previous tick), time a run waits
   for the operator (`waiting`) or sits `idle`, a task twice for two live
   runs, hours across a suspended laptop or a stalled loop (more than
   3 ticks at once), or a clock that went back; a daemon restart (a new
   Core) adds the outage;
8. `cap_reached` misses a cap at its exact value, treats a cap of 0 as
   "nothing allowed" instead of off, ignores an extension row (or lets one
   turn an off cap on), or does not check in the order minutes, tokens,
   cost;
9. the usage callback raises into the runtime: a broken sample (negative or
   boolean counts, an unknown kind, a NaN or negative cost, an empty
   segment, a seq that is not an int, raw that is not JSON), an unknown run
   or a failing write must be logged and dropped with exactly one
   `run.usage_dropped` event each, and nothing else written;
10. a resumed Codex thread (the same segment, its seq back at 1 after a
    daemon restart) is dropped on the unique (run, segment, seq) index: it
    is stored under the segment's next free seq, as a delta against the
    last total;
11. a sample writes an event (the rows are the record), or a usage message
    for a run that already stopped is lost (the tokens were spent);
12. `top_runs` is not ordered by tokens, ignores `n`, mixes in another
    task, or misses the step kind and account the cap question names;
13. the daemon's tick never adds agent time (app wiring), or the gap cap
    drifts from 3 x TICK_SECONDS.

The real sample shapes (Tasks 2 and 3, fed through `ConnectionSignals` and
`SessionSignals` into RunManager's callback), each counted exactly once:
14. a resumed Claude session (a new connection, after a daemon restart too)
    continues its session's totals under the same segment with a larger
    epoch-microsecond seq: its first sample must be a delta against the last
    total, not counted in full;
15. a Claude total that goes down (a transcript without saved totals) and
    then grows again, all under the base segment name: the later samples are
    deltas inside the `~n` part, never compared with the base again; a
    ConversationResetMessage's rolled segment starts from its own values;
16. Claude's per-turn fallback (a token delta, cost None) between running
    totals is counted twice (once as a delta, again inside the next total);
    its cost is unknown, so the task's cost is incomplete;
17. a resumed Codex thread (seq back at 1 in the new session) whose total
    continues, or restarts from zero (live item L2 decides which), is
    counted once either way, and is priced once when prices are set.
"""

import json
import logging
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from claude_agent_sdk import ConversationResetMessage, ResultMessage
from fastapi.testclient import TestClient

import switchboard.app as app_module
from switchboard.config import BudgetSettings, CodexPrices
from switchboard.core import usage
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.core.usage import Budget, CapHit
from switchboard.runtimes import codex_signals
from switchboard.runtimes.base import UsageSample
from switchboard.runtimes.claude_signals import ConnectionSignals
from switchboard.runtimes.codex_signals import SessionSignals
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo

T0 = datetime(2026, 10, 5, 9, 0, tzinfo=UTC)
NOW = "2026-10-05T09:00:00+00:00"
BUDGET = BudgetSettings()
PRICED = BudgetSettings(
    codex_usd_per_mtok=CodexPrices(input=1.25, cached_input=0.125, output=10.0)
)


class Clock:
    def __init__(self) -> None:
        self.t = T0

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)


@pytest.fixture
def db(tmp_path: Path) -> tuple[Core, Clock]:
    clock = Clock()
    return Core(connect(tmp_path / "db.sqlite"), clock=clock), clock


def new_run(core, task_id=None, *, runtime="claude", account="claude-a", step=None):
    if task_id is None:
        task_id = core.create_task("T", "app").id
    return core.create_run(task_id, runtime, "worker", account, "/w", "b", step_id=step)


def sample(
    segment="s",
    seq=1,
    kind="running_total",
    inp=0,
    out=0,
    cr=0,
    cw=0,
    reasoning=0,
    cost=None,
    raw=None,
):
    return UsageSample(
        segment=segment,
        seq=seq,
        kind=kind,
        input_tokens=inp,
        output_tokens=out,
        cache_read_tokens=cr,
        cache_write_tokens=cw,
        reasoning_tokens=reasoning,
        cost_usd=cost,
        raw={} if raw is None else raw,
    )


def rows(core, run_id):
    return [
        dict(r)
        for r in core.conn.execute(
            "SELECT * FROM run_usage WHERE run_id = ? ORDER BY rowid", (run_id,)
        )
    ]


def counts(core, run_id):
    return [
        (
            r["segment"],
            r["seq"],
            r["input_tokens"],
            r["output_tokens"],
            r["cache_read_tokens"],
            r["cache_write_tokens"],
        )
        for r in rows(core, run_id)
    ]


def budget_row(core, task_id):
    row = core.conn.execute(
        "SELECT * FROM task_budgets WHERE task_id = ?", (task_id,)
    ).fetchone()
    return None if row is None else dict(row)


def event_count(core) -> int:
    return core.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]


# --- (1) - (6): record ----------------------------------------------------


def test_running_totals_become_deltas_and_cache_reads_never_count(db):  # (1)
    core, _ = db
    run = new_run(core)
    usage.record(core, run, sample(seq=1, inp=100, out=10, cr=1000), BUDGET)
    usage.record(core, run, sample(seq=2, inp=250, out=30, cr=5000, cw=10), BUDGET)
    assert counts(core, run.id) == [
        ("s", 1, 100, 10, 1000, 0),
        ("s", 2, 150, 20, 4000, 10),
    ]
    row = rows(core, run.id)[1]
    assert (row["task_id"], row["runtime"], row["account"]) == (
        run.task_id,
        "claude",
        "claude-a",
    )
    # input + output + cache writes; the 5000 cache reads are not counted.
    assert usage.budget(core, run.task_id, BUDGET).tokens == 290
    assert budget_row(core, run.task_id)["tokens"] == 290


def test_a_total_that_goes_down_starts_a_new_segment(db):  # (2)
    core, _ = db
    run = new_run(core)
    for seq, (inp, out) in enumerate(
        [(100, 10), (250, 30), (40, 5), (60, 9), (10, 1)], start=1
    ):
        usage.record(core, run, sample(seq=seq, inp=inp, out=out), BUDGET)
    assert counts(core, run.id) == [
        ("s", 1, 100, 10, 0, 0),
        ("s", 2, 150, 20, 0, 0),
        ("s~1", 3, 40, 5, 0, 0),  # its own values, never -210
        ("s~1", 4, 20, 4, 0, 0),  # a delta inside the new segment
        ("s~2", 5, 10, 1, 0, 0),  # a second reset
    ]
    assert all(v >= 0 for r in counts(core, run.id) for v in r[2:])
    assert usage.budget(core, run.task_id, BUDGET).tokens == 110 + 170 + 45 + 24 + 11


def test_one_field_going_down_is_a_reset_too(db):  # (2)
    core, _ = db
    run = new_run(core)
    usage.record(core, run, sample(seq=1, inp=100, out=10, cr=50), BUDGET)
    usage.record(core, run, sample(seq=2, inp=120, out=12, cr=40), BUDGET)
    assert counts(core, run.id) == [
        ("s", 1, 100, 10, 50, 0),
        ("s~1", 2, 120, 12, 40, 0),
    ]


def test_a_delta_sample_is_recorded_as_is(db):  # (3)
    core, _ = db
    run = new_run(core)
    usage.record(core, run, sample("d", 1, "delta", inp=30, out=3, cr=9), BUDGET)
    usage.record(core, run, sample("d", 2, "delta", inp=20, out=2, cw=4), BUDGET)
    assert counts(core, run.id) == [("d", 1, 30, 3, 9, 0), ("d", 2, 20, 2, 0, 4)]
    assert usage.budget(core, run.task_id, BUDGET).tokens == 33 + 26


@pytest.mark.parametrize("kind", ["running_total", "delta"])
def test_claude_cost_is_a_running_total_per_segment(db, kind):  # (4)
    core, _ = db
    run = new_run(core)
    usage.record(core, run, sample(seq=1, kind=kind, inp=10, cost=0.10), BUDGET)
    usage.record(core, run, sample(seq=2, kind=kind, inp=20, cost=0.25), BUDGET)
    got = rows(core, run.id)
    assert [r["cost_source"] for r in got] == ["reported", "reported"]
    assert [r["cost_usd"] for r in got] == pytest.approx([0.10, 0.15])
    b = usage.budget(core, run.task_id, BUDGET)
    assert b.cost_usd == pytest.approx(0.25) and b.cost_complete is True
    # A reset that zeroed the cost: its own value, never a negative delta.
    usage.record(core, run, sample(seq=3, kind=kind, inp=30, cost=0.05), BUDGET)
    assert rows(core, run.id)[-1]["segment"] == "s~1"
    assert rows(core, run.id)[-1]["cost_usd"] == pytest.approx(0.05)
    assert usage.budget(core, run.task_id, BUDGET).cost_usd == pytest.approx(0.30)


def test_a_cost_gap_is_covered_by_the_next_reported_total(db):  # (4)
    core, _ = db
    run = new_run(core)
    usage.record(core, run, sample(seq=1, inp=10, cost=0.10), BUDGET)
    usage.record(core, run, sample(seq=2, inp=20, cost=None), BUDGET)
    usage.record(core, run, sample(seq=3, inp=30, cost=0.40), BUDGET)
    assert [r["cost_usd"] for r in rows(core, run.id)] == pytest.approx(
        [0.10, None, 0.30]
    )
    assert usage.budget(core, run.task_id, BUDGET).cost_usd == pytest.approx(0.40)


def test_codex_cost_without_prices_is_incomplete_not_zero(db):  # (5)
    core, _ = db
    run = new_run(core, runtime="codex", account="codex-a")
    big = dict(inp=1_000_000, out=100_000, cr=2_000_000)
    usage.record(core, run, sample("thr", 1, **big), BUDGET)
    row = rows(core, run.id)[0]
    assert (row["cost_usd"], row["cost_source"]) == (None, "none")
    b = usage.budget(core, run.task_id, BUDGET)
    assert (b.cost_usd, b.cost_complete) == (0.0, False)
    # Prices configured later, or a Claude run's reported cost, never make
    # the task's cost complete again: that first sample is still unpriced.
    usage.record(core, run, sample("thr", 2, **{**big, "inp": 1_000_800}), PRICED)
    assert rows(core, run.id)[1]["cost_usd"] == pytest.approx(800 * 1.25 / 1e6)
    claude = new_run(core, run.task_id)
    usage.record(core, claude, sample("c", 1, inp=5, cost=0.5), PRICED)
    b = usage.budget(core, run.task_id, PRICED)
    assert b.cost_complete is False
    assert b.cost_usd == pytest.approx(0.5 + 800 * 1.25 / 1e6)


def test_codex_cost_with_prices_is_estimated_exactly(db):  # (5)
    core, _ = db
    run = new_run(core, runtime="codex", account="codex-a")
    big = dict(inp=1_000_000, out=100_000, cr=2_000_000)
    usage.record(core, run, sample("thr", 1, **big), PRICED)
    row = rows(core, run.id)[0]
    # 1M uncached input x 1.25 + 2M cached x 0.125 + 0.1M output x 10.0
    assert row["cost_source"] == "estimated"
    assert row["cost_usd"] == pytest.approx(1.25 + 0.25 + 1.0)
    # The next total is priced on its delta only.
    usage.record(
        core, run, sample("thr", 2, inp=1_200_000, out=100_000, cr=2_000_000), PRICED
    )
    assert rows(core, run.id)[1]["cost_usd"] == pytest.approx(0.25)
    b = usage.budget(core, run.task_id, PRICED)
    assert b.cost_usd == pytest.approx(2.75) and b.cost_complete is True


def test_a_claude_sample_without_cost_is_not_priced_as_codex(db):  # (5)
    core, _ = db
    run = new_run(core)
    usage.record(core, run, sample("c", 1, "delta", inp=1_000_000), PRICED)
    row = rows(core, run.id)[0]
    assert (row["cost_usd"], row["cost_source"]) == (None, "none")
    assert usage.budget(core, run.task_id, PRICED).cost_complete is False


def test_two_runs_make_one_task_total_and_tasks_stay_apart(db):  # (6)
    core, _ = db
    first = new_run(core)
    second = new_run(core, first.task_id, account="claude-b")
    other = new_run(core)
    usage.record(core, first, sample("a", 1, inp=100, out=10, cost=0.1), BUDGET)
    usage.record(core, second, sample("b", 1, inp=200, out=20, cost=0.2), BUDGET)
    usage.record(core, other, sample("c", 1, inp=7, cost=0.07), BUDGET)
    b = usage.budget(core, first.task_id, BUDGET)
    assert (b.tokens, b.cost_usd) == (330, pytest.approx(0.3))
    o = usage.budget(core, other.task_id, BUDGET)
    assert (o.tokens, o.cost_usd) == (7, pytest.approx(0.07))


def test_a_task_without_usage_has_an_empty_budget(db):  # (6) (8)
    core, _ = db
    task = core.create_task("T", "app")
    assert usage.budget(core, task.id, BUDGET) == Budget(
        task.id, 0.0, 0, 0.0, True, 180.0, 20_000_000, 60.0
    )
    assert budget_row(core, task.id) is None  # reading creates nothing


# --- (7): agent time -------------------------------------------------------


def seconds(core, task_id) -> float:
    row = budget_row(core, task_id)
    return 0.0 if row is None else row["agent_seconds"]


def test_agent_time_counts_starting_and_running_runs_only(db):  # (7)
    core, clock = db
    live = new_run(core)
    core.set_run_status(live.id, "running")
    starting = new_run(core)  # create_run leaves it "starting"
    waiting = new_run(core)
    core.set_run_status(waiting.id, "waiting")  # a question to the operator
    idle = new_run(core)
    core.set_run_status(idle.id, "idle")
    assert usage.add_agent_seconds(core, clock()) == 0.0  # first tick: no add
    assert usage.last_tick(core) == clock()
    for _ in range(3):
        clock.advance(10)
        usage.add_agent_seconds(core, clock())
    assert seconds(core, live.task_id) == 30.0
    assert seconds(core, starting.task_id) == 30.0
    assert seconds(core, waiting.task_id) == 0.0
    assert seconds(core, idle.task_id) == 0.0
    assert usage.budget(core, live.task_id, BUDGET).minutes == 0.5
    assert usage.budget(core, waiting.task_id, BUDGET).minutes == 0.0


def test_agent_time_counts_a_task_once_and_caps_a_gap(db):  # (7)
    core, clock = db
    a = new_run(core)
    b = new_run(core, a.task_id)
    core.set_run_status(a.id, "running")
    core.set_run_status(b.id, "running")
    usage.add_agent_seconds(core, clock())
    clock.advance(10)
    assert usage.add_agent_seconds(core, clock()) == 10.0
    assert seconds(core, a.task_id) == 10.0  # two live runs, one task: once
    clock.advance(3600)  # a suspended laptop, a stalled loop
    assert usage.add_agent_seconds(core, clock()) == usage.MAX_TICK_GAP_SECONDS
    assert seconds(core, a.task_id) == 40.0
    clock.advance(-120)  # the clock went back: nothing, and no negative
    assert usage.add_agent_seconds(core, clock()) == 0.0
    assert seconds(core, a.task_id) == 40.0
    clock.advance(10)  # measured from the moved-back tick
    usage.add_agent_seconds(core, clock())
    assert seconds(core, a.task_id) == 50.0


def test_a_new_core_after_a_restart_adds_nothing_on_its_first_tick(db, tmp_path):
    core, clock = db  # (7)
    run = new_run(core)
    core.set_run_status(run.id, "running")
    usage.add_agent_seconds(core, clock())
    clock.advance(10)
    usage.add_agent_seconds(core, clock())
    clock.advance(25 * 60)  # the daemon was down
    again = Core(connect(tmp_path / "db.sqlite"), clock=clock)
    assert usage.last_tick(again) is None
    assert usage.add_agent_seconds(again, clock()) == 0.0
    assert seconds(again, run.task_id) == 10.0


def test_agent_time_writes_no_event(db):  # (7) (11)
    core, clock = db
    run = new_run(core)
    core.set_run_status(run.id, "running")
    before = event_count(core)
    usage.add_agent_seconds(core, clock())
    clock.advance(10)
    usage.add_agent_seconds(core, clock())
    assert event_count(core) == before


# --- (8): caps --------------------------------------------------------------

TIGHT = BudgetSettings(max_task_minutes=1, max_task_tokens=1000, max_task_cost_usd=1.0)
OFF = BudgetSettings(max_task_minutes=0, max_task_tokens=0, max_task_cost_usd=0)


def extend(core, task_id, kind, amount):
    with core.tx():
        core.conn.execute(
            "INSERT INTO budget_extensions (id, task_id, kind, amount, question_id,"
            " by, created_at) VALUES (?, ?, ?, ?, NULL, 'user', ?)",
            (f"be_{kind}_{amount}", task_id, kind, amount, NOW),
        )


def test_cap_reached_at_the_cap_and_extensions_add_to_it(db):  # (8)
    core, _ = db
    run = new_run(core)
    assert usage.cap_reached(usage.budget(core, run.task_id, TIGHT)) is None
    usage.record(core, run, sample("d", 1, "delta", inp=999, cr=10_000), TIGHT)
    assert usage.cap_reached(usage.budget(core, run.task_id, TIGHT)) is None
    usage.record(core, run, sample("d", 2, "delta", out=1), TIGHT)
    hit = usage.cap_reached(usage.budget(core, run.task_id, TIGHT))
    assert hit == CapHit("tokens", 1000.0, 1000.0)
    extend(core, run.task_id, "tokens", 500)
    b = usage.budget(core, run.task_id, TIGHT)
    assert (b.cap_tokens, b.extended_tokens) == (1500, 500)
    assert usage.cap_reached(b) is None
    extend(core, run.task_id, "tokens", 250)
    assert usage.budget(core, run.task_id, TIGHT).cap_tokens == 1750


def test_a_cap_of_zero_is_off_and_an_extension_does_not_turn_it_on(db):  # (8)
    core, clock = db
    run = new_run(core)
    core.set_run_status(run.id, "running")
    usage.record(core, run, sample("d", 1, "delta", inp=10**9, cost=10**4), OFF)
    usage.add_agent_seconds(core, clock())
    clock.advance(30)
    usage.add_agent_seconds(core, clock())
    extend(core, run.task_id, "tokens", 500)
    b = usage.budget(core, run.task_id, OFF)
    assert (b.cap_minutes, b.cap_tokens, b.cap_cost_usd) == (None, None, None)
    assert usage.cap_reached(b) is None


def test_caps_are_checked_minutes_then_tokens_then_cost(db):  # (8)
    over = Budget("t", 5.0, 2000, 2.0, True, 1.0, 1000, 1.0)
    assert usage.cap_reached(over) == CapHit("minutes", 5.0, 1.0)
    no_minutes = Budget("t", 0.5, 2000, 2.0, True, 1.0, 1000, 1.0)
    assert usage.cap_reached(no_minutes).kind == "tokens"
    only_cost = Budget("t", 0.5, 10, 1.0, False, 1.0, 1000, 1.0)
    # An incomplete cost is still checked on what is known.
    assert usage.cap_reached(only_cost) == CapHit("cost_usd", 1.0, 1.0)


def test_the_minutes_cap_comes_from_agent_time(db):  # (8)
    core, clock = db
    run = new_run(core)
    core.set_run_status(run.id, "running")
    usage.add_agent_seconds(core, clock())
    for _ in range(6):
        clock.advance(10)
        usage.add_agent_seconds(core, clock())
    assert usage.cap_reached(usage.budget(core, run.task_id, TIGHT)) == CapHit(
        "minutes", 1.0, 1.0
    )


# --- (9) - (11): the RunManager callback -----------------------------------


async def started(harness):
    return await harness.manager.start_task(harness.core.create_task("T", "app").id)


def dropped(core):
    return [
        (r["subject_id"], json.loads(r["data_json"]))
        for r in core.conn.execute(
            "SELECT subject_id, data_json FROM events"
            " WHERE kind = 'run.usage_dropped' ORDER BY id"
        )
    ]


BROKEN = [
    sample(inp=-1),
    sample(kind="bogus", inp=1),
    sample(inp=True),
    sample(cost=float("nan")),
    sample(cost=-0.5),
    sample(segment=""),
    sample(seq="1"),
    sample(raw={"x": {1, 2}}),  # not JSON
]


async def test_a_broken_sample_is_dropped_with_one_event_never_raised(
    harness, caplog
):  # (9)
    core = harness.core
    run = await started(harness)
    before = event_count(core)
    with caplog.at_level(logging.WARNING, logger="switchboard.core.runs"):
        for bad in BROKEN:
            await harness.fake.report_usage(run.id, bad)  # never raises
    assert rows(core, run.id) == [] and budget_row(core, run.task_id) is None
    got = dropped(core)
    assert len(got) == len(BROKEN) == event_count(core) - before
    assert {subject for subject, _ in got} == {run.id}
    assert all(set(data) == {"reason", "segment", "seq"} for _, data in got)
    assert got[0][1]["segment"] == "s" and got[0][1]["seq"] == 1
    assert got[6][1]["seq"] is None  # a seq that is not an int is not echoed
    assert "usage sample" in caplog.text
    # The run goes on: a good sample afterwards is recorded.
    await harness.fake.report_usage(run.id, sample(inp=5))
    assert counts(core, run.id) == [("s", 1, 5, 0, 0, 0)]


async def test_an_unknown_run_or_a_failing_write_never_raises(
    harness, monkeypatch, caplog
):  # (9)
    core = harness.core
    await harness.manager.usage("r_unknown", sample(inp=5))
    assert [s for s, _ in dropped(core)] == ["r_unknown"]
    assert core.conn.execute("SELECT COUNT(*) FROM run_usage").fetchone()[0] == 0

    run = await started(harness)

    def locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(usage, "record", locked)
    await harness.manager.usage(run.id, sample(inp=5))
    assert dropped(core)[-1] == (
        run.id,
        {
            "reason": "OperationalError: database is locked",
            "segment": "s",
            "seq": 1,
        },
    )
    # Even the event failing stays inside the callback.
    monkeypatch.setattr(core, "record_event", locked)
    with caplog.at_level(logging.ERROR, logger="switchboard.core.runs"):
        await harness.manager.usage(run.id, sample(inp=5))
    assert "run.usage_dropped" in caplog.text


async def test_a_resumed_thread_reusing_seqs_is_stored_under_the_next_seq(
    harness,
):  # (10)
    core = harness.core
    run = await started(harness)
    for seq, inp in ((1, 100), (2, 300)):
        await harness.manager.usage(run.id, sample("thr", seq, inp=inp))
    # The daemon restarted and resumed the same thread: seq starts at 1 again.
    for seq, inp in ((1, 350), (2, 400)):
        await harness.manager.usage(run.id, sample("thr", seq, inp=inp))
    assert counts(core, run.id) == [
        ("thr", 1, 100, 0, 0, 0),
        ("thr", 2, 200, 0, 0, 0),
        ("thr", 3, 50, 0, 0, 0),
        ("thr", 4, 50, 0, 0, 0),
    ]
    assert dropped(core) == []
    # The runtime's own numbers stay on the row, its seq included.
    kept = json.loads(rows(core, run.id)[2]["raw_json"])
    assert kept["sample"]["seq"] == 1 and kept["sample"]["input_tokens"] == 350


async def test_usage_writes_rows_not_events_even_for_a_stopped_run(harness):  # (11)
    core, fake = harness.core, harness.fake
    run = await started(harness)
    mark = core.conn.execute("SELECT MAX(id) FROM events").fetchone()[0]
    raw = {"total_cost_usd": 0.1, "num_turns": 2}
    await fake.report_usage(run.id, sample(inp=100, out=10, cost=0.1, raw=raw))
    assert (
        core.conn.execute(
            "SELECT COUNT(*) FROM events WHERE id > ?", (mark,)
        ).fetchone()[0]
        == 0
    )
    assert json.loads(rows(core, run.id)[0]["raw_json"])["raw"] == raw
    core.set_run_status(run.id, "stopped")
    await fake.report_usage(run.id, sample(seq=2, inp=150, out=10, cost=0.12))
    assert counts(core, run.id)[-1] == ("s", 2, 50, 0, 0, 0)
    assert usage.budget(core, run.task_id, BUDGET).tokens == 160


# --- (12): top runs -----------------------------------------------------------


def add_step(core, task_id, kind):
    with core.tx():
        core.conn.execute(
            "INSERT INTO workflows (id, task_id, kind, version, status, personas_json,"
            " cycle_cap, branch, base_ref, repo_slug, created_at, updated_at)"
            " VALUES (?, ?, 'deliver', 1, 'active', '{}', 5, 'sb/x', 'main',"
            " 'octo/app', ?, ?)",
            (f"wf_{task_id}", task_id, NOW, NOW),
        )
        core.conn.execute(
            "INSERT INTO workflow_steps (id, workflow_id, seq, kind, state,"
            " created_at) VALUES (?, ?, 1, ?, 'running', ?)",
            (f"ws_{task_id}", f"wf_{task_id}", kind, NOW),
        )
    return f"ws_{task_id}"


def test_top_runs_by_tokens_with_step_kind_and_account(db):  # (12)
    core, _ = db
    task = core.create_task("T", "app")
    step = add_step(core, task.id, "build")
    build = new_run(core, task.id, account="claude-b", step=step)
    manual = [new_run(core, task.id) for _ in range(3)]
    other = new_run(core)
    for run, tokens in zip([build, *manual], (40, 10, 30, 20), strict=True):
        usage.record(core, run, sample("d", 1, "delta", inp=tokens, cr=999), BUDGET)
    usage.record(core, other, sample("d", 1, "delta", inp=10_000), BUDGET)
    top = usage.top_runs(core, task.id)
    assert [(r["run_id"], r["tokens"]) for r in top] == [
        (build.id, 40),
        (manual[1].id, 30),
        (manual[2].id, 20),
    ]
    assert top[0] == {
        "run_id": build.id,
        "step_kind": "build",
        "runtime": "claude",
        "account": "claude-b",
        "tokens": 40,
        "cost_usd": None,
    }
    assert top[1]["step_kind"] is None  # a manual run has no step
    assert len(usage.top_runs(core, task.id, n=2)) == 2
    assert usage.top_runs(core, core.create_task("U", "app").id) == []


# --- (13): the daemon's tick --------------------------------------------------


def test_the_gap_cap_is_three_ticks():  # (13)
    assert usage.MAX_TICK_GAP_SECONDS == 3 * app_module.TICK_SECONDS


def test_the_daemon_tick_adds_agent_time(config, monkeypatch):  # (13)
    clock = Clock()
    monkeypatch.setattr(Core.__init__, "__defaults__", (clock,))
    monkeypatch.setattr(app_module, "TICK_SECONDS", 0.01)
    make_repo(config.repos[0].path)
    app, manager = app_module.build(config, runtimes={"claude": FakeRuntime()})
    h = {"Tailscale-User-Login": "me@example.com"}
    with TestClient(app) as client:
        task = client.post(
            "/api/tasks", headers=h, json={"title": "t", "repo": "app", "start": True}
        ).json()
        assert manager.core.list_runs(task_id=task["id"])[0].status == "running"
        deadline = time.monotonic() + 5
        while usage.last_tick(manager.core) is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert usage.last_tick(manager.core) == T0
        clock.advance(10)
        while seconds(manager.core, task["id"]) < 10 and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.05)  # more ticks, no more scripted time: nothing more
        assert seconds(manager.core, task["id"]) == 10.0


# --- (14) - (17): the real sample shapes of Tasks 2 and 3 -------------------

MODEL = "claude-sonnet-4-5"


def claude_result(session="sess-1", *, totals=None, turn=None, cost=None):
    """A ResultMessage as the CLI sends it: running totals in model_usage
    (`totals` = (input, output, cache_read, cache_write)), or only the
    per-turn `usage` (`turn`, the same order)."""
    model_usage = None
    if totals is not None:
        inp, out, cr, cw = totals
        model_usage = {
            MODEL: {
                "inputTokens": inp,
                "outputTokens": out,
                "cacheReadInputTokens": cr,
                "cacheCreationInputTokens": cw,
                "costUSD": cost,
            }
        }
    usage_dict = None
    if turn is not None:
        inp, out, cr, cw = turn
        usage_dict = {
            "input_tokens": inp,
            "output_tokens": out,
            "cache_read_input_tokens": cr,
            "cache_creation_input_tokens": cw,
        }
    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id=session,
        total_cost_usd=cost,
        usage=usage_dict,
        model_usage=model_usage,
    )


def restarted(harness, tmp_path):
    """The daemon restarted: a new Core and RunManager on the same file."""
    core = Core(connect(tmp_path / "db.sqlite"))
    return RunManager(core, harness.manager.config, {"claude": harness.fake})


async def feed_claude(manager, run_id, *messages):
    """One Claude connection (Task 2's per-connection signal state)."""
    signals = ConnectionSignals(run_id)
    for msg in messages:
        await signals.observe(manager, msg)


def task_totals(core, task_id):
    b = usage.budget(core, task_id, BUDGET)
    return b.tokens, round(b.cost_usd, 9), b.cost_complete


async def test_claude_resume_continues_the_session_totals(harness, tmp_path):
    core = harness.core  # (14)
    run = await started(harness)
    await feed_claude(
        harness.manager,
        run.id,
        claude_result(totals=(100, 10, 1000, 50), cost=0.10),
        claude_result(totals=(250, 30, 3000, 80), cost=0.25),
    )
    # The daemon restarts; the session resumes and its first result already
    # carries the earlier turns (CLI 2.1.285).
    again = restarted(harness, tmp_path)
    await feed_claude(
        again, run.id, claude_result(totals=(400, 40, 5000, 100), cost=0.40)
    )
    got = rows(core, run.id)
    assert {r["segment"] for r in got} == {"sess-1"}
    assert [r["seq"] for r in got] == sorted(r["seq"] for r in got)
    assert [
        (r["input_tokens"], r["output_tokens"], r["cache_write_tokens"]) for r in got
    ] == [(100, 10, 50), (150, 20, 30), (150, 10, 20)]
    # The final totals, once: 400 + 40 + 100 tokens, $0.40.
    assert task_totals(core, run.task_id) == (540, 0.40, True)
    assert dropped(core) == []


async def test_claude_total_down_then_base_name_samples(harness):  # (15)
    core = harness.core
    run = await started(harness)
    base = "sess-1"
    await feed_claude(
        harness.manager,
        run.id,
        claude_result(totals=(250, 30, 0, 0), cost=0.25),
        claude_result(totals=(40, 5, 0, 0), cost=0.05),  # went down
        claude_result(totals=(60, 9, 0, 0), cost=0.07),
        claude_result(totals=(90, 10, 0, 0), cost=0.10),
    )
    assert [
        (r["segment"], r["input_tokens"], r["output_tokens"])
        for r in rows(core, run.id)
    ] == [
        (base, 250, 30),
        (base + "~1", 40, 5),
        (base + "~1", 20, 4),
        (base + "~1", 30, 1),
    ]
    assert task_totals(core, run.task_id) == (280 + 100, 0.35, True)


async def test_claude_conversation_reset_rolls_its_own_segment(harness):  # (15)
    core = harness.core
    run = await started(harness)
    await feed_claude(
        harness.manager,
        run.id,
        claude_result(totals=(100, 10, 0, 0), cost=0.10),
        ConversationResetMessage(
            new_conversation_id="c-2", uuid="u-1", session_id="sess-1"
        ),
        claude_result(totals=(30, 3, 0, 0), cost=0.03),
        claude_result(totals=(50, 4, 0, 0), cost=0.05),
    )
    got = rows(core, run.id)
    assert len({r["segment"] for r in got}) == 2
    assert not any("~" in r["segment"] for r in got)  # Task 2 rolled it
    assert task_totals(core, run.task_id) == (110 + 54, 0.15, True)


async def test_claude_per_turn_fallback_is_counted_once(harness):  # (16)
    core = harness.core
    run = await started(harness)
    await feed_claude(
        harness.manager,
        run.id,
        claude_result(totals=(100, 10, 0, 0), cost=0.10),
        claude_result(turn=(30, 5, 0, 0)),  # no model_usage: a delta, no cost
        claude_result(totals=(150, 20, 0, 0), cost=0.20),  # includes that turn
    )
    got = rows(core, run.id)
    assert [r["cost_source"] for r in got] == ["reported", "none", "reported"]
    assert [(r["input_tokens"], r["output_tokens"]) for r in got] == [
        (100, 10),
        (30, 5),
        (20, 5),  # 150/20 - 100/10 - the 30/5 already counted
    ]
    # 170 tokens, as the last total says; the fallback's cost is unknown.
    assert task_totals(core, run.task_id) == (170, 0.20, False)


async def test_claude_fallback_never_makes_a_later_total_negative(harness):
    core = harness.core  # (16)
    run = await started(harness)
    await feed_claude(
        harness.manager,
        run.id,
        claude_result(totals=(100, 10, 0, 0), cost=0.10),
        claude_result(turn=(30, 5, 0, 0)),
        claude_result(totals=(110, 12, 0, 0), cost=0.11),  # grew by less
    )
    got = rows(core, run.id)
    assert {r["segment"] for r in got} == {"sess-1"}  # not a reset
    assert all(r[k] >= 0 for r in got for k in usage.COUNTERS)
    assert got[-1]["input_tokens"] == got[-1]["output_tokens"] == 0
    assert task_totals(core, run.task_id) == (145, 0.11, False)


def codex_usage(thread, inp, cached, out, reasoning=0):
    total = {
        "inputTokens": inp,
        "cachedInputTokens": cached,
        "outputTokens": out,
        "reasoningOutputTokens": reasoning,
        "totalTokens": inp + out,
    }
    return {
        "threadId": thread,
        "turnId": "turn_1",
        "tokenUsage": {"total": total, "last": total},
    }


async def feed_codex(manager, run_id, *params):
    """One Codex session (Task 3's per-session signal state: seq from 1)."""
    signals = SessionSignals()
    for p in params:
        await signals.observe(manager, run_id, codex_signals.TOKEN_USAGE, p, "thr_1")


def codex_run(core):
    task = core.create_task("T", "app", runtime="codex")
    return core.create_run(task.id, "codex", "worker", "codex-a", "/w", "b")


@pytest.mark.parametrize("priced", [False, True])
async def test_codex_thread_resume_continuing_totals(
    harness, tmp_path, monkeypatch, priced
):  # (17)
    core = harness.core
    if priced:
        monkeypatch.setattr(harness.manager.config.settings, "budget", PRICED)
    run = codex_run(core)
    await feed_codex(
        harness.manager,
        run.id,
        codex_usage("thr_1", 1000, 400, 100, 30),
        codex_usage("thr_1", 2000, 900, 250, 60),
    )
    again = restarted(harness, tmp_path)  # the same config object
    await feed_codex(again, run.id, codex_usage("thr_1", 2600, 1000, 300, 70))
    got = rows(core, run.id)
    assert [(r["segment"], r["seq"]) for r in got] == [
        ("thr_1", 1),
        ("thr_1", 2),
        ("thr_1", 3),
    ]
    assert [r["cache_write_tokens"] for r in got] == [0, 0, 0]
    # Uncached input 1600 + output 300, once; 1000 cache reads not counted.
    tokens, cost, complete = task_totals(core, run.task_id)
    assert tokens == 1900
    if priced:
        assert [r["cost_source"] for r in got] == ["estimated"] * 3
        assert cost == pytest.approx((1600 * 1.25 + 1000 * 0.125 + 300 * 10) / 1e6)
        assert complete is True
    else:
        assert [r["cost_source"] for r in got] == ["none"] * 3
        assert (cost, complete) == (0.0, False)
    assert dropped(core) == []


async def test_codex_thread_resume_restarting_from_zero(harness, tmp_path):  # (17)
    core = harness.core
    run = codex_run(core)
    await feed_codex(
        harness.manager,
        run.id,
        codex_usage("thr_1", 1000, 400, 100),
        codex_usage("thr_1", 2000, 900, 250),
    )
    again = restarted(harness, tmp_path)
    await feed_codex(
        again,
        run.id,
        codex_usage("thr_1", 300, 100, 20),  # this session's own total
        codex_usage("thr_1", 500, 150, 40),
    )
    assert [
        (r["segment"], r["seq"], r["input_tokens"], r["output_tokens"])
        for r in rows(core, run.id)
    ] == [
        ("thr_1", 1, 600, 100),
        ("thr_1", 2, 500, 150),
        ("thr_1~1", 1, 200, 20),
        ("thr_1~1", 2, 150, 20),
    ]
    # Both sessions' final totals, once: (1100 + 250) + (350 + 40).
    assert task_totals(core, run.task_id)[0] == 1350 + 390


# M4R Task 16 fix: a session resumed by a LATER RUN. AgentSteps resumes the
# previous build run's session in a new run for every correction, fix-up,
# rebuild and retry (`launch_for`: resume_session=prev.session_id), and a
# plan revision resumes the planner's. Failure modes, written first:
# 18. the new run's first Claude result, which carries the session's totals
#     so far (CLI 2.1.285: "a resumed or forked session continues from the
#     totals its transcript saved"), is counted in full: every turn of the
#     earlier run counted again, at every correction cycle (scenario 7's
#     E2E found it: the segment was `<run>:<session>`, and Core looked for a
#     segment's last total within the run only);
# 19. a Codex thread resumed by a later run, whose total continues, is
#     counted in full; one whose total restarts from zero must still count
#     its own values (the down-going rule, task-wide);
# 20. two runs of one task in different sessions (a fresh session after a
#     restart) share a baseline.


async def test_a_later_run_resuming_the_claude_session_counts_its_own_turns(
    harness,
):  # (18)
    core = harness.core
    task = core.create_task("T", "app")
    build = core.create_run(task.id, "claude", "worker", "claude-a", "/w", "b")
    await feed_claude(
        harness.manager,
        build.id,
        claude_result(totals=(100, 10, 1000, 50), cost=0.10),
        claude_result(totals=(250, 30, 3000, 80), cost=0.25),
    )
    fix = core.create_run(task.id, "claude", "worker", "claude-a", "/w", "b")
    await feed_claude(
        harness.manager, fix.id, claude_result(totals=(400, 40, 5000, 100), cost=0.40)
    )
    assert [(r[0], r[2], r[3], r[4], r[5]) for r in counts(core, fix.id)] == [
        ("sess-1", 150, 10, 2000, 20)
    ]
    assert rows(core, fix.id)[0]["cost_usd"] == pytest.approx(0.15)
    # The session's final totals, once: 400 + 40 + 100 tokens, $0.40.
    assert task_totals(core, task.id) == (540, 0.40, True)
    assert dropped(core) == []


@pytest.mark.parametrize("continues", [True, False])
async def test_a_later_run_resuming_the_codex_thread_counts_its_own(
    harness, continues
):  # (19)
    core = harness.core
    first = codex_run(core)
    await feed_codex(
        harness.manager, first.id, codex_usage("thr_1", 1000, 400, 100, 30)
    )
    later = core.create_run(first.task_id, "codex", "worker", "codex-a", "/w", "b")
    second = (1500, 500, 160, 40) if continues else (500, 100, 60, 10)
    await feed_codex(harness.manager, later.id, codex_usage("thr_1", *second))
    got = counts(core, later.id)
    if continues:  # a delta against the first run's total
        assert got == [("thr_1", 1, 400, 60, 100, 0)]
        assert task_totals(core, first.task_id)[0] == (600 + 100) + (400 + 60)
    else:  # its own values, in a new part of the segment
        assert got == [("thr_1~1", 1, 400, 60, 100, 0)]
        assert task_totals(core, first.task_id)[0] == (600 + 100) + (400 + 60)


async def test_runs_in_different_sessions_never_share_a_baseline(harness):  # (20)
    core = harness.core
    task = core.create_task("T", "app")
    one = core.create_run(task.id, "claude", "worker", "claude-a", "/w", "b")
    two = core.create_run(task.id, "claude", "worker", "claude-a", "/w", "b")
    await feed_claude(
        harness.manager, one.id, claude_result(totals=(300, 30, 0, 0), cost=0.3)
    )
    await feed_claude(
        harness.manager,
        two.id,
        claude_result("sess-2", totals=(100, 10, 0, 0), cost=0.1),
    )
    assert [r[0] for r in counts(core, two.id)] == ["sess-2"]
    assert [(r[2], r[3]) for r in counts(core, two.id)] == [(100, 10)]
    assert task_totals(core, task.id) == (440, 0.40, True)


# end M4R Task 16 fix
