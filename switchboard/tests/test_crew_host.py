"""088 T15: the operator's controls over the hosted crew tick: pause, stop
now and resume, from the web, Telegram and the orchestrator.

`test_tick_records_steps_as_events` (plan Task 15) is R3's
`tests/test_crew_host_tick.py::test_tick_launches_and_stops_through_the_shim`
(one `crew.tick` event per stdout line, `step` its first word); it is not
repeated here.

Ways it can fail, written before the code:
1. a paused or stopped host still runs crew's tick;
2. stop now leaves a live loop running, stops it with a code other than
   `off`, re-stops a loop that is already down, or stops nothing but marks
   the host stopped;
3. resume relaunches loops itself (crew's rules decide that, from crew's
   own records);
4. a control leaves no event saying who did it and from where;
5. a worker's text (any wake but the operator's own message) pauses or
   stops the host through the orchestrator;
6. `/crew` with a bad word acts, or `/crew` acts while crew_platform is off;
7. the API acts on an unknown action;
8. the operator's email never reaches crew's policy, so the controls' `fleet`
   line (found by email, contract §3.6) never applies, and doctor is silent.

# 088 T15 fix 1: Stop now and Resume through crew (contract §3.4); a pump
# that launches while the host is down.
9. stop now kills the sessions but never runs crew's own stop, so crew's
   record still reads live and the tick keeps the loop with `no session`;
10. crew's stop runs with a code other than `off`, another person, for a
    loop that was already down, or before the session is stopped (the
    tick's order: `claude stop`, then the record);
11. a failed crew stop (no record, crew exits non-zero, crew cannot run)
    aborts Stop now or leaves the host running, or is not recorded;
12. crew's stop runs with another state dir than Switchboard's
    (`CREW_STATE_DIR`), or Switchboard writes crew's record files itself;
13. resume runs crew or writes anything: crew has no release of a person's
    `off` (`restart_action` holds it), so resume only reopens the tick;
14. a tick already running launches a loop after Stop now or Pause: the
    pump must refuse (`host stopped` / `host paused`), never queue it.
# end 088 T15 fix 1
"""

import json
from datetime import UTC, datetime

from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard import doctor
from switchboard.channels.telegram import HELP
from switchboard.config import CrewLoopSpec, CrewPlatformSettings
from switchboard.core import crew_host, crew_loops
from switchboard.core.crew_platform import CrewPlatformError
from switchboard.crew_loop_cli import policy
from switchboard.jobs import crew_platform_jobs as jobs
from switchboard.orchestrator.agent import WakeContext
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.web.api import api_router
from tests.telegram_fakes import CHAT, make_env
from tests.test_crew_host_tick import Recorder, host  # noqa: F401 (fixture)
from tests.test_crew_loops import h  # noqa: F401 (fixture)
from tests.test_stream import H


def host_events(core):
    return core.events_for("crew_host", "host")


async def test_paused_tick_runs_nothing(host):  # noqa: F811
    plat = Recorder()
    assert crew_host.state(host.core) == "running"
    assert crew_host.pause(host.core, by="operator", via="web") == "paused"
    await jobs.tick(host.core, datetime.now(UTC), host.config, plat)
    assert plat.calls == []
    assert crew_host.resume(host.core, by="operator", via="web") == "running"
    await jobs.tick(host.core, datetime.now(UTC), host.config, plat)
    assert len(plat.calls) == 1
    ev = host_events(host.core)
    assert [(e["action"], e["state"], e["by"], e["via"]) for e in ev] == [
        ("pause", "paused", "operator", "web"),
        ("resume", "running", "operator", "web"),
    ]


