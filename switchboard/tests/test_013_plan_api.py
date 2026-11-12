"""013 Tasks 4 and 5: GET /api/tasks/{id}/plan, the plan's numbers
(`core/plan_stats`), Spend's `plans` and the Scorecard's three fields.

Ways it could fail, written before the code:
1. the plan is not found from one of its agents' pages (the agent's own id);
2. depth is wrong for a task with two dependencies (it is one more than the
   deepest);
3. wall-clock and serial are swapped, or serial counts tasks never built;
4. tokens per merged PR divides by tasks instead of merged PRs, or counts
   other tasks' tokens;
5. a day with no finished plan reports 0 instead of nothing.
"""

from datetime import UTC, datetime, timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.compose import admit, plan_graph, records
from switchboard.core import plan_stats, scorecard, spend
from switchboard.core.service import Core
from switchboard.web.api import api_router
from tests.test_stream import H

T0 = datetime(2026, 11, 4, 10, 0, tzinfo=UTC)
BLOCK = (
    "```switchboard-tasks\n"
    "- key: A\n  title: Schema\n  brief: a\n"
    "- key: B\n  title: API\n  brief: b\n  depends_on: [A]\n"
    "- key: C\n  title: Docs\n  brief: c\n  depends_on: [A, B]\n"
    "```\n"
)


def at(minutes: int) -> str:
    return (T0 + timedelta(minutes=minutes)).isoformat()


def composed(core: Core, config) -> str:
    config.settings.compose.enabled = True
    config.repos[0].github = "o/app"
    got = admit.admit_composed(
        core, config, title="Login", repo="app", goal="g",
        started_by="operator", origin="dashboard",
    )  # fmt: skip
    assert got.task is not None, got.error
    t = got.task.id
    with core.tx():
        plan_graph.record_tx(core, t, plan_graph.parse(BLOCK), "c" * 40)
        records.update_tx(core, t, plan_approved_at=at(0))
    return t


def child(core: Core, t: str, key: str) -> str:
    """A builder child task of `t` for `key`, with 1000 tokens of usage."""
    aid = f"t_{key.lower() * 12}"
    with core.tx():
        core._insert_task(
            aid, f"build: {key}", "app", body="", linear_id=None, runtime="claude",
            queued=False, mode="code", persona_id=None, workflow="manual",
        )  # fmt: skip
        core.conn.execute("UPDATE tasks SET parent_id = ? WHERE id = ?", (t, aid))
        records.insert_agent_tx(
            core, agent_id=aid, task_id=t, capability="build", runtime="claude",
            state="idle", brief_digest="x",
        )  # fmt: skip
        plan_graph.set_tx(core, t, key, agent_id=aid)
    return aid


def run(core: Core, t: str) -> None:
    """A and B built one after the other (10 and 20 minutes), C built in
    parallel with B (30 minutes); A merged, B and C approved at minute 40."""
    marks = {
        "A": (0, 10, "merged"), "B": (10, 30, "approved"), "C": (10, 40, "approved"),
    }  # fmt: skip
    for key, (start, built, state) in marks.items():
        with core.tx():
            plan_graph.set_tx(
                core, t, key, state=state, started_at=at(start), built_at=at(built),
                approved_at=at(40), merged_at=at(40) if state == "merged" else None,
            )  # fmt: skip


def test_stats_against_serial(core, config, monkeypatch):
    t = composed(core, config)
    for key in "ABC":
        child(core, t, key)
    run(core, t)
    monkeypatch.setattr(
        spend, "task_rows_by",
        lambda c, groups: {
            k: [type("R", (), {"tokens": 1000})() for _ in ids]
            for k, ids in groups.items()
        },
    )  # fmt: skip
    s = plan_stats.of(core, t)
    assert s is not None and s.finished
    assert (s.wall_min, s.serial_min) == (40.0, 60.0)
    assert (s.tokens, s.merged, s.tokens_per_merged_pr) == (3000, 1, 3000)
    day = plan_stats.day_metrics(core, at(0), at(24 * 60))
    assert day == {"plan_wall_min": 40.0, "plan_serial_min": 60.0,
                   "plan_tokens_per_pr": 3000}  # fmt: skip
    none = plan_stats.day_metrics(core, at(-24 * 60), at(0))
    assert none == {"plan_wall_min": None, "plan_serial_min": None,
                    "plan_tokens_per_pr": None}  # fmt: skip


def test_no_start_is_no_stats(core, config):
    t = composed(core, config)
    assert plan_stats.of(core, t) is None


def test_api_from_the_task_and_from_an_agent(harness, config):
    core = harness.core
    t = composed(core, config)
    b = child(core, t, "B")
    app = FastAPI()
    app.include_router(api_router(harness.manager), prefix="/api")
    client = TestClient(app)
    got = client.get(f"/api/tasks/{t}/plan-tasks", headers=H).json()
    assert [(x["key"], x["depth"], x["state"]) for x in got["tasks"]] == [
        ("A", 0, "pending"), ("B", 1, "pending"), ("C", 2, "pending"),
    ]  # fmt: skip
    assert got["tasks"][2]["base_key"] == "B" and got["stats"] is None
    assert client.get(f"/api/tasks/{b}/plan-tasks", headers=H).json()["task_id"] == t
    assert client.get("/api/tasks/t_nope/plan-tasks", headers=H).status_code == 404


def test_spend_and_the_scorecard_carry_the_plan(core, config):
    t = composed(core, config)
    run(core, t)
    now = T0 + timedelta(hours=2)
    view = spend.summary(core, "day", now)
    assert [p["task_id"] for p in view["plans"]] == [t]
    assert view["plans"][0]["serial_min"] == 60.0
    card = scorecard.compute(core, T0.date())
    assert (card.plan_wall_min, card.plan_serial_min) == (40.0, 60.0)
    names = scorecard.metrics(card)
    assert names["switchboard.plan_wall_min"] == 40.0
    assert "Plans: 40 min wall-clock" in scorecard.text(card)
