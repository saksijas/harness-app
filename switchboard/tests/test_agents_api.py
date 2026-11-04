"""048 Task 3: the Agents read API (spec 2026-11-03-048-050 §3.4; plan P8,
P9).

Failure modes, written before the code (AGENTS.md):
1. a run gets the wrong role (a composed agent shown as a task, a helper or
   a jam missed), or a session's role is not its kind;
2. a short call is listed with the agents (it must fold under `short`);
3. ended rows come before live ones, or the newest is not first;
4. a filter drops a match ("agent" must match "agent · build") or keeps a
   miss; the list is unbounded (window and limit);
5. an unknown id is a 200; a session's transcript or body comes from the
   run table (or another session); a run id is not served as the run's own
   transcript;
6. can_steer is true for an ended run or a closed task.
"""

import asyncio
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.core import agent_sessions as ag
from switchboard.core import capacity, transcript
from switchboard.core.runs import RunManager
from switchboard.web.agents_api import session_feed
from switchboard.web.api import api_router
from switchboard.web.stream import EventStreams
from tests.test_stream import H, collect


@pytest.fixture
def world(config, core):
    capacity.sync_accounts(core, config.accounts)
    manager = RunManager(core, config, {})
    app = FastAPI()
    app.include_router(api_router(manager), prefix="/api")
    return TestClient(app)


