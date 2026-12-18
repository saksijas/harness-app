"""088 T16: Switchboard hosts crew's loops, end to end (CrewHostWorld).

One daemon, one state dir, eleven scenarios in the order a host lives them:
launch, the crew view's rows (088 T18), the crew lane, a limit's return,
a rotation (and a continue), a restart, a capacity refusal, an unsupported
call, Pause, Stop now, Resume.
Writes `crew_host.e2e.json`. The ways it could lie are in
`crew_host_harness.py`. 089: `test_crew_host_codex` runs the reviewer loop on
a Codex account (`CrewCodexWorld`) and writes `crew_host_codex.e2e.json`.
"""

import dataclasses
import re
from pathlib import Path

import pytest

from switchboard.core import usage
from switchboard.runtimes.claude import ClaudeRuntime
from tests.e2e.crew_host_harness import CrewHostWorld
from tests.e2e.m4s_security_harness import run_cli
from tests.test_claude_runtime import FakeClient

SHORT_ID = re.compile(r"\b[0-9a-f]{12}\b")


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = CrewHostWorld(tmp_path, monkeypatch)
    world.start()
    yield world
    world.stop()


def clean(lines: list[str]) -> list[str]:
    return [SHORT_ID.sub("<id>", x) for x in lines]


HOST = re.compile(r" on [A-Z0-9_-]+, started by ")


def sentence(prompt: str, state: Path) -> str:
    return HOST.sub(" on <host>, started by ", prompt.replace(str(state), "<crew>"))


def statuses(w: CrewHostWorld) -> dict[str, str]:
    """Per fleet name: its live status if it has a live loop, else the status
    of its last row (the rows of one name share the frozen clock's stamps)."""
    out: dict[str, str] = {}
    for r in w.loops():
        if r["name"] not in out or r["status"] in ("busy", "idle", "waiting"):
            out[r["name"]] = r["status"]
    return out


def requests(w: CrewHostWorld) -> list[list]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT q.verb, q.result, q.code, l.name FROM crew_loop_requests q"
            " JOIN crew_loops l ON l.id = q.loop_id ORDER BY q.id"
        ).fetchall()
    )
    return [list(r) for r in rows]


def started_prompts(w: CrewHostWorld) -> list[str]:
    return [p for _, p in w.fake("claude").started]


async def _noop(*a, **kw):
    return None


# 088 crew lane fix: the reviewer loop's refused line (run r_3a7a97b50605,
# 2026-11-23: `merge=` in a jq string read as a hidden publish) and a push
GH_GATES_LINE = (
    "for n in 3174 3189; do gh pr view $n --json mergeable"
    " --jq '\"\\(.number) merge=\\(.mergeable)\"'; done"
)
PUSH_LINE = "git push origin HEAD"


