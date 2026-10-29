"""workspace Task 7, E2E `take-over` (spec 2026-10-28-workspace-ui §3, §6):
the dashboard takes over a composed task and hands it back, and the
composer's message to an agent's run goes through compose_agents.message.
On the real daemon (ComposeWorld: real orchestrator tools, fake runtimes).
Artifact: `artifacts/workspace-take-over.e2e.json`.

Deliver is gone (031 Task 14): a composed task is the only kind with
something to take over, so the spec's "pause a delivery" is a composed
task's pause here (control.pause, by the operator, via the dashboard).

Failure modes, written before the code (AGENTS.md):
1. Take over does not pause the task, does not interrupt its agents at
   work, or records the pause as the orchestrator's (not the operator's,
   from the dashboard).
2. A take-over named by an agent's own task (the session's worktree) is
   refused, or pauses the agent's task instead of its composed task.
3. The operator's message to an agent's run is not delivered, is labelled
   as the orchestrator's, or skips compose_agents.message (an ended agent
   is still sent to: it must be refused with 409).
4. Hand back does not resume (the interrupted agents are not told to carry
   on, the pause stays), or a second hand back succeeds.
5. Take over while Core is publishing the task succeeds (it must be 409,
   and nothing paused).
6. A manual task offers a take-over, or one is accepted (409 both ways).
7. The control read disagrees with what happened (paused, by, publishing).
"""

import asyncio

from switchboard.compose import agents as compose_agents
from switchboard.compose import publish, records
from switchboard.workflow import control
from tests.e2e.compose_harness import ComposeWorld, task_with_two_agents


def _control(w: ComposeWorld, task_id: str) -> dict:
    r = w.api("GET", f"/api/tasks/{task_id}/control")
    assert r.status_code == 200, r.text
    return r.json()


