"""056 Task 5: GET /api/spend, /api/spend/controls; POST /api/spend/mode and
/api/spend/lift; `switchboard spend`; spend metrics in the nightly batch.

Ways it can fail: the view is not spend.summary; a mode that is not one is
stored; Lift with nothing held errors; a cross-site POST acts; the CLI's
--week is ignored; the learner batch misses spend per role."""

from datetime import UTC, datetime

from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard import cli
from switchboard.core import agent_sessions as ag
from switchboard.core import spend, spend_watch
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.jobs import crew_jobs
from switchboard.web.api import api_router
from tests.crew_fixtures import fake_crew
from tests.test_cli import write_config
from tests.test_stream import H

EVENING = datetime(2026, 11, 3, 22, 45, tzinfo=UTC)


def client_for(manager) -> TestClient:
    app = FastAPI()
    app.include_router(api_router(manager), prefix="/api")
    return TestClient(app)


def session_cost(core, cost, kind="judge"):
    a = ag.start(core, kind=kind, label=f"{kind} call", account="claude-a")
    ag.add_usage(core, a, ag.Usage(10, 5, 100, 1), cost)
    return a


def test_view_and_controls(harness):
    client = client_for(harness.manager)
    a = session_cost(harness.core, 1.25)
    got = client.get("/api/spend?period=week", headers=H).json()
    assert got["period"] == "week"
    assert got["totals"]["cost_usd"] == 1.25 and got["totals"]["tokens"] == 16
    assert [r["agent_id"] for r in got["top"]] == [a]
    assert len(got["trend"]) == 7
    c = client.get("/api/spend/controls", headers=H).json()
    assert (c["today_usd"], c["daily_usd"], c["hold"], c["mode"], c["crew"]) == (
        1.25,
        0.0,
        None,
        "normal",
        False,
    )
    assert client.get("/api/spend?period=year", headers=H).status_code == 422


def test_mode_switch_and_use_config(harness):
    client = client_for(harness.manager)
    got = client.post("/api/spend/mode", json={"mode": "frugal"}, headers=H).json()
    assert (got["mode"], got["mode_source"]) == ("frugal", "home")
    got = client.post("/api/spend/mode", json={"mode": None}, headers=H).json()
    assert (got["mode"], got["mode_source"]) == ("normal", "config")
    bad = client.post("/api/spend/mode", json={"mode": "cheap"}, headers=H)
    assert bad.status_code == 422
    cross = client.post("/api/spend/mode", json={"mode": "wild"},
                        headers={**H, "Origin": "https://evil.example"})  # fmt: skip
    assert cross.status_code == 403 and spend.mode(harness.core) == "normal"


async def test_lift(harness):
    client = client_for(harness.manager)
    assert client.post("/api/spend/lift", headers=H).json()["note"] == (
        "No spend cap holds anything."
    )
    harness.manager.config.settings.budget.daily_usd = 1.0
    session_cost(harness.core, 2.0)
    await spend_watch.check_caps(
        harness.core, harness.manager.config.settings, harness.manager
    )
    hold = client.get("/api/spend/controls", headers=H).json()["hold"]
    assert (hold["kind"], hold["drained"], hold["cap"]) == ("daily", False, 1.0)
    got = client.post("/api/spend/lift", headers=H).json()
    assert got["hold"] is None
    kinds = [r[0] for r in harness.core.conn.execute(
        "SELECT kind FROM events WHERE subject_type = 'spend'")]  # fmt: skip
    assert kinds == ["spend.cap_reached", "spend.cap_lifted"]


def test_cli_day_week_and_json(tmp_path, capsys):
    cfg = write_config(tmp_path)
    core = Core(connect(tmp_path / "sb.db"))
    session_cost(core, 0.5, kind="ask")
    core.conn.close()
    assert cli.main(["spend", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Spend today (") and "$0.50 known" in out
    assert "cache read 100, not counted" in out and "ask call" in out
    assert cli.main(["spend", "--week", "--json", "--config", str(cfg)]) == 0
    import json

    doc = json.loads(capsys.readouterr().out)
    assert doc["period"] == "week" and doc["totals"]["cost_usd"] == 0.5


async def test_learner_batch_has_spend_per_role(core, config, tmp_path):
    fake = fake_crew(tmp_path / "crew")
    config.settings.crew = fake.settings
    core.clock = lambda: EVENING
    session_cost(core, 0.75)
    assert await crew_jobs.report_scorecard(core, EVENING, config.settings) == []
    m = fake.metrics("2026-11-03")
    assert m["switchboard.spend_usd"] == 0.75
    assert m["switchboard.spend_usd.judge"] == 0.75