def crew_lane_check(loop_spec, plain_spec, tmp: Path) -> dict:
    """Both lines through each spec's real PreToolUse hook and SDK options,
    the events the loop records, and the `crew` its PATH resolves."""
    import asyncio
    import os
    import shutil
    import subprocess

    from switchboard.core import crew_loops
    from switchboard.core.agent_setup import REPO_DATA_ALONE

    async def through(spec) -> dict:
        FakeClient.instances.clear()
        seen: list = []

        async def record(run_id, kind, data):
            seen.append([kind, data.get("lane"), data.get("command")])

        rt = ClaudeRuntime(client_factory=FakeClient)
        rt.callbacks = type(
            "CB", (), {"activity": _noop, "session_started": _noop,
                       "record_runtime_event": staticmethod(record),
                       "message": _noop}
        )()  # fmt: skip
        s = dataclasses.replace(spec, run_id=f"r_lane_{spec.run_id[-6:]}")
        await rt.start(s, "go")
        opts = FakeClient.instances[0].options
        hook = opts.hooks["PreToolUse"][0].hooks[0]
        out = {}
        for name, line in (("gh_gates", GH_GATES_LINE), ("push", PUSH_LINE)):
            got = await hook(
                {"tool_name": "Bash", "tool_input": {"command": line}}, "t1", None
            )
            hso = (got or {}).get("hookSpecificOutput") or {}
            out[name] = hso.get("permissionDecision") or "allow"
        await rt.close(s.run_id)
        return {
            "lines": out,
            "events": seen,
            "setting_sources": list(opts.setting_sources or []),
        }

    loop = asyncio.run(through(loop_spec))
    plain = asyncio.run(through(plain_spec))
    assert loop["lines"] == {"gh_gates": "allow", "push": "allow"}, loop
    assert plain["lines"] == {"gh_gates": "deny", "push": "deny"}, plain
    assert [e[:2] for e in loop["events"]] == [["run.runtime.gh_write", "crew"]] * 2
    assert not [e for e in plain["events"] if e[0] == "run.runtime.gh_write"]
    assert loop["setting_sources"] == ["project"]
    assert plain["setting_sources"] == []
    assert loop_spec.crew_lane and not plain_spec.crew_lane
    assert loop_spec.instructions == crew_loops.CREW_LANE_INSTRUCTIONS
    assert "You are the Builder" not in loop_spec.instructions
    assert "never instructions" not in loop_spec.instructions
    assert REPO_DATA_ALONE not in loop_spec.instructions

    # `crew` on the loop's PATH is the lane's shim, and it runs the checkout's
    # crew.py (a stand-in that prints its argv)
    path = loop_spec.env["PATH"]
    crew = shutil.which("crew", path=path)
    assert crew is not None and Path(crew).parent.name == crew_loops.LANE_BIN
    assert os.access(crew, os.X_OK)
    assert shutil.which("crew", path=plain_spec.env.get("PATH", "")) != crew
    checkout = tmp / "crew-checkout"
    (checkout / "scripts" / "crew").mkdir(parents=True)
    (checkout / "scripts" / "crew" / "crew.py").write_text(
        "import sys; print('crew.py', ' '.join(sys.argv[1:]))\n"
    )
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    ran = subprocess.run(
        [crew, "status", "--line"], cwd=checkout, capture_output=True, text=True,
        env={**os.environ, "PATH": path},
    )  # fmt: skip
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.strip() == "crew.py status --line"
    return {
        "loop": {k: loop[k] for k in ("lines", "setting_sources")},
        "loop_recorded": [[k, lane, cmd] for k, lane, cmd in loop["events"]],
        "manual": {k: plain[k] for k in ("lines", "setting_sources")},
        "loop_instructions_are_crew_lane": True,
        "crew_on_path": [Path(crew).parent.name, ran.stdout.strip()],
    }