async def test_stop_now_stops_each_live_loop_off(h):  # noqa: F811
    a = crew_loops.request_launch(h.core, "mustafa-b1", "go", "claude-a", None)
    b = crew_loops.request_launch(h.core, "mustafa-reviewer1", "go", "claude-b", None)
    await crew_loops.pump(h.manager)
    gone = crew_loops.request_launch(h.core, "mustafa-b2", "go", None, None)
    await crew_loops.pump(h.manager)
    crew_loops.request_stop(h.core, gone, "manual")
    await crew_loops.pump(h.manager)
    runs = {
        r["id"]: r["run_id"]
        for r in h.core.conn.execute("SELECT id, run_id FROM crew_loops")
    }

    crew = CrewStop(h)  # 088 T15 fix 1
    stopped = await crew_host.stop_now(
        h.core, h.manager, by="operator", via="web", platform=crew
    )

    assert sorted(stopped) == ["mustafa-b1", "mustafa-reviewer1"]
    assert crew_host.state(h.core) == "stopped"
    reqs = h.core.conn.execute(
        "SELECT loop_id, code, result FROM crew_loop_requests WHERE verb = 'stop'"
        " ORDER BY id"
    ).fetchall()
    got = [tuple(r) for r in reqs]
    assert got[0] == (gone, "manual", "stopped")  # already down: not re-stopped
    assert sorted(got[1:]) == sorted([(a, "off", "stopped"), (b, "off", "stopped")])
    for loop_id in (a, b):
        assert h.core.get_run(runs[loop_id]).status == "stopped"
    rows = {r["name"]: r["status"] for r in crew_loops.list_rows(h.core)}
    assert set(rows.values()) == {"stopped"}
    [ev] = [e for e in host_events(h.core) if e["kind"] == "crew.host"]
    assert ev["action"] == "stop" and ev["state"] == "stopped"
    assert sorted(ev["loops"]) == ["mustafa-b1", "mustafa-reviewer1"]

    # resume runs the tick again; it launches nothing itself (crew decides)
    before = h.core.conn.execute("SELECT COUNT(*) FROM crew_loop_requests").fetchone()
    assert crew_host.resume(h.core, by="operator", via="web") == "running"
    after = h.core.conn.execute("SELECT COUNT(*) FROM crew_loop_requests").fetchone()
    assert before[0] == after[0]
    assert {r["status"] for r in crew_loops.list_rows(h.core)} == {"stopped"}
    assert len(crew.calls) == 2  # 088 T15 fix 1: resume ran no crew command


# 088 T15 fix 1
class CrewStop:
    """crew.py's `stop` as a fake platform: records each call and, at the
    time of the call, the loop's run status (the session must be gone)."""

    def __init__(self, world, code: int = 0, out: str | None = None) -> None:
        self.h = world
        self.calls: list[tuple[tuple[str, ...], str | None]] = []
        self.code = code
        self.out = out

    async def run(self, *args: str, **kw):
        name = args[1] if len(args) > 1 else ""
        row = self.h.core.conn.execute(
            "SELECT r.status FROM crew_loops l JOIN runs r ON r.id = l.run_id"
            " WHERE l.name = ?",
            (name,),
        ).fetchone()
        self.calls.append((args, row["status"] if row else None))
        if self.out is not None:
            return self.code, self.out, ""
        return self.code, f"stopped · mustafa@MAC {name} (off)\n", ""


async def test_stop_now_records_off_through_crews_own_stop(h):  # noqa: F811
    crew_loops.request_launch(h.core, "b1", "go", "claude-a", None)
    crew_loops.request_launch(h.core, "reviewer1", "go", "claude-b", None)
    await crew_loops.pump(h.manager)
    gone = crew_loops.request_launch(h.core, "b2", "go", None, None)
    await crew_loops.pump(h.manager)
    crew_loops.request_stop(h.core, gone, "manual")
    await crew_loops.pump(h.manager)
    crew = CrewStop(h)

    await crew_host.stop_now(h.core, h.manager, by="operator", via="web", platform=crew)

    # crew's own `stop LOOP --person P --code off`, after the session is gone,
    # once per loop that was live (b2 was already down)
    assert sorted(crew.calls) == [
        (("stop", "b1", "--person", "mustafa", "--code", "off"), "stopped"),
        (("stop", "reviewer1", "--person", "mustafa", "--code", "off"), "stopped"),
    ]
    recorded = [e for e in host_events(h.core) if e["kind"] == "crew.host.recorded"]
    assert sorted((e["loop"], e["exit"], e["line"]) for e in recorded) == [
        ("b1", 0, "stopped · mustafa@MAC b1 (off)"),
        ("reviewer1", 0, "stopped · mustafa@MAC reviewer1 (off)"),
    ]
    assert {(e["by"], e["via"]) for e in recorded} == {("operator", "web")}


