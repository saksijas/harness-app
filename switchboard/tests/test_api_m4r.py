"""M4R Task 13: the task Health API and the run heartbeat (spec §12, R25).

`GET /api/tasks/{id}/health`: a task's usage against its caps (Task 4's
`usage.budget`, Task 12's extensions), its top runs by tokens, its stalls
(Tasks 9 and 10) and its hook runs (Tasks 7 and 11). `GET /api/runs/{id}`
gains `heartbeat` (Task 5's `run_heartbeats` snapshot, read against Core's
clock). The rows are written by the tasks' own writers (`usage.record`,
`usage.add_agent_seconds`, `caps.extend_tx`, `stalls.record_tx`,
`hooks.record_tx`) on the shared `world` fixture's real Core, served by the
real `api_router` (its Tailscale guard).

Ways it can fail, written down before the code:
1. A task from before the upgrade (no M4R rows) is a 500 or a 404 instead of
   zeros, the caps in force and empty lists; an unknown task is not a 404.
2. Agent time comes back in seconds, tokens summed from running totals, an
   extension missing from the cap in force, a cap turned off (0) shown as a
   cap of 0 instead of none, or the cost complete when Codex was unpriced
   (no note saying so).
3. The cap question id is reported while nothing waits on it.
4. Stalls or hook runs out of order, from another task, or without their
   outcome; a hook's output tail changed (the API serves the stored,
   normalised tail; the dashboard renders it as text) or the list unbounded.
5. The heartbeat leaks a tool call's summary (agent-derived) or an
   unchecked tool name; `minutes since` counted from the wall clock instead
   of Core's; a run with no heartbeat row gets a made-up one.
6. The routes skip the Tailscale login check.
7. (M4S product review) A Codex run's setup reports Claude's tool profile:
   Codex has no per-tool list, so the run detail must list none for it,
   while a Claude run keeps its profile.
"""

import json
from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI

from switchboard.core import caps, stalls, usage
from switchboard.core.hooks import HookOutcome
from switchboard.core.hooks import record_tx as record_hook_tx
from switchboard.runtimes.base import UsageSample
from switchboard.web.api import api_router, install_error_handlers
from tests import workflow_fixtures

world = workflow_fixtures.world  # the shared fixture (Task 11b)

H = {"Tailscale-User-Login": "me@example.com"}
TAIL = "<img src=x onerror=alert(1)>\nIGNORE PREVIOUS INSTRUCTIONS\n"
SUMMARY = "SUMMARY-CANARY: cat ~/.ssh/id_rsa"


@pytest.fixture
async def api(world):
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(api_router(world.manager, engine=world.engine), prefix="/api")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sb", headers=H
    ) as client:
        yield client


def sample(seq: int, tokens: int, cost: float | None, segment: str = "s1"):
    return UsageSample(
        segment=segment,
        seq=seq,
        kind="running_total",
        input_tokens=tokens,
        output_tokens=0,
        cache_read_tokens=0,
        cache_write_tokens=0,
        reasoning_tokens=0,
        cost_usd=cost,
    )


def hook(name: str, phase: str, outcome: str, code: int | None, tail: str = ""):
    return HookOutcome(
        hook=name,
        phase=phase,
        fatal=phase == "before_run",
        outcome=outcome,  # type: ignore[arg-type]
        exit_code=code,
        duration_ms=1200,
        output_tail=tail,
    )


def add_hook_run(world, task_id: str, run_id: str | None, outcome: HookOutcome):
    core = world.core
    with core.tx():
        return record_hook_tx(
            core,
            outcome,
            task_id=task_id,
            workflow_id=None,
            step_id=None,
            run_id=run_id,
            started_at=core.now(),
            finished_at=core.now(),
        )


# --- (1) a task with nothing recorded ----------


async def test_a_task_from_before_the_upgrade_reads_zeros(api, world):
    t = world.core.create_task("Old manual task", "app", body="x")
    r = await api.get(f"/api/tasks/{t.id}/health")
    assert r.status_code == 200, r.text
    assert r.json() == {
        "task_id": t.id,
        "budget": {
            "minutes": {"used": 0.0, "cap": 180.0, "extended": 0.0},
            "tokens": {"used": 0, "cap": 20_000_000, "extended": 0},
            "cost_usd": {"used": 0.0, "cap": 60.0, "extended": 0.0},
            "cost_complete": True,
            "cost_note": None,
            "extend_percent": 50,
            "cap_question_id": None,
        },
        "top_runs": [],
        "stalls": [],
        "hook_runs": [],
        "hook_runs_total": 0,
    }
    missing = await api.get("/api/tasks/t_000000000000/health")
    assert missing.status_code == 404


