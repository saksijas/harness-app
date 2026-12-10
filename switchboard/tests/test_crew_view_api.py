"""088 T17: the crew view's reads (loops, fleet, tick log), the Agents rows of
crew loops, a held loop started from the desk, and the orchestrator watching.

Ways it can fail, written before the code:
1. a read runs crew (the bridge), git or gh, or takes 500 ms or more warm;
2. a loop row invents what crew knows: its role, its ceiling, its stop code
   or its prompt must be crew's (through the bridge), never a copy;
3. the next step is another loop's tick line, or an old one;
4. a failed fleet read drops the last good one, or hides why it failed;
5. the tick log is unbounded or oldest first;
6. an Agents row of a crew loop reads as a plain task, or offers Steer;
7. any path sends a message into a crew loop's run (message_agent,
   send_to_run, interrupt_run, RunManager.send);
8. an error or host stop is silent, or a park, a rotation, a limit or an
   `off` pushes and wakes the orchestrator;
9. the first fleet read after a restart reports every old stop again;
10. Start launches with a prompt Switchboard wrote (crew's `launch_prompt`
    is the only source), as someone else, twice for a double click, while
    the host is paused or stopped, or for a loop the policy does not have.
"""

import json
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from switchboard import attention
from switchboard.config import CrewLoopSpec
from switchboard.core import crew_host, crew_loops, crew_view
from switchboard.core.crew_platform import (
    CrewPlatformError,
    FleetDoc,
    LoopsDoc,
)
from switchboard.core.runs import RunClosed
from switchboard.jobs import crew_platform_jobs as jobs
from switchboard.orchestrator import policy
from switchboard.orchestrator.agent import INFO_KINDS, Orchestrator, WakeContext
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.web.api import api_router
from tests.test_crew_loops import h  # noqa: F401 (fixture)
from tests.test_stream import H

BUILDER = ".claude/skills/crew-builder/SKILL.md"
REVIEWER = ".claude/skills/crew-reviewer/SKILL.md"


def info(**records):
    """A `loops` answer: b1 and reviewer-1, each with its record (or none)."""
    loops = {
        "b1": {"name": "mustafa-b1", "role": "builder", "ceiling": 300000},
        "reviewer-1": {"name": "mustafa-reviewer-1", "role": "reviewer",
                       "ceiling": 200000},
    }  # fmt: skip
    for key, rec in records.items():
        loops[key]["record"] = rec
    return LoopsDoc.model_validate({"host": "MAC", "loops": loops})


def stopped(code, at="2026-11-17T15:00:00Z"):
    return {"code": code, "started_at": "2026-11-17T12:00:00Z", "stopped_at": at}


LIVE_RECORD = {"started_at": "2026-11-17T12:00:00Z", "stopped_at": None}

FLEET = {
    "asOf": "2026-11-17T15:00:00Z",
    "people": [
        {"person": "Michael", "loops": [
            {"name": "michael-b2", "role": "builder", "state": "live",
             "host": "RAPTOR", "work": "NEW-12", "last": "pull NEW-12",
             "lastAt": "2026-11-17T14:59:00Z"},
        ]},
        {"person": "Mustafa", "loops": [
            {"name": "mustafa-b1", "role": "builder", "state": "live",
             "host": "MAC", "work": "#3001", "last": "opened #3001"},
        ]},
    ],
    "lines": ["fleet (roster thread):", "  Michael@RAPTOR b2: live since …"],
}  # fmt: skip