async def test_stop_now_survives_a_failed_crew_stop(h):  # noqa: F811
    crew_loops.request_launch(h.core, "b1", "go", "claude-a", None)
    await crew_loops.pump(h.manager)
    crew = CrewStop(h, code=1, out="no record for mustafa@MAC b1\n")
    assert await crew_host.stop_now(
        h.core, h.manager, by="operator", via="web", platform=crew
    ) == ["b1"]
    assert crew_host.state(h.core) == "stopped"
    [rec] = [e for e in host_events(h.core) if e["kind"] == "crew.host.recorded"]
    assert (rec["loop"], rec["exit"], rec["line"]) == (
        "b1", 1, "no record for mustafa@MAC b1"
    )  # fmt: skip

    class Broken:
        async def run(self, *a, **kw):
            raise CrewPlatformError("cannot run /usr/bin/python3: gone", 127)

    crew_host.resume(h.core)
    crew_loops.request_launch(h.core, "b3", "go", "claude-b", None)
    await crew_loops.pump(h.manager)
    assert await crew_host.stop_now(h.core, h.manager, platform=Broken()) == ["b3"]
    assert crew_host.state(h.core) == "stopped"
    last = [e for e in host_events(h.core) if e["kind"] == "crew.host.recorded"][-1]
    assert (last["loop"], last["exit"]) == ("b3", 127)
    assert "cannot run" in last["line"]


def test_stop_now_runs_crew_with_switchboards_state_dir(h):  # noqa: F811
    plat = jobs.build_platform(h.config)
    env = plat._env()
    assert env["CREW_STATE_DIR"] == str(h.config.settings.db_path.parent / "crew")


async def test_pump_refuses_launch_while_host_down(h):  # noqa: F811
    for state in ("stopped", "paused"):
        h.core.set_kv(crew_host.KV, state)
        loop_id = crew_loops.request_launch(h.core, f"b{state}", "go", "claude-a", None)
        await crew_loops.pump(h.manager)
        [req] = h.core.conn.execute(
            "SELECT result FROM crew_loop_requests WHERE loop_id = ?", (loop_id,)
        ).fetchall()
        assert req["result"] == f"host {state}"
        row = h.core.conn.execute(
            "SELECT * FROM crew_loops WHERE id = ?", (loop_id,)
        ).fetchone()
        assert row["status"] == "exited" and row["run_id"] is None
    assert h.fake.started == []
    h.core.set_kv(crew_host.KV, "running")
    loop_id = crew_loops.request_launch(h.core, "b9", "go", "claude-a", None)
    await crew_loops.pump(h.manager)
    [req] = h.core.conn.execute(
        "SELECT result FROM crew_loop_requests WHERE loop_id = ?", (loop_id,)
    ).fetchall()
    assert req["result"] == "started"


# end 088 T15 fix 1


async def _noop(text: str) -> None:
    return None


def _tools(h, text: str, kind: str = "user_message"):  # noqa: F811
    msg = h.core.record_message("user_to_orch", "web", text)
    wake = WakeContext(kind=kind, message_id=msg.id if kind == "user_message" else None)
    return OrchestratorTools(h.manager, _noop, wake=wake)


def _ok(result):
    assert not result.get("is_error"), result
    return json.loads(result["content"][0]["text"])