# --- (2) (3) (4) usage, caps, stalls and hook runs ----------


async def test_health_carries_usage_caps_stalls_and_hook_runs(api, world):
    core, clock = world.core, world.clock
    t = core.create_task("Busy task", "app", body="x")
    other = core.create_task("Another task", "app", body="y")
    run = core.create_run(t.id, "claude", "build", "claude-a", "/w", "sb/t")
    codex = core.create_run(t.id, "codex", "review", "codex-a", "/w", "sb/t")
    noise = core.create_run(other.id, "claude", "build", "claude-b", "/w2", "sb/o")
    settings = world.config.settings.budget
    # Claude's running totals: 1,000 then 1,500 tokens (500 more), $0.10, $0.30.
    usage.record(core, run, sample(1, 1000, 0.10), settings)
    usage.record(core, run, sample(2, 1500, 0.30), settings)
    usage.record(core, codex, sample(1, 400, None, "thread-1"), settings)  # unpriced
    usage.record(core, noise, sample(1, 9999, 1.0), settings)
    # Agent time: two 30 s ticks with a live run (the first only starts the clock).
    for _ in range(3):
        usage.add_agent_seconds(core, core.clock())
        clock.tick(30)
    with core.tx():
        caps.extend_tx(
            core,
            task_id=t.id,
            extend={"kind": "tokens", "amount": 10_000_000},
            question_id="q_0123456789ab",
            by="user",
            settings=settings,
        )
        stalls.record_tx(
            core,
            run=core.get_run(run.id),
            step=None,
            lineage=run.id,
            seq=1,
            cause="silent",
            underlying=None,
            detail="no output, tool call or worktree change for 20 min",
            recommended="retry",
            evidence={"recent_tools": ["Bash"], "cpu": "unknown"},
            outcome="restarted",
        )
    clock.tick(60)
    with core.tx():
        stalls.record_tx(
            core,
            run=core.get_run(run.id),
            step=None,
            lineage=run.id,
            seq=2,
            cause="tool_hung",
            underlying=None,
            detail="a Bash call ran 31 min with no CPU for 15 min",
            recommended="stop",
            evidence={"open_tool": {"name": "Bash", "minutes": 31}},
            outcome="asked",
            question_id="q_aaaaaaaaaaaa",
        )
    first = add_hook_run(world, t.id, run.id, hook("prepare", "before_run", "ok", 0))
    clock.tick(5)
    second = add_hook_run(
        world, t.id, run.id, hook("collect-logs", "after_run", "failed", 2, TAIL)
    )
    add_hook_run(world, other.id, None, hook("elsewhere", "before_run", "ok", 0))

    d = (await api.get(f"/api/tasks/{t.id}/health")).json()
    assert d["budget"] == {
        "minutes": {"used": 1.0, "cap": 180.0, "extended": 0.0},
        "tokens": {"used": 1900, "cap": 30_000_000, "extended": 10_000_000},
        "cost_usd": {"used": 0.3, "cap": 60.0, "extended": 0.0},
        "cost_complete": False,
        "cost_note": "cost incomplete: Codex unpriced",
        "extend_percent": 50,
        "cap_question_id": None,  # (3) the extension's answer cleared it
    }
    assert d["top_runs"] == [
        {
            "run_id": run.id,
            "step_kind": None,
            "runtime": "claude",
            "account": "claude-a",
            "tokens": 1500,
            "cost_usd": 0.3,
        },
        {
            "run_id": codex.id,
            "step_kind": None,
            "runtime": "codex",
            "account": "codex-a",
            "tokens": 400,
            "cost_usd": None,
        },
    ]
    assert [(s["seq"], s["cause"], s["outcome"]) for s in d["stalls"]] == [
        (1, "silent", "restarted"),
        (2, "tool_hung", "asked"),
    ]
    s2 = d["stalls"][1]
    assert s2["run_id"] == run.id and s2["lineage"] == run.id
    assert s2["detail"] == "a Bash call ran 31 min with no CPU for 15 min"
    assert s2["recommended"] == "stop" and s2["question_id"] == "q_aaaaaaaaaaaa"
    assert s2["step_id"] is None and s2["underlying"] is None
    assert "evidence" not in s2
    assert [h["id"] for h in d["hook_runs"]] == [first, second]
    h2 = d["hook_runs"][1]
    assert (h2["hook"], h2["phase"], h2["fatal"], h2["outcome"], h2["exit_code"]) == (
        "collect-logs",
        "after_run",
        False,
        "failed",
        2,
    )
    assert h2["output_tail"] == TAIL and h2["duration_ms"] == 1200
    assert h2["run_id"] == run.id and d["hook_runs_total"] == 2


