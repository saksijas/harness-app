"""031 Task 9: a restart resumes composed tasks from their notebooks and
Core's run state (`compose/recover.py`; B-R18, F16, B-R29, Review Focus 5).

Failure modes, written down before the code:
1. a wait lost or re-dated at restart;
2. a resume wake for a task that is waiting, asking, paused or finished;
3. two wakes for one task;
4. the operator notified;
5. a resumed session;
6. the orchestrator respawning agents;
7. a vanished run's agent left `running` forever;
8. a paused task's agents resumed;
9. a met or expired wait never fired;
10. an agent whose turn ended just before the daemon stopped (its run idle,
    its row still running) left busy forever, or set idle while its task is
    paused (correction vd_de9f6dc6fbac/p1).

`test_restart_keeps_waits_and_resumes_once` writes
`compose_restart.e2e.json`.
"""

from datetime import datetime, timedelta

import pytest

from switchboard.compose import records
from switchboard.orchestrator.agent import SESSION_KEY
from switchboard.workflow import control
from tests.e2e.compose_harness import (
    ComposeWorld,
    Rule,
    arm,
    fail_next_asks,
    four_tasks,
    kinds,
    restart,
    resume_wakes,
    runs_resumed,
    settle_orchestrator,
    task_with_n_agents,
    task_with_two_agents,
    wakes_since,
)

TASK_WAKE = "task_event"
RECOVERED = "compose.recovered"


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    # the Task 8 fixture's capacity: every scenario's agents run
    world.config_capacity(
        max_concurrent_runs=16,
        accounts={
            "claude": [("claude-a", 8), ("claude-b", 8)],
            "codex": [("codex-a", 4)],
        },
    )
    world.start()
    yield world
    world.stop()


@pytest.fixture
def a(w):
    return w.agents


def recovered(w: ComposeWorld) -> dict[str, dict]:
    """Each task's latest `compose.recovered` event: its action and the
    agents it stopped."""
    got = {}
    for e in w.events(kind=RECOVERED):
        got[e["subject_id"]] = {
            "action": e["action"], "stopped_agents": e["stopped_agents"]
        }  # fmt: skip
    return got


def wait_row(w: ComposeWorld, t: str) -> records.Wait | None:
    return w.call(records.armed_wait, w.core, t)


def spawns_since(w: ComposeWorld, since) -> list[dict]:
    return [c for c in w.brain_calls[since.calls :] if c["tool"] == "spawn_agent"]


def core_lines(w: ComposeWorld, t: str) -> list[str]:
    rows = w.rows(
        "SELECT text FROM notebook_entries WHERE task_id = ? AND author = 'core'"
        " ORDER BY seq",
        t,
    )
    return [r["text"] for r in rows]


def write(w: ComposeWorld, sql: str, *args) -> None:
    """A row written as if while the daemon was down (no callback runs)."""

    def go() -> None:
        with w.core.tx():
            w.core.conn.execute(sql, args)

    w.call(go)


# --- Review Focus 5 ------------------------------------------------------------------