async def test_orchestrator_tool_refused_outside_user_wake(h):  # noqa: F811
    for kind in ("events", "routine_question"):
        t = _tools(h, "x", kind)
        for tool in (t.crew_host_pause, t.crew_host_stop, t.crew_host_resume):
            got = await tool({})
            assert got.get("is_error") is True, got
    assert crew_host.state(h.core) == "running"
    assert host_events(h.core) == []

    assert _ok(await _tools(h, "pause the loops").crew_host_pause({})) == {
        "state": "paused"
    }
    assert _ok(await _tools(h, "stop the loops").crew_host_stop({})) == {
        "state": "stopped"
    }
    assert _ok(await _tools(h, "go on").crew_host_resume({})) == {"state": "running"}
    ev = host_events(h.core)
    assert [e["action"] for e in ev] == ["pause", "stop", "resume"]
    assert {(e["by"], e["via"]) for e in ev} == {("orchestrator", "chat")}
    audit = [
        json.loads(r["data_json"])["action"]
        for r in h.core.conn.execute(
            "SELECT data_json FROM events WHERE kind = 'operator_ask.acted'"
        )
    ]
    assert audit == ["crew_host_pause", "crew_host_stop", "crew_host_resume"]


async def _say(env, text, uid=1):
    msg = {"message_id": 5 + uid, "chat": {"id": CHAT, "type": "private"},
           "from": {"id": CHAT}, "text": text}  # fmt: skip
    env.api.sent.clear()
    await env.channel.handle_update({"update_id": uid, "message": msg})
    await env.channel.flush()
    [sent] = env.api.sent
    return sent["text"]


async def test_telegram_crew_pause(tmp_path, config):
    env = make_env(tmp_path, config)
    assert (await _say(env, "/crew pause")).startswith("crew_platform is off")
    assert crew_host.state(env.core) == "running"
    assert "/crew pause|stop|resume" in HELP

    config.settings.crew_platform = CrewPlatformSettings(
        enabled=True, repo="app", person="Mustafa"
    )
    assert (await _say(env, "/crew pause", 1)).startswith("Crew loops paused")
    assert crew_host.state(env.core) == "paused"
    assert (await _say(env, "/crew bogus", 2)).startswith("Use /crew pause")
    assert (await _say(env, "/crew", 3)).startswith("Use /crew pause")
    assert crew_host.state(env.core) == "paused"
    assert (await _say(env, "/crew stop", 4)).startswith("Crew loops stopped")
    assert crew_host.state(env.core) == "stopped"
    assert (await _say(env, "/crew resume", 5)) == (  # 088 T17
        "Crew tick on. Loops you stopped stay off until you start them on the "
        "Crew desk."
    )
    assert crew_host.state(env.core) == "running"
    ev = host_events(env.core)
    assert [e["action"] for e in ev] == ["pause", "stop", "resume"]
    assert {(e["by"], e["via"]) for e in ev} == {("operator", "telegram")}


def test_api_host_controls(h):  # noqa: F811
    app = FastAPI()
    app.include_router(api_router(h.manager), prefix="/api")
    client = TestClient(app)
    url = "/api/crew-platform/host"
    assert client.post(f"{url}/bogus", headers=H).status_code == 404
    assert crew_host.state(h.core) == "running"
    assert client.post(f"{url}/pause", headers=H).json() == {"state": "paused"}
    assert client.post(f"{url}/stop", headers=H).json() == {"state": "stopped"}
    assert client.post(f"{url}/resume", headers=H).json() == {"state": "running"}
    assert {(e["by"], e["via"]) for e in host_events(h.core)} == {("operator", "web")}
    h.config.settings.crew_platform = CrewPlatformSettings()
    assert client.post(f"{url}/pause", headers=H).status_code == 409


def test_email_reaches_crews_policy_and_doctor_warns(h, monkeypatch):  # noqa: F811
    cp = h.config.settings.crew_platform
    cp.loops = {"builder": CrewLoopSpec(count=1)}
    [entry] = policy(h.config, host="MAC").values()
    assert "email" not in entry["MAC"]
    checks = {c.name: c for c in doctor.crew_platform_checks(h.config)}
    assert checks["crew email"].warn and "fleet" in checks["crew email"].detail

    cp.email = "m@example.invalid"
    got = policy(h.config, host="MAC")["hosts"]["MAC"]
    assert got["email"] == "m@example.invalid" and got["person"] == "mustafa"
    checks = {c.name: c for c in doctor.crew_platform_checks(h.config)}
    assert "crew email" not in checks or not checks["crew email"].warn

    cp.loops = {}
    cp.email = None
    checks = {c.name: c for c in doctor.crew_platform_checks(h.config)}
    assert "crew email" not in checks