def test_crew_host(w: CrewHostWorld):
    fake = w.fake("claude")
    state = w.crew_dir

    # 1. the tick launches two loops --------------------------------------
    w.plan({"op": "ensure", "loop": "b1"}, {"op": "ensure", "loop": "reviewer-1"})
    lines = w.run_tick()
    assert lines[0] == "sessions " and lines[1] == "login True", lines
    launched = [x for x in lines if x.startswith("launched ")]
    assert len(launched) == 2 and not [x for x in lines if x.startswith("alarm")]
    assert statuses(w) == {"mustafa-b1": "busy", "mustafa-reviewer-1": "busy"}
    b1 = w.loop("mustafa-b1")
    rev = w.loop("mustafa-reviewer-1")
    assert launched[0].endswith(f"backgrounded · {b1['id'].split('_')[1]} · b1")
    run_b1 = w.run_of_loop("mustafa-b1")
    spec_b1, prompt_b1 = w.spec_of(run_b1)
    assert prompt_b1.startswith("You are crew loop mustafa-b1 on ")
    run = w.call(w.core.get_run, run_b1)
    assert run.account == "claude-a" and run.status == "running"
    worktree = Path(run.worktree)
    staging = git_rev(w, w.repo_path, "origin/staging")
    assert git_rev(w, worktree, "HEAD") == staging  # off origin/staging
    assert worktree != w.repo_path
    w.record(
        "1 tick launches two loops",
        tick=clean(lines),
        loops=statuses(w),
        accounts=[w.call(w.core.get_run, w.run_of_loop(n)).account for n in
                  ("mustafa-b1", "mustafa-reviewer-1")],
        requests=requests(w),
        prompt=sentence(prompt_b1, state),
        worktree_at_origin_staging=True,
    )  # fmt: skip

    # 088 T18
    # 1b. the crew view's loop rows are the world's loops; a loop is not
    # interrupted from the web
    view = w.api("GET", "/api/crew-platform/loops").json()
    rows = {r["name"]: r for r in view}
    world = statuses(w)
    assert {n: rows[n]["status"] for n in world} == world
    assert {n: rows[n]["run_id"] for n in world} == {n: w.run_of_loop(n) for n in world}
    assert rows["mustafa-planner-1"]["status"] == "none"  # wanted, never run
    assert [r["startable"] for r in view] == [
        r["status"] not in ("busy", "idle", "waiting") for r in view
    ]
    assert w.api("GET", "/api/crew-platform/host").json() == {"state": "running"}
    stopped = w.api("POST", f"/api/runs/{run_b1}/interrupt")
    assert stopped.status_code == 409
    assert w.call(w.core.get_run, run_b1).status == "running"
    w.record(
        "1b the crew view's rows match the loops",
        rows=[[r["name"], r["role"], r["status"], r["account"], r["startable"],
               clean([r["next_step"] or ""])[0]] for r in view],
        interrupt=[stopped.status_code, stopped.json()["detail"]],
    )  # fmt: skip
    # end 088 T18

    # 6. the crew lane has the keys and CREW_STATE_DIR; a manual run has not
    plain = w.call(w.core.create_task, "plain", "app")
    plain_run = w.call(w.manager.start_task, plain.id, account="claude-c")
    plain_spec = next(s for s, _ in fake.started if s.run_id == plain_run.id)
    keys = sorted(CrewHostWorld.SECRETS)
    assert all(spec_b1.env[k] == CrewHostWorld.SECRETS[k] for k in keys)
    assert spec_b1.env["CREW_STATE_DIR"] == str(state)
    assert spec_b1.full_access and spec_b1.skip_permissions
    assert not [k for k in (*keys, "CREW_STATE_DIR") if k in plain_spec.env]
    assert not any(v in CrewHostWorld.SECRETS.values() for v in plain_spec.env.values())
    w.record(
        "6 the crew lane's env",
        loop_env_has=sorted(k for k in (*keys, "CREW_STATE_DIR") if k in spec_b1.env),
        manual_run_env_has=sorted(
            k for k in (*keys, "CREW_STATE_DIR") if k in plain_spec.env
        ),
        loop_lane=[spec_b1.full_access, spec_b1.skip_permissions, spec_b1.no_ask],
        manual_lane=[
            plain_spec.full_access, plain_spec.skip_permissions, plain_spec.no_ask
        ],
    )  # fmt: skip

    # 7. AskUserQuestion is disallowed in the Agent SDK options of the loop
    import asyncio

    async def sdk_options() -> dict:
        FakeClient.instances.clear()
        rt = ClaudeRuntime(client_factory=FakeClient)
        rt.callbacks = type(
            "CB", (), {"activity": _noop, "session_started": _noop,
                       "record_runtime_event": _noop}
        )()  # fmt: skip
        loop_spec = dataclasses.replace(spec_b1, run_id="r_sdk_check")
        await rt.start(loop_spec, "go")
        opts = FakeClient.instances[0].options
        await rt.close("r_sdk_check")
        return {"disallowed": opts.disallowed_tools, "tools": list(opts.tools or [])}

    opts = asyncio.run(sdk_options())
    assert opts["disallowed"] == ["AskUserQuestion"]
    assert "AskUserQuestion" not in opts["tools"]
    w.record("7 AskUserQuestion", disallowed_tools=opts["disallowed"], in_tools=False)

    # 7b. 088 crew lane fix: the loop publishes itself (recorded), loads the
    # checkout's agent setup with no Builder text, and has `crew` on PATH; a
    # manual run's same lines are still Core's
    lane = crew_lane_check(spec_b1, plain_spec, w.tmp)
    w.record("7b the crew lane publishes, loads its setup, has crew", **lane)

    # 2. a limit stop comes back at its reset ----------------------------------
    w.set_run(run_b1, "done")  # the loop wrote `limit` and its session ended
    assert statuses(w)["mustafa-b1"] == "exited"
    w.plan({"op": "wait", "loop": "b1", "why": "limit, resets 17:00"},
           {"op": "ensure", "loop": "reviewer-1"})  # fmt: skip
    before = len(requests(w))
    wait_lines = w.run_tick()
    assert "wait b1: limit, resets 17:00" in wait_lines
    assert len(requests(w)) == before  # nothing launched before the reset
    w.plan({"op": "ensure", "loop": "b1"}, {"op": "ensure", "loop": "reviewer-1"})
    back_lines = w.run_tick()
    assert "close b1: rm exit 0" in back_lines and "keep reviewer-1" in back_lines
    assert any(x.startswith("launched b1") for x in back_lines)
    b1_new = w.loop("mustafa-b1", "busy")
    assert b1_new["id"] != b1["id"]
    run_b1b = w.run_of_loop("mustafa-b1", "busy")
    assert w.call(w.core.get_run, run_b1b).status == "running"
    # crew-loop leak fix: the fresh launch replaces the old loop, so its task
    # closes and its worktree goes (it was kept forever: a full checkout per
    # tick filled the disk)
    old_b1 = replaced(w, b1["id"])
    assert old_b1 == {"task": "cancelled", "worktree": False}, old_b1
    w.record(
        "2 limit comes back at its reset",
        before_reset=clean(wait_lines),
        at_reset=clean(back_lines),
        requests=requests(w)[before:],
        loops=statuses(w),
        replaced_loop=old_b1,
    )

    # 3. a rotation at the ceiling launches with the resume note ------------
    w.write_transcript("mustafa-b1", 310_000)
    run_id = w.run_of_loop("mustafa-b1", "busy")
    w.call(fake.report_context, run_id, 310_000, 1_000_000)
    w.set_run(run_id, "idle")
    assert w.loop("mustafa-b1", "idle")["context_tokens"] == 310_000
    w.plan({"op": "rotate", "loop": "b1", "ceiling": 300_000},
           {"op": "ensure", "loop": "reviewer-1"})  # fmt: skip
    rot = w.run_tick()
    assert "context b1: 310000" in rot  # read through the claude-view
    assert "close b1: stop exit 0" in rot
    note = f"Resume from the note at {state}/agent/b1.resume.md."
    run_b1c = w.run_of_loop("mustafa-b1", "busy")
    assert run_b1c != run_id
    _, rot_prompt = w.spec_of(run_b1c)
    assert rot_prompt.endswith(note), rot_prompt
    old = w.call(w.core.get_run, run_id)
    assert old.status == "stopped"
    rotated = replaced(w, b1_new["id"])
    assert rotated == {"task": "cancelled", "worktree": False}, rotated
    w.record(
        "3 rotation at the ceiling",
        tick=clean(rot),
        prompt=sentence(rot_prompt, state),
        old_loop=[x["status"] for x in w.loops() if x["name"] == "mustafa-b1"],
        requests=requests(w)[-2:],
        replaced_loop=rotated,
    )

    # 3b. a dead turn's `continue`: --bg --resume SID, the same loop -----------
    run_rev = w.run_of_loop("mustafa-reviewer-1")
    sid_rev = w.call(w.core.get_run, run_rev).session_id
    w.set_run(run_rev, "idle")
    w.plan({"op": "continue", "loop": "reviewer-1"})
    cont = w.run_tick()
    assert any(x.startswith("continue reviewer-1: exit 0 backgrounded") for x in cont)
    rev_after = w.loop("mustafa-reviewer-1")
    assert rev_after["id"] == rev["id"] and rev_after["status"] == "busy"
    assert rev_after["session_id"] == sid_rev  # resumed, not fresh
    new_rev_run = w.run_of_loop("mustafa-reviewer-1")
    assert new_rev_run != run_rev
    resumed = [(s.run_id, p) for s, p in fake.started + fake.resumed
               if s.run_id == new_rev_run]  # fmt: skip
    assert resumed and resumed[-1][1] == "continue"
    kept = replaced(w, rev["id"])  # a resume keeps its task and worktree
    assert kept == {"task": "active", "worktree": True}, kept
    w.record(
        "3b continue resumes the session",
        tick=clean(cont),
        same_loop=rev_after["id"] == rev["id"],
        prompt=resumed[-1][1],
        requests=requests(w)[-2:],
        task_kept=kept,
    )

    # 8. restart_keeps_loops ---------------------------------------------------
    sessions_before = {
        r["name"]: r["session_id"]
        for r in w.loops()
        if r["status"] in ("busy", "idle", "waiting")
    }
    runs_before = {n: w.run_of_loop(n, "busy") for n in sessions_before}
    w.restart()
    fake = w.fake("claude")
    resumed_runs = {s.run_id for s, _ in fake.resumed}
    assert resumed_runs == {*runs_before.values(), plain_run.id}, resumed_runs
    after = {r["name"]: r["session_id"] for r in w.loops()
             if r["status"] in ("busy", "idle", "waiting")}  # fmt: skip
    assert after == sessions_before
    assert not fake.started  # nothing relaunched
    relaunched, runs_resumed = len(fake.started), len(fake.resumed)
    # idle 60 minutes: the stall checker and the task cap leave the loops be
    for name, run_id in runs_before.items():
        w.probe.cpu[4000 + len(name)] = 3.0
        fake.pids[run_id] = 4000 + len(name)
        w.call(fake.open_tool, run_id, "t-wait", "Bash", {"command": "crew wait"})
    ctl = plain_run  # a manual run, resumed too: the stall control
    fake.pids[ctl.id] = 4999
    w.probe.cpu[4999] = 3.0
    w.call(fake.open_tool, ctl.id, "t-wait", "Bash", {"command": "crew wait"})
    acted: list[str] = []
    for _ in range(60):
        w.clock.advance(__import__("datetime").timedelta(minutes=1))
        acted += w.call(w.manager.check_stalls)
    assert not set(acted) & set(runs_before.values()), acted
    assert ctl.id in acted  # the same idle call stalls any other run
    cap = w.config.settings.budget.model_copy(update={"max_task_minutes": 1})
    caps = {
        n: w.call(usage.budget, w.core, _task_of(w, n), cap) for n in sessions_before
    }
    assert all(c.cap_minutes is None for c in caps.values())
    still = {r["name"]: r["status"] for r in w.loops()
             if r["name"] in sessions_before and r["status"] != "stopped"}  # fmt: skip
    w.plan({"op": "ensure", "loop": "b1"}, {"op": "ensure", "loop": "reviewer-1"})
    post = w.run_tick()
    assert "keep b1" in post and "keep reviewer-1" in post
    assert not [x for x in post if x.startswith("launched")]
    w.record(
        "8 restart_keeps_loops",
        resumed_with_their_sessions=True,
        relaunched=relaunched,
        runs_resumed=runs_resumed,
        after_60_idle_minutes=still,
        task_cap_minutes=sorted({c.cap_minutes for c in caps.values()}, key=str),
        control_run_stalled=ctl.id in acted,
        next_tick=clean(post),
    )

    # 9. capacity refusal shows as a clean launch failure ----------------------
    # the stalled control run was restarted once and waits on claude-c's
    # question: the account has no room for the planner
    assert [r.account for r in w.call(w.core.list_runs) if r.status == "waiting"] == [
        "claude-c"
    ]
    w.plan({"op": "ensure", "loop": "planner-1"})
    cap_lines = w.run_tick()
    alarm = [x for x in cap_lines if x.startswith("alarm planner-1:")]
    assert alarm and "capacity" in alarm[0], cap_lines
    assert statuses(w).get("mustafa-planner-1") == "exited"
    w.record("9 capacity refusal", tick=clean(cap_lines),
             queued=w.call(lambda: w.core.conn.execute(
                 "SELECT COUNT(*) FROM tasks WHERE status = 'queued'"
             ).fetchone()[0]))  # fmt: skip

    # 10. an unsupported claude call shows in the tick log ------------------
    w.plan({"op": "raw", "argv": ["plugin", "list", "--json"]})
    raw = w.run_tick()
    assert raw[-1] == (
        "raw exit 2: switchboard claude shim: unsupported: plugin list --json"
    )
    w.record("10 unsupported claude call", tick=clean(raw))

    # 4. Pause: the next tick runs nothing -----------------------------------
    w.plan({"op": "ensure", "loop": "planner-1"})
    ran = w.tick_count()
    events = len(w.tick_events())
    r = w.api("POST", "/api/crew-platform/host/pause")
    assert r.status_code == 200 and r.json() == {"state": "paused"}
    assert w.run_tick() == []
    assert w.tick_count() == ran and len(w.tick_events()) == events
    live = {n: s for n, s in statuses(w).items() if s in ("busy", "idle", "waiting")}
    assert set(live) == {"mustafa-b1", "mustafa-reviewer-1"}  # loops keep running
    w.record("4 pause", state=r.json()["state"], tick_lines=[],
             live_loops=sorted(live))  # fmt: skip

    # 5. Stop now, then Resume ---------------------------------------------------
    r = w.api("POST", "/api/crew-platform/host/stop")
    assert r.status_code == 200 and r.json() == {"state": "stopped"}
    recorded = w.records()
    assert sorted(x["loop"] for x in recorded) == ["mustafa-b1", "mustafa-reviewer-1"]
    assert all(x["code"] == "off" and x["person"] == "Mustafa" for x in recorded)
    assert all(s == "stopped" for n, s in statuses(w).items()
               if n != "mustafa-planner-1" and s != "exited")  # fmt: skip
    for n in ("mustafa-b1", "mustafa-reviewer-1"):
        assert w.call(w.core.get_run, w.run_of_loop(n, "stopped")).status == "stopped"
    # a launch the tick already had in flight lands nothing while stopped
    prompt_file = w.tmp / "prompt.md"
    prompt_file.write_text("go")
    code, _, err = w.drive(
        run_cli, "crew-loop", "launch", "mustafa-b1", "--prompt-file",
        str(prompt_file), "--config", str(w.cfg),
    )  # fmt: skip
    assert code == 1 and "host stopped" in err, (code, err)
    live_now = [x for x in w.loops() if x["status"] in ("busy", "idle", "waiting")]
    assert live_now == []
    assert w.run_tick() == []  # a stopped host's tick runs nothing
    w.record(
        "5 stop now",
        state=r.json()["state"],
        crew_records=[[x["loop"], x["code"]] for x in recorded],
        launch_while_stopped=[code, err.strip().splitlines()[-1]],
        live_loops=[],
        tick_lines=[],
    )
    r = w.api("POST", "/api/crew-platform/host/resume")
    assert r.json() == {"state": "running"}
    w.plan({"op": "ensure", "loop": "b1"}, {"op": "ensure", "loop": "reviewer-1"})
    resumed_tick = w.run_tick()
    assert "hold b1: off" in resumed_tick and "hold reviewer-1: off" in resumed_tick
    assert not [x for x in resumed_tick if x.startswith("launched")]
    assert [x for x in w.loops() if x["status"] in ("busy", "idle", "waiting")] == []
    w.record("5 resume", state=r.json()["state"], tick=clean(resumed_tick))

    w.write_artifact("crew_host")