class FakeCrew:
    """The bridge's view verbs as a fake platform; records every call."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.loops_doc = info()
        self.fleet_doc: FleetDoc | None = FleetDoc.model_validate(FLEET)
        self.fail: str | None = None

    async def loops(self, person, loops):
        self.calls.append(("loops", person, dict(loops)))
        if self.fail:
            raise CrewPlatformError(self.fail, 2)
        return self.loops_doc

    async def fleet(self):
        self.calls.append(("fleet",))
        if self.fail or self.fleet_doc is None:
            raise CrewPlatformError(self.fail or "slack refused the read", 2)
        return self.fleet_doc

    async def launch_prompt(self, key, person, skill):
        self.calls.append(("launch-prompt", key, person, skill))
        return (
            f"You are crew loop {person.lower()}-{key} on MAC, started by "
            f"{person}. Follow the role skill at {skill}."
        )


@pytest.fixture
async def v(h):  # noqa: F811
    cp = h.config.settings.crew_platform
    cp.person = "Mustafa"
    cp.loops = {
        "builder": CrewLoopSpec(count=1, account="claude-a"),
        "reviewer": CrewLoopSpec(count=1),
    }
    crew = FakeCrew()
    h.manager.crew_platform = crew
    heard: list[tuple[str, dict]] = []

    async def listener(kind, data):
        heard.append((kind, data))

    h.manager.listeners.append(listener)
    app = FastAPI()
    app.include_router(api_router(h.manager), prefix="/api")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sb", headers=H
    ) as client:
        yield SimpleNamespace(h=h, crew=crew, client=client, heard=heard)


async def refresh(v):
    await crew_view.refresh(v.h.core, v.h.config, v.crew, v.h.manager)


async def launch(v, name="mustafa-b1", account="claude-a"):
    loop_id = crew_loops.request_launch(v.h.core, name, "go", account, None)
    await crew_loops.pump(v.h.manager)
    return v.h.core.conn.execute(
        "SELECT * FROM crew_loops WHERE id = ?", (loop_id,)
    ).fetchone()


def tick(core, line, at="t1"):
    core.record_event(
        *jobs.TICK_SUBJECT, "crew.tick", line=line, step=line.split()[0], tick=at
    )


def items(core):
    return core.conn.execute(
        "SELECT event_kind, key, decision FROM attention_items ORDER BY rowid"
    ).fetchall()


async def timed_get(client, url):
    await client.get(url)  # warm
    t0 = time.perf_counter()
    r = await client.get(url)
    assert time.perf_counter() - t0 < 0.5, url
    assert r.status_code == 200, r.text
    return r.json()


# --- loops ----------------------------------------------------------------------


async def test_loops_rows(v):
    core = v.h.core
    row = await launch(v)
    crew_loops.record_context(core, row["run_id"], 123456)
    parked = stopped("parked: requests")
    v.crew.loops_doc = info(b1=LIVE_RECORD, **{"reviewer-1": parked})
    await refresh(v)
    assert v.crew.calls[0] == (
        "loops", "Mustafa", {"b1": BUILDER, "reviewer-1": REVIEWER}
    )  # fmt: skip
    tick(core, "keep b1", "t1")
    tick(core, "hold reviewer-1: parked (requests) until 16:00", "t1")
    tick(core, "keep b10: another loop", "t2")  # not b1's
    core.record_event(
        "run", row["run_id"], "run.message", text="Pulled NEW-12, building."
    )
    calls = len(v.crew.calls)

    rows = await timed_get(v.client, "/api/crew-platform/loops")

    assert len(v.crew.calls) == calls  # the read ran no crew
    by = {r["name"]: r for r in rows}
    assert list(by) == ["mustafa-b1", "mustafa-reviewer-1"]
    b1, r1 = by["mustafa-b1"], by["mustafa-reviewer-1"]
    assert (b1["role"], b1["status"], b1["ceiling"]) == ("builder", "busy", 300000)
    assert (b1["context_tokens"], b1["account"]) == (123456, "claude-a")
    assert b1["run_id"] == row["run_id"] and b1["id"] == row["id"]
    assert b1["next_step"] == "keep b1"
    assert b1["job"] == "#3001"  # crew's roster read of the loop's work
    assert b1["last_line"] == "Pulled NEW-12, building."
    assert b1["code"] is None and b1["startable"] is False
    assert (r1["role"], r1["status"], r1["ceiling"]) == ("reviewer", "none", 200000)
    assert (r1["code"], r1["park_condition"]) == ("parked: requests", "requests")
    assert r1["next_step"] == "hold reviewer-1: parked (requests) until 16:00"
    assert r1["id"] is None and r1["startable"] is True


# --- Agents rows ----------------------------------------------------------------


async def test_agents_row_role_and_no_steer(v):
    row = await launch(v)
    plain = await v.h.manager.start_task(v.h.core.create_task("T", "app").id)
    got = (await v.client.get("/api/agents")).json()["agents"]
    by = {a["run_id"]: a for a in got}
    crew = by[row["run_id"]]
    assert (crew["role"], crew["label"], crew["can_steer"]) == (
        "crew · builder", "mustafa-b1", False
    )  # fmt: skip
    assert by[plain.id]["role"].startswith("task") and by[plain.id]["can_steer"]
    one = (await v.client.get(f"/api/agents/{row['run_id']}")).json()
    assert one["role"] == "crew · builder" and one["can_steer"] is False


# --- fleet ----------------------------------------------------------------------


async def test_fleet_snapshot_read_fast(v):
    core = v.h.core
    empty = (await v.client.get("/api/crew-platform/fleet")).json()
    assert (empty["as_of"], empty["people"]) == (None, [])
    await refresh(v)
    calls = len(v.crew.calls)
    got = await timed_get(v.client, "/api/crew-platform/fleet")
    assert len(v.crew.calls) == calls
    assert got["as_of"] and got["stale_since"] is None and got["refreshing"] is False
    assert [p["person"] for p in got["people"]] == ["Michael", "Mustafa"]
    assert got["people"][0]["loops"][0] == {
        "name": "michael-b2", "role": "builder", "state": "live", "since": None,
        "host": "RAPTOR", "work": "NEW-12", "last": "pull NEW-12",
        "last_at": "2026-11-17T14:59:00Z",
    }  # fmt: skip
    assert got["lines"][0] == "fleet (roster thread):"

    # a failed read keeps the last good fleet and says why
    v.crew.fail = "slack refused the read: missing_scope"
    await refresh(v)
    again = (await v.client.get("/api/crew-platform/fleet")).json()
    assert again["people"] == got["people"] and again["as_of"] == got["as_of"]
    assert again["stale_since"] is not None
    assert again["stale_reason"] == "slack refused the read: missing_scope"
    assert core.get_kv(crew_view.FLEET_KV)  # stored, not computed per read


# --- tick log -------------------------------------------------------------------


async def test_ticks_latest_50(v):
    for n in range(60):
        tick(v.h.core, f"keep b{n}", f"t{n}")
    got = await timed_get(v.client, "/api/crew-platform/ticks")
    assert len(got) == 50
    assert got[0]["line"] == "keep b59" and got[-1]["line"] == "keep b10"
    assert (got[0]["step"], got[0]["tick"]) == ("keep", "t59") and got[0]["at"]
    five = (await v.client.get("/api/crew-platform/ticks?limit=5")).json()
    assert [t["line"] for t in five] == [f"keep b{n}" for n in (59, 58, 57, 56, 55)]
    assert (await v.client.get("/api/crew-platform/ticks?limit=0")).status_code == 422


# 089: one loop's ticks, for the desk's agent page
async def test_ticks_name_their_loop_and_filter_by_it(v):
    core = v.h.core
    tick(core, "launch b1 (resume note)", "t1")
    for n in range(30):
        tick(core, f"keep reviewer-1 {n}", "t2")
    tick(core, "error: cannot prepare the tick: disk full", "t3")
    tick(core, "keep mustafa-b1: rotate at 280k", "t3")
    every = (await v.client.get("/api/crew-platform/ticks?limit=3")).json()
    assert [t["loop"] for t in every] == ["mustafa-b1", None, "mustafa-reviewer-1"]
    got = await timed_get(v.client, "/api/crew-platform/ticks?loop=mustafa-b1&limit=5")
    # past the 30 lines of another loop, newest first, nothing else's
    assert [t["line"] for t in got] == [
        "keep mustafa-b1: rotate at 280k",
        "launch b1 (resume note)",
    ]
    url = "/api/crew-platform/ticks?loop=mustafa-b1&limit=1"
    one = (await v.client.get(url)).json()
    assert [t["tick"] for t in one] == ["t3"]
    none = (await v.client.get("/api/crew-platform/ticks?loop=mustafa-qa9")).json()
    assert none == []


# --- stops: attention and the orchestrator --------------------------------------


async def test_error_stop_interrupts_and_wakes_orchestrator(v):
    core = v.h.core
    v.crew.loops_doc = info(b1=LIVE_RECORD)
    await refresh(v)  # the first read seeds; nothing is reported
    assert core.events_for("crew_loop", "mustafa-b1") == []

    v.crew.loops_doc = info(b1=stopped("error: no report"), **{"reviewer-1": None})
    await refresh(v)
    [ev] = core.events_for("crew_loop", "mustafa-b1")
    assert (ev["kind"], ev["code"], ev["source"]) == (
        "crew.loop.stopped", "error: no report", "crew"
    )  # fmt: skip
    [item] = items(core)
    assert item["event_kind"] == "crew.loop.stopped"
    assert item["decision"] == "interrupt"
    assert [k for k, _ in v.heard if k == "crew_loop_stopped"] == ["crew_loop_stopped"]
    await refresh(v)  # the same stop is reported once
    assert len(core.events_for("crew_loop", "mustafa-b1")) == 1

    # the wake: an informational one the orchestrator merges, never a user's
    orch = Orchestrator.__new__(Orchestrator)
    orch.core = core
    wake = orch._describe("crew_loop_stopped", dict(v.heard[-1][1]))
    assert wake is not None and wake.kind == "crew_loop_stopped"
    assert wake.kind in INFO_KINDS and "mustafa-b1" in wake.text
    assert "error: no report" in wake.text

    # a host credential stop interrupts too
    v.crew.loops_doc = info(
        b1=stopped("error: no report"),
        **{"reviewer-1": stopped("host: credential gh", "2026-11-17T15:05:00Z")},
    )
    await refresh(v)
    assert [i["decision"] for i in items(core)] == ["interrupt", "interrupt"]

    # a crew loop's run that fails (crew could not record it) interrupts
    row = await launch(v)
    core.set_run_status(row["run_id"], "failed")
    await crew_loops.pump(v.h.manager)
    run_stop = core.events_for("crew_loop", "mustafa-b1")[-1]
    assert (run_stop["code"], run_stop["source"]) == ("error: run failed", "run")
    assert len(items(core)) == 3
    await crew_loops.pump(v.h.manager)  # once
    assert len(core.events_for("crew_loop", "mustafa-b1")) == 2


@pytest.mark.parametrize(
    "code", ["parked: pullable", "shift", "error: context", "limit", "off", "done"]
)
async def test_park_and_rotation_silent(v, code):
    core = v.h.core
    v.crew.loops_doc = info(b1=LIVE_RECORD)
    await refresh(v)
    v.crew.loops_doc = info(b1=stopped(code))
    await refresh(v)
    [ev] = core.events_for("crew_loop", "mustafa-b1")
    assert ev["code"] == code
    assert items(core) == []
    assert [k for k, _ in v.heard if k == "crew_loop_stopped"] == []
    assert attention.crew_stop_interrupts(code) is False


# --- no message path into a crew loop -------------------------------------------


async def _noop(text: str) -> None:
    return None


def err(result) -> str:
    assert result.get("is_error") is True, result
    return result["content"][0]["text"]


async def test_orchestrator_has_no_message_path_to_crew_loop(v):
    row = await launch(v)
    run_id = row["run_id"]
    msg = v.h.core.record_message("user_to_orch", "web", "tell b1 to hurry")
    tools = OrchestratorTools(
        v.h.manager, _noop, wake=WakeContext(kind="user_message", message_id=msg.id)
    )
    assert "crew loop" in err(
        await tools.message_agent({"agent_id": run_id, "text": "hurry"})
    )
    assert "crew loop" in err(
        await tools.message_agent({"agent_id": row["task_id"], "text": "hurry"})
    )
    assert "crew loop" in err(await tools.send_to_run({"run_id": run_id, "text": "x"}))
    assert "crew loop" in err(await tools.interrupt_run({"run_id": run_id}))
    with pytest.raises(RunClosed):
        await v.h.manager.send(run_id, "hurry")
    r = await v.client.post(f"/api/runs/{run_id}/send", json={"text": "hurry"})
    assert r.status_code == 409
    assert v.h.fake.sent == [] and v.h.fake.interrupted == []
    # the read tools are there, and read only
    for name in ("crew_loops", "crew_fleet", "crew_needs"):
        assert name in policy.TOOL_NAMES and name in policy.UNGATED_TOOLS
        assert name not in policy.USER_WAKE_TOOLS
        assert name in policy.NON_USER_SESSION_TOOLS
    events = OrchestratorTools(v.h.manager, _noop, wake=WakeContext(kind="events"))
    got = await events.crew_loops({})
    assert not got.get("is_error"), got
    names = [r["name"] for r in json.loads(got["content"][0]["text"])["loops"]]
    assert names == ["mustafa-b1", "mustafa-reviewer-1"]
    assert not (await events.crew_fleet({})).get("is_error")
    assert not (await events.crew_needs({})).get("is_error")


# --- Start a held loop ----------------------------------------------------------


async def test_start_held_loop_uses_crews_prompt(v):
    core = v.h.core
    v.crew.loops_doc = info(b1=stopped("off"))
    await refresh(v)
    r = await v.client.post("/api/crew-platform/loops/mustafa-b1/start")
    assert r.status_code == 202, r.text
    loop_id = r.json()["loop_id"]
    assert ("launch-prompt", "b1", "Mustafa", BUILDER) in v.crew.calls
    row = core.conn.execute(
        "SELECT * FROM crew_loops WHERE id = ?", (loop_id,)
    ).fetchone()
    assert row["name"] == "mustafa-b1" and row["account"] == "claude-a"
    assert row["prompt"] == (
        "You are crew loop mustafa-b1 on MAC, started by Mustafa. Follow the "
        f"role skill at {BUILDER}."
    )
    assert row["resume_note"] is None
    [ev] = [e for e in core.events_for("crew_loop", "mustafa-b1")
            if e["kind"] == "crew.loop.start"]  # fmt: skip
    assert (ev["by"], ev["via"], ev["loop_id"]) == ("operator", "web", loop_id)
    # a double click: the loop is live, nothing more is requested
    again = await v.client.post("/api/crew-platform/loops/mustafa-b1/start")
    assert again.status_code == 409
    await crew_loops.pump(v.h.manager)
    assert (
        core.conn.execute(
            "SELECT COUNT(*) FROM crew_loops WHERE name = 'mustafa-b1'"
        ).fetchone()[0]
        == 1
    )
    assert (
        v.h.core.get_run(
            core.conn.execute(
                "SELECT run_id FROM crew_loops WHERE id = ?", (loop_id,)
            ).fetchone()[0]
        ).status
        == "running"
    )
    # a loop the policy does not have
    assert (await v.client.post("/api/crew-platform/loops/mustafa-b9/start")
            ).status_code == 404  # fmt: skip


async def test_start_refused_when_host_not_running(v):
    core = v.h.core
    for state in ("paused", "stopped"):
        core.set_kv(crew_host.KV, state)
        r = await v.client.post("/api/crew-platform/loops/mustafa-b1/start")
        assert r.status_code == 409 and state in r.json()["detail"]
    assert [c for c in v.crew.calls if c[0] == "launch-prompt"] == []
    assert core.conn.execute("SELECT COUNT(*) FROM crew_loops").fetchone()[0] == 0
    rows = (await v.client.get("/api/crew-platform/loops")).json()
    assert {r["startable"] for r in rows} == {False}


# 088 T18: the web's interrupt refuses a crew loop's run, as send does; the
# host's state is a read (the desk's Pause / Resume)


async def test_web_interrupt_refuses_crew_loop_run(v):
    row = await launch(v)
    run_id = row["run_id"]
    r = await v.client.post(f"/api/runs/{run_id}/interrupt")
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == "A crew loop takes no messages."
    assert v.h.fake.interrupted == []
    assert v.h.core.get_run(run_id).status == "running"


async def test_host_state_read(v):
    r = await v.client.get("/api/crew-platform/host")
    assert r.status_code == 200 and r.json() == {"state": "running"}
    v.h.core.set_kv(crew_host.KV, "paused")
    assert (await v.client.get("/api/crew-platform/host")).json() == {"state": "paused"}


# end 088 T18