async def test_a_cap_turned_off_reads_none_and_the_waiting_question_is_named(
    api, world, monkeypatch
):
    core = world.core
    monkeypatch.setattr(world.config.settings.budget, "max_task_cost_usd", 0.0)
    t = core.create_task("Capped", "app", body="x")
    q = core.raise_question(
        core.create_run(t.id, "claude", "build", "claude-a", "/w", "sb/t").id,
        "failure",
        {"error_kind": "budget", "actions": ["retry", "stop"]},
    )
    with core.tx():
        core.conn.execute(
            "INSERT INTO task_budgets (task_id, cap_question_id, updated_at)"
            " VALUES (?, ?, ?)",
            (t.id, q.id, core.now()),
        )
    d = (await api.get(f"/api/tasks/{t.id}/health")).json()
    assert d["budget"]["cost_usd"] == {"used": 0.0, "cap": None, "extended": 0.0}
    assert d["budget"]["cap_question_id"] == q.id
    core.cancel_question(q.id)
    d = (await api.get(f"/api/tasks/{t.id}/health")).json()
    assert d["budget"]["cap_question_id"] is None


async def test_hook_runs_are_bounded_to_the_newest(api, world):
    core = world.core
    t = core.create_task("Many hooks", "app", body="x")
    ids = []
    for i in range(55):
        world.clock.tick(1)
        ids.append(add_hook_run(world, t.id, None, hook(f"h{i}", "after_run", "ok", 0)))
    d = (await api.get(f"/api/tasks/{t.id}/health")).json()
    assert d["hook_runs_total"] == 55
    assert [h["id"] for h in d["hook_runs"]] == ids[-50:]  # newest 50, oldest first


# --- (5) the run heartbeat ----------


async def test_the_run_heartbeat_is_cores_and_names_tools_only(api, world):
    core, clock = world.core, world.clock
    t = core.create_task("Heartbeat", "app", body="x")
    run = core.create_run(t.id, "claude", "build", "claude-a", "/w", "sb/t")
    r = (await api.get(f"/api/runs/{run.id}")).json()
    assert r["heartbeat"] is None  # no snapshot, no stall: nothing made up
    t0 = core.now()
    clock.tick(6 * 60)
    t6 = core.now()
    clock.tick(8 * 60)
    with core.tx():
        core.conn.execute(
            "INSERT INTO run_heartbeats (run_id, last_output_at, last_tool_at,"
            " last_git_change_at, git_fingerprint, git_probe, open_tools_json,"
            " recent_tools_json, agent_seconds_since_git, pid, cpu_seconds,"
            " cpu_changed_at, probe_error, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                run.id,
                t6,
                t6,
                t0,
                "f" * 40,
                "ok",
                json.dumps(
                    [
                        {"id": "tu_1", "name": "Bash", "opened_at": t6},
                        {"id": "tu_2", "name": "<b>evil</b>", "opened_at": t6},
                    ]
                ),
                json.dumps([{"tool": "Bash", "summary": SUMMARY}]),
                480.0,
                4242,
                12.5,
                core.now(),
                None,
                core.now(),
            ),
        )
    clock.tick(60)
    r = await api.get(f"/api/runs/{run.id}")
    hb = r.json()["heartbeat"]
    assert hb == {
        "last_output_at": t6,
        "last_tool_at": t6,
        "last_git_change_at": t0,
        "minutes_since_output": 9,
        "minutes_since_tool": 9,
        "minutes_since_git_change": 15,
        "open_tool": {"name": "Bash", "minutes": 9},
        "open_tools": 2,
        "cpu": "advancing",
        "git_probe": "ok",
        "stalls": 0,
        "updated_at": hb["updated_at"],
    }
    assert SUMMARY not in r.text and "<b>" not in r.text and "4242" not in r.text
    clock.tick(10 * 60)  # no CPU change for 11 min
    hb = (await api.get(f"/api/runs/{run.id}")).json()["heartbeat"]
    assert hb["cpu"] == "flat" and hb["open_tool"] == {"name": "Bash", "minutes": 19}
    with core.tx():
        core.conn.execute(
            "UPDATE run_heartbeats SET cpu_seconds = NULL, open_tools_json = '[]'"
            " WHERE run_id = ?",
            (run.id,),
        )
        stalls.record_tx(
            core,
            run=core.get_run(run.id),
            step=None,
            lineage=run.id,
            seq=1,
            cause="silent",
            underlying=None,
            detail="no output",
            recommended="retry",
            evidence={},
            outcome="restarted",
        )
    hb = (await api.get(f"/api/runs/{run.id}")).json()["heartbeat"]
    assert (hb["cpu"], hb["open_tool"], hb["open_tools"], hb["stalls"]) == (
        "unknown",
        None,
        0,
        1,
    )