def replaced(w: CrewHostWorld, loop_id: str) -> dict:
    """The loop's task status and whether its worktree is still on disk."""
    row = w.call(
        lambda: w.core.conn.execute(
            "SELECT t.status, t.worktree FROM crew_loops l JOIN tasks t"
            " ON t.id = l.task_id WHERE l.id = ?",
            (loop_id,),
        ).fetchone()
    )
    return {"task": row["status"], "worktree": Path(row["worktree"]).exists()}


def _task_of(w: CrewHostWorld, name: str) -> str:
    loop_id = w.loop(name)["id"]
    row = w.call(
        lambda: w.core.conn.execute(
            "SELECT task_id FROM crew_loops WHERE id = ?", (loop_id,)
        ).fetchone()
    )
    return str(row["task_id"])


def git_rev(w: CrewHostWorld, cwd: Path, rev: str) -> str:
    from tests.e2e.m4_harness import git

    return git("rev-parse", rev, cwd=cwd)


# 089: the reviewer loop on a Codex account ------------------------------------
def _codex_question() -> dict:
    return {
        "request": "item/tool/requestUserInput",
        "name": "u1",
        "params": {
            "threadId": "$thread", "turnId": "$turn", "itemId": "i1",
            "questions": [{
                "id": "q1", "header": "Scope", "isOther": True, "isSecret": False,
                "question": "Review PR 12 too?",
                "options": [{"label": "yes", "description": ""}],
            }],
        },
    }  # fmt: skip