def test_restart_keeps_waits_and_resumes_once(w, a):
    four = four_tasks(w, a)
    before = wait_row(w, four.waiting)
    assert before is not None and before.armed_by == "orchestrator"
    assert wait_row(w, four.idle_task) is None
    texts_before = w.telegram_texts()
    session_before = w.call(w.core.get_kv, SESSION_KEY)
    # the resume wake acts as a real orchestrator would: its end of turn
    # arms Core's wait, so it raises no idle question of its own
    spawn = {"task": four.idle_task, "brief": "build it", "runtime": "claude",
             "capability": "build"}  # fmt: skip
    w.compose_script.append(
        Rule(
            lambda v: (
                v.kind == TASK_WAKE
                and four.idle_task in v.task_ids
                and "compose.resume" in v.text.split("\n", 1)[0]
            ),
            [("spawn_agent", spawn)],
        )
    )
    since = restart(w)
    assert resume_wakes(w, since) == [four.idle_task]
    for t in (four.waiting, four.asking, four.finished):
        assert wakes_since(w, since, t) == [], t
    after = wait_row(w, four.waiting)
    assert after is not None and after == before  # the same row, deadline kept
    assert w.telegram_texts() == texts_before  # recovery tells the operator nothing
    resumed = [x for x in w.brain_wakes()[since.wakes :] if x["reason"]]
    assert [x["reason"] for x in resumed] == ["compose.resume"]
    wake = resumed[0]
    assert wake["task_ids"] == [four.idle_task]
    assert "Resume task" in wake["prompt"] and wake["fresh_session"]
    assert w.brain_open_calls()[-1] is None
    assert w.call(w.core.get_kv, SESSION_KEY) == session_before
    spawned = spawns_since(w, since)
    assert len(spawned) == 1 and not spawned[0]["is_error"], spawned
    assert w.call(records.armed_wait, w.core, four.idle_task).armed_by == "core"
    # the agent of the waiting task: re-attached by Core, still at work
    assert w.agent(four.agent).state == "running"
    assert w.agent(four.agent).run_id in runs_resumed(w, since)
    actions = recovered(w)
    assert actions == {
        four.waiting: {"action": "kept_wait", "stopped_agents": []},
        four.idle_task: {"action": "resume", "stopped_agents": []},
        four.asking: {"action": "asked", "stopped_agents": []},
    }
    assert (
        w.rows("SELECT id FROM attention_items WHERE event_kind = ?", RECOVERED) == []
    )
    names = {"waiting": four.waiting, "idle_task": four.idle_task,
             "asking": four.asking, "finished": four.finished}  # fmt: skip
    w.record(
        "1 the restart: one resume wake, the wait kept, nothing said",
        tasks=names,
        recovered={n: actions.get(t) for n, t in names.items()},
        resume_wakes=resume_wakes(w, since),
        wait_before={"until": before.until, "deadline": before.deadline,
                     "armed_by": before.armed_by},
        wait_after_is_the_same_row=after == before,
        telegram_texts_unchanged=w.telegram_texts() == texts_before,
        resume_prompt_head=wake["prompt"].split("\n", 1)[0],
        fresh_session=wake["fresh_session"],
        opened_with=w.brain_open_calls()[-1],
        resume_calls=[c["tool"] for c in w.brain_calls[since.calls :]],
    )  # fmt: skip
    # the kept deadline still holds: a tick past it times the wait out (the
    # agent keeps talking, so the heartbeat never takes it for stalled)
    left = (datetime.fromisoformat(before.deadline) - w.clock.now).total_seconds()
    run = w.call(w.core.get_run, w.agent(four.agent).run_id)
    while left >= 0:
        a.say(run, "still building")
        w.tick(seconds=min(600, left + 1))
        left -= 600
    settle_orchestrator(w)
    assert w.agent(four.agent).state == "running"
    assert kinds(w, four.waiting)[-1] == "compose.wait_timeout"
    assert resume_wakes(w, since) == [four.idle_task]
    w.record(
        "2 a tick past the kept deadline",
        waiting_wakes=wakes_since(w, since, four.waiting),
    )
    w.write_artifact("compose_restart")


# --- agents --------------------------------------------------------------------------


def test_agents_reattached_by_core_not_the_orchestrator(w, a):
    t, (agent,) = task_with_n_agents(w, 1)  # mid-turn
    run_id = w.agent(agent).run_id
    since = restart(w)
    assert runs_resumed(w, since) == [run_id]
    restarted = [p for p in w.prompt_log[since.prompts :] if p["run_id"] == run_id]
    assert restarted[0]["prompt"] == w.manager.RESTART_PROMPT
    assert w.agent(agent).state == "running" and w.agent(agent).run_id == run_id
    assert spawns_since(w, since) == []
    assert len(w.call(records.agents, w.core, t)) == 1