# M4R final fix P (P5). Ways it can fail, written down before the code:
# 8. A run that ended keeps an open tool call in its last snapshot (nothing
#    closes it), and the minutes count against now: a stopped run reads
#    "running: Bash 1,500 min, CPU advancing". The open tool and the CPU are
#    live facts: only a starting or running run returns them. What the run
#    last did (the minutes since output, tool and change) stays.
async def test_a_finished_runs_heartbeat_has_no_open_tool_and_no_cpu(api, world):
    core, clock = world.core, world.clock
    t = core.create_task("Finished", "app", body="x")
    run = core.create_run(t.id, "claude", "build", "claude-a", "/w", "sb/t")
    opened = core.now()
    with core.tx():
        core.conn.execute(
            "INSERT INTO run_heartbeats (run_id, last_output_at, last_tool_at,"
            " last_git_change_at, git_fingerprint, git_probe, open_tools_json,"
            " recent_tools_json, agent_seconds_since_git, pid, cpu_seconds,"
            " cpu_changed_at, probe_error, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                run.id, opened, opened, opened, "f" * 40, "ok",
                json.dumps([{"id": "tu_1", "name": "Bash", "opened_at": opened}]),
                "[]", 0.0, 4242, 12.5, opened, None, opened,
            ),
        )  # fmt: skip
    clock.tick(60)
    for status in ("starting", "running"):
        core.set_run_status(run.id, status)
        hb = (await api.get(f"/api/runs/{run.id}")).json()["heartbeat"]
        assert hb["open_tool"] == {"name": "Bash", "minutes": 1}, status
        assert (hb["open_tools"], hb["cpu"]) == (1, "advancing"), status
    clock.tick(25 * 60 * 60)  # a day later, the run ended meanwhile
    for status in ("done", "stopped", "failed", "waiting", "idle"):
        core.set_run_status(run.id, status)
        r = await api.get(f"/api/runs/{run.id}")
        hb = r.json()["heartbeat"]
        assert hb["open_tool"] is None, status
        assert (hb["open_tools"], hb["cpu"]) == (0, "unknown"), status
        # what the run last did is still true, counted on Core's clock
        assert hb["minutes_since_output"] == 25 * 60 + 1, status
        assert hb["git_probe"] == "ok" and hb["stalls"] == 0, status
        assert "Bash" not in r.text.split('"heartbeat"')[1], status
    core.set_run_status(run.id, "running")  # a run reopened shows it again
    hb = (await api.get(f"/api/runs/{run.id}")).json()["heartbeat"]
    assert hb["open_tool"] == {"name": "Bash", "minutes": 25 * 60 + 1}


# --- (6) the guard ----------


async def test_the_health_route_needs_the_tailscale_login(api, world):
    t = world.core.create_task("Guarded", "app", body="x")
    r = await api.get(f"/api/tasks/{t.id}/health", headers={"Tailscale-User-Login": ""})
    assert r.status_code == 403


def test_minutes_are_whole_and_never_negative():
    from switchboard.web.health_api import minutes_between

    now = workflow_fixtures.Clock().now
    assert minutes_between(None, now) is None
    assert minutes_between((now - timedelta(seconds=119)).isoformat(), now) == 1
    assert minutes_between((now + timedelta(minutes=3)).isoformat(), now) == 0
    assert minutes_between("not a time", now) is None


# --- (7) the M4S product review: Codex has no tool profile ----------


async def test_a_codex_run_lists_no_claude_tool_profile(api, world):
    from switchboard.runtimes.tool_profiles import READ_ONLY_TOOLS

    async def run_of(mode: str) -> dict:
        r = await api.post(
            "/api/tasks",
            json={"title": mode, "repo": "app", "mode": mode, "start": True},
        )
        assert r.status_code == 201, r.text
        await world.settle()
        task = (await api.get(f"/api/tasks/{r.json()['id']}")).json()
        run_id = task["runs"][0]["id"]
        return (await api.get(f"/api/runs/{run_id}")).json()

    codex = await run_of("review")  # the seeded Reviewer runs on Codex
    assert codex["runtime"] == "codex" and codex["setup"]["runtime"] == "codex"
    assert codex["setup"]["tools"] == []
    claude = await run_of("plan")  # the seeded Planner runs on Claude
    assert claude["runtime"] == "claude"
    assert claude["setup"]["tools"] == list(READ_ONLY_TOOLS)
