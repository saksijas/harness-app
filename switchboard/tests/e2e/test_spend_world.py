"""056 Task 7, the E2E world (spec 2026-11-03-056 Tests): token spend on a
real Core and RunManager (the `harness`: a git repo, FakeRuntime as the
worker), the dashboard API, the daemon's `spend_watch` job on a JobRunner,
crew on as the fake crew binary (tests/fakes/fake_crew.py, a temp
CREW_HOME), and a fake PR judge. Never the real crew, an account or a model.

Failure modes, written before the code (AGENTS.md):
1. seeded usage gives other top spenders than the ones expected, or a row
   with no price reads as $0, or a session (the judge) is missing;
2. a task at 4x the median of its kind gets no note, or a second one;
3. crossing the daily cap does not drain crew, drains it twice, or stops a
   running run; Lift leaves crew drained;
4. frugal does not change the judge's or a helper's model, or changes a
   builder's; the judge's call is not recorded with its tokens.
5. (037) a board card shows no cost, leaves out its helper child's, or reads
   a task with no price as $0.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.core import agent_sessions as ag
from switchboard.core import spend_watch
from switchboard.core.model_call import ModelResult, Usage
from switchboard.jobs.runner import Job, JobRunner
from switchboard.prwatch import judge
from switchboard.web.api import api_router
from tests.crew_fixtures import fake_crew
from tests.e2e.m4_harness import write_world_artifact
from tests.test_stream import H

ARTIFACT = "spend"
NOON = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)
N = iter(range(100_000))
HEAD = "a" * 40


class Clock:
    def __init__(self):
        self.t = NOON

    def __call__(self):
        return self.t


@pytest.fixture
def fake(tmp_path):
    return fake_crew(tmp_path / "crew")


@pytest.fixture
def w(request, config, fake):
    config.settings.crew = fake.settings
    h = request.getfixturevalue("harness")
    h.clock = Clock()
    h.core.clock = h.clock
    h.config = config
    h.jobs = JobRunner(h.core)

    async def run_spend_watch(core, now):  # as app.py registers it
        await spend_watch.check(core, config.settings, h.manager)

    h.jobs.register(Job("spend_watch", spend_watch.EVERY, run_spend_watch))
    app = FastAPI()
    app.include_router(api_router(h.manager), prefix="/api")
    h.client = TestClient(app)
    h.steps = []
    return h


async def tick(w, minutes=1):
    w.clock.t += timedelta(minutes=minutes)
    await w.jobs.tick(w.clock.t)
    await w.jobs.drain()


def priced_task(w, title, cost, *, runtime="claude", account="claude-a", mode="code"):
    t = w.core.create_task(title, "app", mode=mode)
    run = w.core.create_run(t.id, runtime, "build", account, "/w", "b")
    with w.core.tx():
        w.core.conn.execute(
            "INSERT INTO run_usage(id, run_id, task_id, runtime, account, segment,"
            " seq, input_tokens, output_tokens, cache_read_tokens,"
            " cache_write_tokens, reasoning_tokens, cost_usd, cost_source,"
            " raw_json, recorded_at) VALUES (?,?,?,?,?,'s',?,1000,200,50000,100,0,"
            " ?,?,'{}',?)",
            (f"u{next(N)}", run.id, t.id, runtime, account, next(N), cost,
             "none" if cost is None else "reported", w.core.now()),
        )  # fmt: skip
        # history: the run ended (it holds no slot)
        w.core.conn.execute("UPDATE runs SET status = 'done' WHERE id = ?", (run.id,))
    return t, run


class FakeJudge:
    def __init__(self):
        self.models = []

    def account(self):
        return "claude-b"

    async def judge(self, prompt, *, model, timeout_s):
        self.models.append(model)
        return ModelResult("not json", 0.04, Usage(900, 60, 0, 0))


def queue_judgement(core, n):
    wid, now = f"w{n}", core.now()
    with core.tx():
        core.conn.execute(
            "INSERT INTO pr_watches(id, url, slug, number, task_id, origin, state,"
            " head_sha, next_poll_at, deadline_at, created_at, updated_at) VALUES"
            " (?,?,'octo/app',?,NULL,'manual','watching',?,?,?,?,?)",
            (wid, f"https://github.com/octo/app/pull/{n}", n, HEAD, now, now, now,
             now),
        )  # fmt: skip
        core.conn.execute(
            "INSERT INTO pr_watch_items(watch_id, kind, gh_id, author, association,"
            " body, created_at, path, line) VALUES (?, 'review_comment', 1,"
            " 'alice', 'MEMBER', 'please fix', ?, 'a.py', 3)",
            (wid, now),
        )
        judge.queue_judgement_tx(core.conn, wid, HEAD, ["review_comment:1"],
                                 now=core.clock())  # fmt: skip


async def test_spend_world(w, fake):
    core, client = w.core, w.client
    s = w.config.settings

    # 1 seeded usage: the right top spenders, each with its source
    big, big_run = priced_task(w, "Big build", 4.0)
    for n in range(5):
        priced_task(w, f"Peer {n}", 1.0)
    priced_task(w, "Codex review", None, runtime="codex",
                           account="codex-a", mode="plan")  # fmt: skip
    chat = ag.start(core, kind="orchestrator", label="Orchestrator chat",
                    account="claude-b")  # fmt: skip
    ag.add_usage(core, chat, Usage(5000, 800, 90000, 0), 2.5)
    got = client.get("/api/spend", headers=H).json()
    top = [(r["label"], r["cost_usd"], r["cost_source"]) for r in got["top"]]
    assert top[:2] == [("Big build", 4.0, "reported"),
                       ("Orchestrator chat", 2.5, "reported")]  # fmt: skip
    assert top[-1] == ("Codex review", None, "none")
    assert got["top"][0]["agent_id"] == big_run.id
    assert got["top"][0]["task_id"] == big.id
    assert got["totals"]["cost_usd"] == 11.5 and got["totals"]["unpriced"] == 1
    roles = {r["role"]: r["cost_usd"] for r in got["by_role"]}
    assert roles == {"task · code": 9.0, "orchestrator": 2.5, "task · plan": 0.0}
    w.steps.append({"step": "1 top spenders", "top": top[:3],
                    "total": got["totals"]["cost_usd"],
                    "unpriced": got["totals"]["unpriced"]})  # fmt: skip

    # 2 the 4x task gets one note, once
    await tick(w)
    await tick(w)
    notes = core.conn.execute(
        "SELECT a.key, a.decision, m.text FROM attention_items a JOIN messages m"
        " ON m.id = a.message_id WHERE a.event_kind = 'spend.expensive'"
    ).fetchall()
    assert [(n["key"], n["decision"]) for n in notes] == [
        (f"spend_expensive:{big.id}", "unread")
    ]
    w.steps.append({"step": "2 one note for the 4x task", "text": notes[0]["text"]})

    # 3 crossing a daily cap drains crew once; nothing running is stopped
    live = core.create_task("Running", "app")
    run = await w.manager.start_task(live.id)
    s.budget.daily_usd = 10.0
    await tick(w)
    await tick(w)
    drains = [c["argv"] for c in fake.calls() if c["argv"][0] == "drain"]
    assert len(drains) == 1, drains
    assert core.get_run(run.id).status == "running"
    controls = client.get("/api/spend/controls", headers=H).json()
    assert controls["hold"]["drained"] is True and controls["hold"]["kind"] == "daily"
    cap_notes = core.conn.execute(
        "SELECT decision FROM attention_items WHERE event_kind = 'spend.cap'"
    ).fetchall()
    assert [r[0] for r in cap_notes] == ["unread"]
    lifted = client.post("/api/spend/lift", headers=H).json()
    assert lifted["hold"] is None
    assert [c["argv"][0] for c in fake.calls()].count("undrain") == 1
    await tick(w)
    assert len([c for c in fake.calls() if c["argv"][0] == "drain"]) == 1
    w.steps.append({"step": "3 daily cap drains crew once", "drain": drains[0],
                    "run": "running", "lifted": True})  # fmt: skip

    # 4 frugal: the judge's and a helper's model change, a builder's does not
    s.pr_watch.judge_model = "claude-sonnet-5-5"
    fj = FakeJudge()
    queue_judgement(core, 1)
    await judge.run_next(core, fj, s.pr_watch, now=core.clock())
    assert client.post("/api/spend/mode", json={"mode": "frugal"},
                       headers=H).json()["mode"] == "frugal"  # fmt: skip
    queue_judgement(core, 2)
    await judge.run_next(core, fj, s.pr_watch, now=core.clock())
    assert fj.models == ["claude-sonnet-5-5", "claude-haiku-5-5"]
    judged = core.conn.execute(
        "SELECT model, input_tokens, cost_usd FROM agent_usage WHERE kind = 'judge'"
        " ORDER BY id"
    ).fetchall()
    assert [tuple(r) for r in judged] == [
        ("claude-sonnet-5-5", 900, 0.04),
        ("claude-haiku-5-5", 900, 0.04),
    ]

    child = core.create_task("Helper review for Big build", "app", mode="review")
    with core.tx():
        core.conn.execute("UPDATE tasks SET parent_id = ? WHERE id = ?",
                          (big.id, child.id))  # fmt: skip
        core.conn.execute(
            "INSERT INTO helper_requests(id, parent_task_id, parent_run_id, kind,"
            " brief, state, child_task_id, created_at, updated_at) VALUES"
            " ('hr_1', ?, ?, 'review', 'look', 'running', ?, ?, ?)",
            (big.id, big_run.id, child.id, core.now(), core.now()),
        )
    helper_run = core.create_run(child.id, "claude", "review", "claude-a", "/w", None)
    helper_model = w.manager._spec_of(core.get_run(helper_run.id)).model
    builder_model = w.manager._spec_of(core.get_run(run.id)).model
    assert helper_model == "claude-haiku-5-5"
    assert builder_model != "claude-haiku-5-5"
    w.steps.append({"step": "4 frugal", "judge_models": fj.models,
                    "helper_model": helper_model,
                    "builder_model_unchanged": True})  # fmt: skip

    # 5 (037) the board: each card's cost is its task's and its children's
    with core.tx():
        core.conn.execute(
            "INSERT INTO run_usage(id, run_id, task_id, runtime, account, segment,"
            " seq, input_tokens, output_tokens, cache_read_tokens,"
            " cache_write_tokens, reasoning_tokens, cost_usd, cost_source,"
            " raw_json, recorded_at) VALUES (?,?,?,'claude','claude-a','s',?,"
            " 10,10,0,0,0,0.5,'reported','{}',?)",
            (f"u{next(N)}", helper_run.id, child.id, next(N), core.now()),
        )  # fmt: skip
    board = client.get("/api/board?idle=true", headers=H).json()
    cost = {c["title"]: c["cost_usd"] for col in board["columns"].values()
            for c in col}  # fmt: skip
    assert cost["Big build"] == 4.5
    assert cost["Peer 0"] == 1.0
    assert cost["Codex review"] is None
    w.steps.append({"step": "5 board card costs", "costs": {
        k: cost[k] for k in ("Big build", "Peer 0", "Codex review")}})  # fmt: skip
    write_world_artifact(
        SimpleNamespace(transcript=SimpleNamespace(steps=w.steps)), ARTIFACT, "spend"
    )