def test_agent_whose_run_vanished_is_marked_stopped_with_a_line(w, a):
    # its run failed while the daemon was down: Core ends the agent
    t, (agent,) = task_with_n_agents(w, 1)
    write(w, "UPDATE runs SET status = 'failed' WHERE id = ?", w.agent(agent).run_id)
    since = restart(w)
    assert w.agent(agent).state == "stopped"
    line = f"Agent {agent} its run ended while the daemon was down"
    assert line in core_lines(w, t)
    assert w.task(agent)["status"] == "cancelled"
    assert wakes_since(w, since, t) == ["compose.resume"]
    assert recovered(w)[t] == {"action": "resume", "stopped_agents": [agent]}
    # a run RunManager.recover fails for good (its second crash, no session
    # to resume): compose.agent_failed is the task's one wake
    # usage-limit recovery Task 3: revives off, so the second crash is the
    # end (with them on it is revived: test_compose_revive)
    w.config.settings.compose.max_revives = 0
    w.edit_settings(compose={"enabled": True, "max_revives": 0})
    t2, (agent2,) = task_with_n_agents(w, 1)
    run2 = w.agent(agent2).run_id
    w.call(w.manager.failed, run2, "crash", "ClosedResourceError()")
    w.settle()
    assert w.agent(agent2).run_id == run2 and w.agent(agent2).state == "running"
    w.clock.advance(timedelta(minutes=1))
    write(w, "UPDATE runs SET session_id = NULL WHERE id = ?", run2)
    since = restart(w)
    assert w.agent(agent2).state == "stopped"
    assert wakes_since(w, since, t2) == ["compose.agent_failed"]
    assert recovered(w)[t2]["action"] == "woken"
    assert wakes_since(w, since, t) == []  # the first task: woken before, no more


# --- pause ---------------------------------------------------------------------------


def test_paused_task_stays_paused_across_a_restart(w, a):
    t, (a1, a2) = task_with_two_agents(w, a)
    runs = {w.agent(a1).run_id, w.agent(a2).run_id}
    w.chat(f"pause {t}", brain_calls=[("pause_delivery", {"task_id": t})])
    settle_orchestrator(w)
    wf_id = str(w.call(records.get, w.core, t).workflow_id)
    since = restart(w)
    assert runs_resumed(w, since) == []
    assert resume_wakes(w, since) == [] and wakes_since(w, since, t) == []
    record = w.call(control.paused, w.core, wf_id)
    assert record is not None and set(record["interrupted_agents"]) == runs
    held = [e for e in w.events(kind="workflow.held_on_restart")]
    assert [set(e["run_ids"]) for e in held] == [runs]
    assert {w.call(w.core.get_run, r).status for r in runs} == {"idle"}
    assert {w.agent(x).state for x in (a1, a2)} == {"running"}  # left as it was
    assert recovered(w)[t]["action"] == "paused"
    w.chat(f"resume {t}", brain_calls=[("resume_delivery", {"task_id": t})])
    settle_orchestrator(w)
    told = {
        p["run_id"]
        for p in w.prompt_log[since.prompts :]
        if control.RESUME_TEXT in p["prompt"]
    }
    assert told == runs


# --- waits that fired while the daemon was down ------------------------------------


def test_met_and_expired_waits_fire_once_at_boot(w, a):
    met_t, (agent,) = task_with_n_agents(w, 1)
    got = arm(w, met_t, f"agent:{agent}")
    assert not got["is_error"], got
    expired_t, _ = task_with_n_agents(w, 1)
    got = arm(w, expired_t, "all_idle", 60)
    assert not got["is_error"], got
    # the agent's turn ended, and the daemon died before its wait was checked
    write(w, "UPDATE runs SET status = 'idle' WHERE id = ?", w.agent(agent).run_id)
    write(w, "UPDATE compose_agents SET state = 'idle' WHERE agent_id = ?", agent)
    w.clock.advance(timedelta(seconds=120))  # past the 60 s deadline, no tick
    since = restart(w)
    assert wakes_since(w, since, met_t) == ["compose.wait_met"]
    assert wakes_since(w, since, expired_t) == ["compose.wait_timeout"]
    assert resume_wakes(w, since) == []
    fired = {
        t: w.rows(
            "SELECT fired_why FROM compose_waits WHERE task_id = ? AND armed_by ="
            " 'orchestrator'",
            t,
        )
        for t in (met_t, expired_t)
    }
    assert fired == {met_t: [{"fired_why": "met"}],
                     expired_t: [{"fired_why": "timeout"}]}  # fmt: skip
    assert recovered(w)[met_t]["action"] == "wait_met"
    assert recovered(w)[expired_t]["action"] == "wait_timeout"