def test_take_over(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    w.start()
    try:
        t, (a1, a2) = task_with_two_agents(w, w.agents)
        run1 = w.agent(a1).run_id
        wf = w.call(records.get, w.core, t).workflow_id
        before = _control(w, a1)  # 2, 7: an agent's task names its composed task
        assert before == {
            "task_id": t, "can_take_over": True, "paused": False, "by": None,
            "publishing": False,
        }  # fmt: skip
        w.record("1 the control read, by an agent's task", control=before)

        # 5. Core is opening the task's PR: no take-over, nothing paused
        lock = asyncio.Lock()

        async def hold() -> None:
            publish._LOCKS.setdefault(w.core, {})[t] = lock
            await lock.acquire()

        w.call(hold)
        busy = _control(w, t)
        refused = w.api("POST", f"/api/tasks/{t}/take-over")
        w.call(lock.release)
        assert busy["publishing"] is True  # 7
        assert refused.status_code == 409, refused.text
        assert not w.call(control.is_paused, w.core, wf)
        w.record(
            "2 take over while publishing",
            status=refused.status_code, detail=refused.json()["detail"],
            publishing=busy["publishing"],
        )  # fmt: skip

        # 1, 2. take over, named by the agent's own task
        took = w.api("POST", f"/api/tasks/{a1}/take-over")
        assert took.status_code == 200, took.text
        assert took.json() == {"task_id": t, "paused": True, "by": "operator"}
        record = w.call(control.paused, w.core, wf)
        assert (record["by"], record["via"]) == ("operator", "dashboard")
        assert w.interrupted_runs() == {a1, a2}
        after = _control(w, t)
        assert (after["paused"], after["by"]) == (True, "operator")  # 7
        w.record(
            "3 take over",
            response=took.json(),
            pause={"by": record["by"], "via": record["via"]},
            interrupted=sorted(w.interrupted_runs()),
            control=after,
        )

        # 3. the operator drives an agent by hand: compose_agents.message,
        # as the operator's own message
        sent = w.api(
            "POST", f"/api/runs/{run1}/send",
            json={"text": "Use the users table.", "mode": "queue"},
        )  # fmt: skip
        assert sent.status_code == 200, sent.text
        w.settle()
        assert w.sent_texts(a1)[-1] == "Use the users table."
        row = w.rows(
            "SELECT source, body FROM run_transcript WHERE run_id = ? AND kind = 'user'"
            " ORDER BY seq DESC LIMIT 1",
            run1,
        )[0]
        assert row == {"source": "operator", "body": "Use the users table."}
        w.record("4 the operator's message to an agent", transcript=row)

        # 4. hand back: the agents carry on, the pause goes; once
        back = w.api("POST", f"/api/tasks/{t}/hand-back")
        assert back.status_code == 200, back.text
        assert back.json() == {"task_id": t, "paused": False, "by": "operator"}
        assert not w.call(control.is_paused, w.core, wf)
        assert w.sent_texts(a2)[-1] == control.RESUME_TEXT
        assert w.sent_texts(a1)[-1] == control.RESUME_TEXT
        again = w.api("POST", f"/api/tasks/{t}/hand-back")
        assert again.status_code == 409, again.text
        w.record(
            "5 hand back",
            response=back.json(),
            told=[w.sent_texts(a)[-1] == control.RESUME_TEXT for a in (a1, a2)],
            second={"status": again.status_code, "detail": again.json()["detail"]},
        )

        # 3. an ended agent is not sent to
        w.call(compose_agents.stop, w.manager, w.core, a2)
        run2 = w.agent(a2).run_id
        ended = w.api(
            "POST", f"/api/runs/{run2}/send", json={"text": "hello", "mode": "queue"}
        )
        assert ended.status_code == 409, ended.text
        w.record("6 a message to an ended agent", status=ended.status_code)

        # 6. a manual task has nothing to take over
        made = w.api("POST", "/api/tasks", json={"title": "Manual job", "repo": "app"})
        assert made.status_code == 201, made.text
        m = made.json()["id"]
        manual = _control(w, m)
        assert manual == {
            "task_id": None, "can_take_over": False, "paused": False, "by": None,
            "publishing": False,
        }  # fmt: skip
        no = w.api("POST", f"/api/tasks/{m}/take-over")
        no_back = w.api("POST", f"/api/tasks/{m}/hand-back")
        assert (no.status_code, no_back.status_code) == (409, 409)
        missing = w.api("POST", "/api/tasks/t_nope/take-over")
        assert missing.status_code == 404
        w.record(
            "7 a manual task",
            control=manual,
            take_over={"status": no.status_code, "detail": no.json()["detail"]},
            hand_back=no_back.status_code,
            unknown=missing.status_code,
        )
    finally:
        w.stop()
    w.write_artifact("workspace-take-over")


# workspace Task 7 review: the edges. Ways it can fail, written first:
# 8. Take over while Core pushes one of the task's branches (not its PR)
#    succeeds: publishing() must see the push lock too.
# 9. Hand back lifts the orchestrator's own pause (it is the orchestrator's
#    to lift; the operator hands back only what they took).
# 10. Take over or Hand back on a finished task succeeds, or a finished
#     task still offers Take over.


def test_take_over_edges(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    w.start()
    try:
        t, _agents = task_with_two_agents(w, w.agents)
        wf = w.call(records.get, w.core, t).workflow_id
        branch = w.call(records.get, w.core, t).branch

        # 8. Core pushes `<branch>-docs` (one of the task's targets)
        lock = asyncio.Lock()

        async def hold() -> None:
            locks = publish.push_branch._LOCKS.setdefault(w.core, {})
            locks[("app", f"{branch}-docs".casefold())] = lock
            await lock.acquire()

        w.call(hold)
        pushing = _control(w, t)["publishing"]
        refused = w.api("POST", f"/api/tasks/{t}/take-over")
        w.call(lock.release)
        assert pushing is True
        assert refused.status_code == 409, refused.text
        assert not w.call(control.is_paused, w.core, wf)
        w.record(
            "1 take over while Core pushes a branch of the task",
            publishing=pushing, status=refused.status_code,
        )  # fmt: skip

        # 9. the orchestrator's pause is not the operator's to hand back
        w.chat(f"pause {t}", brain_calls=[("pause_delivery", {"task_id": t})])
        assert not w.brain_calls[-1]["is_error"], w.brain_calls[-1]
        theirs = _control(w, t)
        back = w.api("POST", f"/api/tasks/{t}/hand-back")
        assert (theirs["paused"], theirs["by"]) == (True, "orchestrator")
        assert back.status_code == 409, back.text
        assert w.call(control.is_paused, w.core, wf)
        w.chat(f"resume {t}", brain_calls=[("resume_delivery", {"task_id": t})])
        assert not w.call(control.is_paused, w.core, wf)
        w.record(
            "2 hand back of the orchestrator's pause",
            control=theirs,
            hand_back={"status": back.status_code, "detail": back.json()["detail"]},
        )

        # 10. taken over, then the task finishes: nothing to hand back
        took = w.api("POST", f"/api/tasks/{t}/take-over")
        assert took.status_code == 200, took.text

        def finish() -> None:
            with w.core.tx():
                w.core.conn.execute(
                    "UPDATE composed_tasks SET finished_outcome = 'pr'"
                    " WHERE task_id = ?",
                    (t,),
                )

        w.call(finish)
        done = _control(w, t)
        late_back = w.api("POST", f"/api/tasks/{t}/hand-back")
        late_take = w.api("POST", f"/api/tasks/{t}/take-over")
        assert done["can_take_over"] is False
        assert (late_back.status_code, late_take.status_code) == (409, 409)
        assert w.call(control.is_paused, w.core, wf)  # left as it was
        w.record(
            "3 a finished task",
            control=done,
            hand_back={"status": late_back.status_code,
                       "detail": late_back.json()["detail"]},
            take_over={"status": late_take.status_code,
                       "detail": late_take.json()["detail"]},
        )  # fmt: skip
    finally:
        w.stop()
    w.write_artifact("workspace-take-over-edges")