def get(client, path):
    r = client.get(path, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def run(core, title="Fix login", *, mode="code", workflow="manual", repo="app"):
    task = core.create_task(title, repo, mode=mode, workflow=workflow)
    return task.id, core.create_run(
        task.id, "claude", "build", "claude-a", "/w", "b"
    ).id


def link_agent(core, parent, child, capability, ordinal):
    with core.tx():
        core.conn.execute(
            "INSERT INTO compose_agents (agent_id, task_id, ordinal, capability,"
            " runtime, state, brief_digest, created_at)"
            " VALUES (?, ?, ?, ?, 'claude', 'running', 'd', ?)",
            (child, parent, ordinal, capability, core.now()),
        )


def link_helper(core, parent, parent_run, child):
    with core.tx():
        core.conn.execute(
            "INSERT INTO helper_requests (id, parent_task_id, parent_run_id, kind,"
            " brief, state, child_task_id, created_at, updated_at)"
            " VALUES ('h1', ?, ?, 'review', 'b', 'running', ?, 'n', 'n')",
            (parent, parent_run, child),
        )


def link_jam(core, task):
    with core.tx():
        core.conn.execute(
            "INSERT INTO jams (jam_id, task_id, repo, title, base_sha, created_at,"
            " last_active_at) VALUES ('j1', ?, 'app', 'Idea', ?, 'n', 'n')",
            (task, "a" * 40),
        )


def roles(body):
    return {a["label"]: a["role"] for a in body["agents"]}


def test_roles(world, core):
    parent, parent_run = run(core, "Composed", workflow="composed")
    for n, cap in enumerate(("build", "review")):
        child, _ = run(core, f"agent {cap}")
        link_agent(core, parent, child, cap, n)
    helper, _ = run(core, "helper")
    link_helper(core, parent, parent_run, helper)
    jam, _ = run(core, "jam", mode="plan")
    link_jam(core, jam)
    run(core, "stack", workflow="review_stack")
    run(core, "plain", mode="review")
    ag.start(core, kind="orchestrator", label="Orchestrator chat")
    got = roles(get(world, "/api/agents"))
    assert got == {
        "Composed": "task · code",
        "agent build": "agent · build",
        "agent review": "agent · review",
        "helper": "helper · review",
        "jam": "jam",
        "stack": "stack review",
        "plain": "task · review",
        "Orchestrator chat": "orchestrator",
    }


def test_sessions_and_short(world, core):
    a = ag.start(core, kind="orchestrator", label="Orchestrator wake: question",
                 task_id="t_x", account="claude-a")  # fmt: skip
    ag.append(core, a, "assistant", transcript.text_body("Answered."))
    ag.finish(core, a, status="done", cost_usd=0.02)
    j = ag.start(core, kind="judge", label="PR judge octo/app#7", short=True)
    body = get(world, "/api/agents")
    [row] = body["agents"]
    assert row == {
        "id": a, "source": "session", "role": "orchestrator",
        "label": "Orchestrator wake: question", "repo": None, "task_id": "t_x",
        "account": "claude-a", "state": "ended", "started_at": row["started_at"],
        "ended_at": row["ended_at"], "last_line": "Answered.", "run_id": None,
        "can_steer": False, "cost_usd": 0.02,
    }  # fmt: skip
    assert [s["id"] for s in body["short"]] == [j]
    assert body["short"][0]["state"] == "running"


def test_live_first_then_newest(world, core):
    t0 = core.clock()
    times = iter(t0 + timedelta(minutes=i) for i in range(10))
    core.clock = lambda: next(times)
    old_live = ag.start(core, kind="orchestrator", label="old live")
    ended = ag.start(core, kind="ask", label="ended newer")
    new_live = ag.start(core, kind="orchestrator", label="new live")
    ag.finish(core, ended, status="failed", error="x")
    core.clock = lambda: t0 + timedelta(minutes=20)
    ids = [a["id"] for a in get(world, "/api/agents")["agents"]]
    assert ids == [new_live, old_live, ended]


def test_filters(world, core):
    parent, _ = run(core, "Composed", workflow="composed")
    child, _ = run(core, "agent build", repo="app")
    link_agent(core, parent, child, "build", 0)
    ag.start(core, kind="orchestrator", label="chat")
    assert set(roles(get(world, "/api/agents?role=agent"))) == {"agent build"}
    assert set(roles(get(world, "/api/agents?role=agent%20·%20build"))) == {
        "agent build"
    }
    assert set(roles(get(world, "/api/agents?role=orchestrator"))) == {"chat"}
    assert set(roles(get(world, "/api/agents?repo=app"))) == {"Composed", "agent build"}
    core.set_run_status(core.list_runs(task_id=child)[0].id, "done")
    assert set(roles(get(world, "/api/agents?state=ended"))) == {"agent build"}
    assert roles(get(world, "/api/agents?repo=nope")) == {}


def test_limit_and_window(world, core):
    t0 = core.clock()
    core.clock = lambda: t0 - timedelta(days=8)
    old = ag.start(core, kind="ask", label="old")
    ag.finish(core, old, status="done")
    ag.start(core, kind="orchestrator", label="old but live")
    core.clock = lambda: t0
    for i in range(3):
        ag.start(core, kind="ask", label=f"n{i}")
    labels = set(roles(get(world, "/api/agents")))
    assert "old" not in labels and "old but live" in labels
    assert len(get(world, "/api/agents?limit=2")["agents"]) == 2
    r = world.get("/api/agents?limit=501", headers=H)
    assert r.status_code == 422


def test_detail_404_and_can_steer(world, core):
    _, run_id = run(core)
    r = world.get("/api/agents/ag_000000000000", headers=H)
    assert r.status_code == 404
    assert world.get("/api/agents/r_nope", headers=H).status_code == 404
    d = get(world, f"/api/agents/{run_id}")
    assert (d["source"], d["run_id"], d["worktree"], d["can_steer"]) == (
        "run",
        run_id,
        "/w",
        True,
    )
    core.set_run_status(run_id, "done")
    assert get(world, f"/api/agents/{run_id}")["can_steer"] is False
    a = ag.start(core, kind="ask", label="Ask", parent_id=run_id)
    assert get(world, f"/api/agents/{a}")["parent_id"] == run_id


def test_session_transcript_page_and_body(world, core):
    a = ag.start(core, kind="ask", label="Ask")
    b = ag.start(core, kind="ask", label="other")
    for i in range(3):
        ag.append(core, a, "assistant", transcript.text_body(f"m{i}"))
    ag.append(core, b, "assistant", transcript.text_body("other"))
    big = "x" * (17 * 1024)
    ag.append(core, a, "tool_result", transcript.tool_body(big), tool_id="t")
    page = get(world, f"/api/agents/{a}/transcript?limit=2")
    assert [e["seq"] for e in page["entries"]] == [3, 4]
    assert page["next_before"] == 3
    entry = page["entries"][1]
    assert (
        entry["preview"] and entry["body_url"] == f"/api/agents/{a}/transcript/4/body"
    )
    r = world.get(entry["body_url"], headers=H)
    assert r.status_code == 200 and r.text == big
    assert world.get(f"/api/agents/{a}/transcript/9/body", headers=H).status_code == 404
    assert get(world, f"/api/agents/{b}/transcript")["entries"][0]["body"] == "other"


def test_run_id_delegates(world, core):
    _, run_id = run(core)
    transcript.append(core, run_id, "assistant", transcript.text_body("from run"))
    page = get(world, f"/api/agents/{run_id}/transcript")
    assert [e["body"] for e in page["entries"]] == ["from run"]
    r = world.get(f"/api/agents/{run_id}/transcript/1/body", headers=H)
    assert r.text == "from run"


def test_session_stream_frames_and_state(core):
    a = ag.start(core, kind="ask", label="Ask")
    ag.append(core, a, "user", transcript.text_body("q"))
    streams = EventStreams(core, poll_interval=0.01, lifetime=5)

    def between(i):
        if i == 1:
            ag.append(core, a, "assistant", transcript.text_body("answer"))
            ag.finish(core, a, status="done")

    frames = asyncio.run(
        collect(streams, 0, polls=3, between=between, feed=session_feed(core, a))
    )
    text = "\n".join(str(f) for f in frames)
    assert '"answer"' in text and "done" in text