# correction vd_de9f6dc6fbac/p1: a turn that ended just before the daemon
# stopped (RunManager wrote the run idle; on_idle never ran)
def turn_ended_while_down(w: ComposeWorld, agent: str) -> None:
    write(w, "UPDATE runs SET status = 'idle' WHERE id = ?", w.agent(agent).run_id)
    assert w.agent(agent).state == "running"


def test_an_agent_whose_run_went_idle_while_down_is_idle(w, a):
    by_agent, (a1,) = task_with_n_agents(w, 1)
    got = arm(w, by_agent, f"agent:{a1}")
    assert not got["is_error"], got
    by_all, (a2,) = task_with_n_agents(w, 1)
    got = arm(w, by_all, "all_idle")
    assert not got["is_error"], got
    unarmed, (a3,) = task_with_n_agents(w, 1)
    for agent in (a1, a2, a3):
        turn_ended_while_down(w, agent)
    since = restart(w)
    assert {x: w.agent(x).state for x in (a1, a2, a3)} == dict.fromkeys(
        (a1, a2, a3), "idle"
    )
    assert runs_resumed(w, since) == []  # an idle run starts no turn
    assert wakes_since(w, since, by_agent) == ["compose.wait_met"]
    assert wakes_since(w, since, by_all) == ["compose.wait_met"]
    assert wakes_since(w, since, unarmed) == ["compose.resume"]
    assert resume_wakes(w, since) == [unarmed]
    assert recovered(w)[by_agent]["action"] == "wait_met"
    assert recovered(w)[by_all]["action"] == "wait_met"
    assert recovered(w)[unarmed] == {"action": "resume", "stopped_agents": []}


def test_a_paused_agent_whose_run_went_idle_while_down_stays_running(w, a):
    t, (agent,) = task_with_n_agents(w, 1)
    run_id = w.agent(agent).run_id
    got = arm(w, t, f"agent:{agent}")
    assert not got["is_error"], got
    w.chat(f"pause {t}", brain_calls=[("pause_delivery", {"task_id": t})])
    settle_orchestrator(w)
    turn_ended_while_down(w, agent)
    since = restart(w)
    # the pause holds it: left running, its wait not met, nothing woken
    assert w.agent(agent).state == "running"
    assert w.call(records.armed_wait, w.core, t) is not None
    assert runs_resumed(w, since) == [] and wakes_since(w, since, t) == []
    assert recovered(w)[t]["action"] == "paused"
    wf_id = str(w.call(records.get, w.core, t).workflow_id)
    assert w.call(control.paused, w.core, wf_id)["interrupted_agents"] == [run_id]
    w.chat(f"resume {t}", brain_calls=[("resume_delivery", {"task_id": t})])
    settle_orchestrator(w)
    told = [
        p["run_id"]
        for p in w.prompt_log[since.prompts :]
        if control.RESUME_TEXT in p["prompt"]
    ]
    assert told == [run_id]  # resume_delivery reaches it
    assert w.agent(agent).state == "running"
    assert w.call(w.core.get_run, run_id).status == "running"


# end correction vd_de9f6dc6fbac/p1


def test_a_wake_cut_by_the_restart_resumes_once(w, a):
    t, (agent,) = task_with_n_agents(w, 1)
    got = arm(w, t, f"agent:{agent}")
    assert not got["is_error"], got
    orch = w.app.state.orchestrator
    fail_next_asks(w, 3)  # the wait_met wake cannot run: kept in memory
    a.idle(agent, "done")
    settle_orchestrator(w)
    assert [e.reason for e in w.call(lambda: orch._kept)] == ["compose.wait_met"]
    since = restart(w)
    assert wakes_since(w, since, t) == ["compose.resume"]
    reasons = [x["reason"] for x in w.brain_wakes()[since.wakes :] if x["reason"]]
    assert reasons == ["compose.resume"]  # the kept wait_met is not replayed
    assert recovered(w)[t]["action"] == "resume"
