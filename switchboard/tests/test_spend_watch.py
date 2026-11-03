"""056 Task 4: notes and caps (core/spend_watch.py; spec 2026-11-03-056 D9-D11).

Failure modes, written before the code (AGENTS.md):
1. an expensive task is noted twice, or a task with too few peers (or an
   unpriced task) is noted at all;
2. a cap that is off (0) trips; a cap trips twice in one period, or again
   after the operator lifted it;
3. with crew on, the drain is not sent (or sent twice); with crew off, or
   crew down, new starts are not held;
4. the hold stops a running run, or a queued task is parked instead of held;
5. Lift leaves crew drained, or leaves the local hold.
"""

from datetime import UTC, datetime, timedelta

import pytest

from switchboard.core import spend_watch
from switchboard.core.crew_link import CrewRefused
from tests.crew_fixtures import fake_crew

T0 = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)
N = iter(range(100_000))


def usage(core, run, cost, when=None):
    with core.tx():
        core.conn.execute(
            "INSERT INTO run_usage(id, run_id, task_id, runtime, account, segment,"
            " seq, input_tokens, output_tokens, cache_read_tokens,"
            " cache_write_tokens, reasoning_tokens, cost_usd, cost_source,"
            " raw_json, recorded_at) VALUES (?,?,?,'claude','claude-a','s',?,"
            " 10,10,0,0,0,?,?,'{}',?)",
            (f"u{next(N)}", run.id, run.task_id, next(N), cost,
             "none" if cost is None else "reported",
             (when or core.clock()).isoformat()),
        )  # fmt: skip


def task_with_cost(core, cost, title="T", mode="code"):
    task = core.create_task(title, "app", mode=mode)
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    usage(core, run, cost)
    return task


def notes(core, kind):
    return [r["key"] for r in core.conn.execute(
        "SELECT key FROM attention_items WHERE event_kind = ?", (kind,))]  # fmt: skip


@pytest.fixture
def plain(harness):
    harness.core.clock = lambda: T0
    return harness


@pytest.fixture
def fake(tmp_path):
    return fake_crew(tmp_path / "crew")


@pytest.fixture
def crewed(request, config, fake):
    config.settings.crew = fake.settings
    h = request.getfixturevalue("harness")
    h.core.clock = lambda: T0
    return h


# --- unusually expensive (D9) ---------------------------------------------


def test_expensive_task_noted_once(plain):
    core = plain.core
    for n in range(5):
        task_with_cost(core, 1.0, f"peer {n}")
    big = task_with_cost(core, 4.0, "big")
    assert spend_watch.expensive(core) == [big.id]
    assert spend_watch.expensive(core) == []  # once per task
    assert notes(core, "spend.expensive") == [f"spend_expensive:{big.id}"]
    text = core.conn.execute(
        "SELECT m.text FROM attention_items a JOIN messages m ON m.id = a.message_id"
        " WHERE a.event_kind = 'spend.expensive'"
    ).fetchone()[0]
    assert "big" in text and "4.0" in text and "$1.00" in text


def test_few_peers_no_note(plain):
    core = plain.core
    for n in range(4):
        task_with_cost(core, 1.0, f"peer {n}")
    task_with_cost(core, 10.0, "big")
    assert spend_watch.expensive(core) == []


def test_kinds_are_apart_and_unpriced_never_noted(plain):
    core = plain.core
    for n in range(5):
        task_with_cost(core, 1.0, f"code {n}")
    task_with_cost(core, 2.5, "a plan", mode="plan")  # no plan peers
    task_with_cost(core, None, "unpriced")
    assert spend_watch.expensive(core) == []


# --- caps (D10) -----------------------------------------------------------


async def test_caps_off_by_default(plain):
    task_with_cost(plain.core, 500.0)
    assert (
        await spend_watch.check_caps(
            plain.core, plain.manager.config.settings, plain.manager
        )
        is None
    )
    assert spend_watch.hold_text(plain.core) is None


async def test_crew_off_holds_new_starts_not_running_ones(plain):
    core, m = plain.core, plain.manager
    running_task = core.create_task("running", "app")
    run = await m.start_task(running_task.id)
    plain.manager.config.settings.budget.daily_usd = 10.0
    task_with_cost(core, 11.0)
    got = await spend_watch.check_caps(core, plain.manager.config.settings, m)
    assert got is not None and got["kind"] == "daily" and got["drained"] is False
    assert core.get_run(run.id).status == "running"  # never stopped
    assert "Daily spend cap" in spend_watch.hold_text(core)
    queued = core.create_task("later", "app", queued=True)
    assert await m.pump_queue() == []
    assert core.get_task(queued.id).status == "queued"  # held, not parked
    await m.stop(run.id)  # frees the slot: the hold is what refuses now
    with pytest.raises(CrewRefused):
        await m._start(core.create_task("direct", "app").id)
    assert notes(core, "spend.cap") == ["spend_cap:daily:2026-11-04"]


async def test_cap_trips_once_and_lift_sticks(plain):
    core, m, s = plain.core, plain.manager, plain.manager.config.settings
    s.budget.daily_usd = 10.0
    task_with_cost(core, 11.0)
    assert await spend_watch.check_caps(core, s, m) is not None
    assert await spend_watch.check_caps(core, s, m) is None  # already holding
    await spend_watch.lift(core, m, by="operator", via="web")
    assert spend_watch.hold_text(core) is None
    task_with_cost(core, 5.0)
    assert await spend_watch.check_caps(core, s, m) is None  # lifted today
    assert len(notes(core, "spend.cap")) == 1
    core.clock = lambda: T0 + timedelta(days=1)  # a new day: may trip again
    task_with_cost(core, 12.0)
    assert (await spend_watch.check_caps(core, s, m))["period"] == "2026-11-05"


async def test_weekly_named_when_both_cross(plain):
    core, m, s = plain.core, plain.manager, plain.manager.config.settings
    s.budget.daily_usd, s.budget.weekly_usd = 10.0, 10.0
    task_with_cost(core, 11.0)
    got = await spend_watch.check_caps(core, s, m)
    assert (got["kind"], got["period"]) == ("weekly", "2026-W45")


async def test_crew_on_drains_once_and_lift_undrains(crewed, fake):
    core, m, s = crewed.core, crewed.manager, crewed.manager.config.settings
    s.budget.daily_usd = 10.0
    task_with_cost(core, 11.0)
    got = await spend_watch.check_caps(core, s, m)
    assert got["drained"] is True
    assert await spend_watch.check_caps(core, s, m) is None
    drains = [c["argv"] for c in fake.calls() if c["argv"][0] == "drain"]
    assert len(drains) == 1 and "Daily spend cap" in " ".join(drains[0])
    assert spend_watch.hold_text(core) is None  # crew's drain holds starts
    await spend_watch.lift(core, m, by="operator", via="web")
    assert [c["argv"][0] for c in fake.calls()].count("undrain") == 1


async def test_crew_down_holds_locally(crewed, fake):
    core, m, s = crewed.core, crewed.manager, crewed.manager.config.settings
    s.budget.daily_usd = 10.0
    task_with_cost(core, 11.0)
    fake.set(unavailable=True)
    got = await spend_watch.check_caps(core, s, m)
    assert got["drained"] is False
    assert spend_watch.hold_text(core) is not None