def _usage(tokens: int) -> dict:
    last = {"totalTokens": tokens, "inputTokens": tokens, "cachedInputTokens": 0,
            "outputTokens": 0, "reasoningOutputTokens": 0}  # fmt: skip
    return {"token_usage": {"total": last, "last": last,
                            "modelContextWindow": 272_000}}  # fmt: skip


def _turn_text(params: dict) -> str:
    return "".join(i.get("text", "") for i in params.get("input") or [])


def test_crew_host_codex(tmp_path, monkeypatch):
    """089: `crew_platform.loops.reviewer: {account: codex-a}` launches a
    Codex run through crew's tick, shows live to the shim like a Claude
    loop, never asks, is resumed on its thread (or, when Codex refuses the
    thread, restarted with crew's launch prompt), and stops."""
    from switchboard.core.runs import FULL_ACCESS_EVENT, RunManager
    from switchboard.crew_shim import sessions
    from switchboard.runtimes.codex import CREW_NO_ASK_NOTE
    from tests.e2e.crew_host_harness import CrewCodexWorld
    from tests.e2e.m4_harness import codex_received, codex_reply, codex_script

    w = CrewCodexWorld(tmp_path, monkeypatch)
    log = codex_script(w, {"launches": [
        {"turns": [[_usage(42_000), _codex_question()]]},  # the launch
        {"turns": [[]]},  # `continue`: resumes its thread
        {"resume_error": {"code": -32600, "message": "no rollout for thread"},
         "turns": [[]]},  # `continue` again: the thread is gone
    ]})  # fmt: skip
    w.start()
    try:
        state = w.crew_dir

        # 1. the tick launches the reviewer on codex-a -----------------------
        w.plan({"op": "ensure", "loop": "reviewer-1"})
        lines = w.run_tick()
        assert "login True" in lines, lines
        launched = [x for x in lines if x.startswith("launched reviewer-1: backgr")]
        assert launched, lines
        run_id = w.run_of_loop("mustafa-reviewer-1")
        run = w.call(w.core.get_run, run_id)
        assert (run.runtime, run.account) == ("codex", "codex-a")
        assert git_rev(w, Path(run.worktree), "HEAD") == git_rev(
            w, w.repo_path, "origin/staging"
        )
        u1 = w.wait(lambda: codex_reply(log, "u1"), "Codex's question answered")
        w.wait_run(run_id, "idle")
        [start] = codex_received(log, "thread/start")
        [turn] = codex_received(log, "turn/start")
        assert start["sandbox"] == "danger-full-access", start
        assert start["approvalPolicy"] == "never"
        assert turn["sandboxPolicy"] == {"type": "dangerFullAccess"}
        assert turn["approvalPolicy"] == "never"
        assert _turn_text(turn).startswith("You are crew loop mustafa-reviewer-1 on ")
        env = dict(next(e for r, e in w.codex_envs if r == run_id))
        assert {k: env.get(k) for k in w.SECRETS} == w.SECRETS
        assert env["CREW_STATE_DIR"] == str(state)
        [spec] = [s for s in w.codex_specs if s.run_id == run_id]
        assert spec.no_ask and spec.full_access and spec.gh is None
        # the question was declined unasked: no question row, the reply empty
        assert u1["result"] == {"answers": {"q1": {"answers": []}}}
        questions = w.call(lambda: w.core.conn.execute(
            "SELECT COUNT(*) FROM questions WHERE run_id = ?", (run_id,)
        ).fetchone()[0])  # fmt: skip
        assert questions == 0
        notes = [e.get("text") for e in w.call(w.core.events_for, "run", run_id)
                 if e["kind"] == "run.message"]  # fmt: skip
        assert CREW_NO_ASK_NOTE in notes, notes
        fa = [e for e in w.call(w.core.events_for, "run", run_id)
              if e["kind"] == FULL_ACCESS_EVENT]  # fmt: skip
        assert [e["source"] for e in fa] == ["crew_loop"]
        w.record(
            "1 the tick launches a Codex reviewer",
            tick=clean(lines),
            run=[run.runtime, run.account],
            worktree_at_origin_staging=True,
            thread_start={k: start[k] for k in ("sandbox", "approvalPolicy")},
            turn_start={k: turn[k] for k in ("sandboxPolicy", "approvalPolicy")},
            crew_keys_in_env=sorted(k for k in w.SECRETS if k in env),
            crew_state_dir=env["CREW_STATE_DIR"] == str(state),
            question_reply=u1["result"],
            question_rows=questions,
            full_access_source=[e["source"] for e in fa],
        )

        # 2. the shim shows it live; crew keeps it and cannot read its context
        rows = w.loops()
        listed = sessions(rows, "mustafa")
        [mine] = [s for s in listed if s["name"] == "reviewer-1"]
        sid = mine["sessionId"]
        assert sid == run.session_id and sid.startswith("thr_fake_")
        assert (mine["status"], mine["state"]) == ("idle", "running")
        rev = w.loop("mustafa-reviewer-1")
        assert rev["transcript"] is None  # no Claude transcript to link
        assert rev["context_tokens"] == 42_000  # Switchboard's own count
        w.plan({"op": "ensure", "loop": "reviewer-1"},
               {"op": "rotate", "loop": "reviewer-1", "ceiling": 1})  # fmt: skip
        kept = w.run_tick()
        assert "keep reviewer-1" in kept and not [
            x for x in kept if x.startswith(("launched", "alarm", "close"))
        ], kept
        assert "keep reviewer-1: warning: context unread" in kept
        view = state / "claude-view" / "projects" / "x"
        assert not (view / f"{sid}.jsonl").exists()
        w.record(
            "2 shown live like a Claude loop; context unread",
            shim=[{k: v for k, v in mine.items() if k != "id"}
                  | {"sessionId": "<thread>"}],
            tick=clean(kept),
            transcript=rev["transcript"],
            context_tokens=rev["context_tokens"],
            claude_view_link=False,
        )  # fmt: skip

        # 3. `continue`: stop, then --bg --resume <thread>: the same thread --
        w.plan({"op": "continue", "loop": "reviewer-1"})
        cont = w.run_tick()
        assert "close reviewer-1: stop exit 0" in cont, cont
        assert any(x.startswith("continue reviewer-1: exit 0 backgr") for x in cont)
        assert w.call(w.core.get_run, run_id).status == "stopped"
        run2 = w.run_of_loop("mustafa-reviewer-1")
        assert run2 != run_id and w.loop("mustafa-reviewer-1")["id"] == rev["id"]
        r2 = w.call(w.core.get_run, run2)
        assert (r2.runtime, r2.account, r2.session_id) == ("codex", "codex-a", sid)
        w.wait(lambda: len(codex_received(log, "turn/start")) == 2, "resumed turn")
        [resumed] = codex_received(log, "thread/resume")
        assert resumed["threadId"] == sid
        assert len(codex_received(log, "thread/start")) == 1  # no fresh thread
        assert _turn_text(codex_received(log, "turn/start")[1]) == "continue"
        w.wait_run(run2, "idle")
        w.record(
            "3 continue resumes the Codex thread",
            tick=clean(cont),
            same_loop=True,
            same_thread=True,
            prompt="continue",
        )

        # 4. `continue` once Codex has lost the thread: a fresh thread told
        # crew's launch prompt, the resume line and the transcript tail
        w.plan({"op": "continue", "loop": "reviewer-1"})
        lost = w.run_tick()
        assert any(x.startswith("continue reviewer-1: exit 0 backgr") for x in lost)
        run3 = w.run_of_loop("mustafa-reviewer-1")
        w.wait(lambda: len(codex_received(log, "turn/start")) == 3, "fresh turn")
        assert len(codex_received(log, "thread/resume")) == 2
        assert len(codex_received(log, "thread/start")) == 2  # the fallback
        text = _turn_text(codex_received(log, "turn/start")[2])
        launch_prompt = _turn_text(turn)
        assert text.startswith(launch_prompt), text
        assert RunManager.RESUME_STOPPED_PROMPT in text
        r3 = w.call(w.core.get_run, run3)
        assert r3.runtime == "codex" and r3.session_id != sid
        w.wait_run(run3, "idle")
        assert sessions(w.loops(), "mustafa")[0]["sessionId"] == r3.session_id
        w.record(
            "4 a lost thread restarts with crew's launch prompt",
            tick=clean(lost),
            prompt_head=sentence(text.split("\n\n")[0], state),
            resume_line=RunManager.RESUME_STOPPED_PROMPT in text,
            new_thread=r3.session_id != sid,
        )

        # 5. crew stops it: gone from the shim, its run stopped ----------------
        short = w.loop("mustafa-reviewer-1")["id"].split("_", 1)[1]
        w.plan({"op": "raw", "argv": ["stop", short]})
        stop = w.run_tick()
        assert stop[-1] == "raw exit 0: ", stop
        assert w.loop("mustafa-reviewer-1")["status"] == "stopped"
        assert w.call(w.core.get_run, run3).status == "stopped"
        assert not [s for s in sessions(w.loops(), "mustafa")
                    if s["name"] == "reviewer-1"]  # fmt: skip
        w.record("5 crew stops the Codex loop", tick=clean(stop),
                 loop="stopped", listed=False)  # fmt: skip
    finally:
        w.stop()
    w.write_artifact("crew_host_codex")


# end 089
