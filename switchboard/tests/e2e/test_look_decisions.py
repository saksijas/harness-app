"""Pair Task 24: Chat's Decisions tab (`GET /api/decisions`).

What the orchestrator did on its own, newest first: the tasks it created
(`task.created` with origin "orchestrator") and the questions it handed to
the operator (`question.escalated`). Rows are built from the events that
already exist; there is no new table.

Ways it could fail, written down before the code:
1. an orchestrator-made task missing (a delivery it admitted wrote origin
   "workflow" and so was never listed), or a dashboard-made one listed;
2. an escalation shown that was not relayed (a routine question the
   orchestrator answered itself is not a decision for the operator);
3. a note rendered as markup (tags left in the text);
4. a link to the wrong task (an escalation links to its question's task);
5. a page that drops or repeats rows (`before` / `next_before`).
"""

from tests.e2e.legacy_wakes import LEGACY_WAKES  # 057
from tests.e2e.m4_harness import asked
from tests.e2e.m4s_harness import M4SWorld

ARTIFACT = "look_decisions"
Q_ESCALATE = "may I rename the public queue_status function?"
Q_ANSWER = "which command runs the e2e tests?"
HOSTILE = "Core cannot run <img src=x onerror=alert(1)> pnpm here\nsecond line"


def decisions(w: M4SWorld, query: str = "") -> dict:
    r = w.api("GET", f"/api/decisions{query}")
    assert r.status_code == 200, r.text
    return r.json()


def test_lists_created_tasks_and_escalations(tmp_path, monkeypatch):
    w = M4SWorld(tmp_path, monkeypatch)
    # 057: legacy wakes; 031 Task 14: deliver composes
    w.edit_settings(compose={"enabled": True, **LEGACY_WAKES})
    w.start()
    try:
        w.brain_script["routine"] = {
            Q_ESCALATE: ("escalate", HOSTILE),
            Q_ANSWER: ("answer", "uv run pytest tests/e2e -q"),
        }
        # the orchestrator opens a composed task (031 Task 14: a delivery
        # before; the user's wake starts it)
        w.chat("deliver: Add a login button")
        delivery = w.wait(
            lambda: next(
                (
                    t
                    for t in w.api("GET", "/api/tasks").json()
                    if t["workflow"] == "composed"
                ),
                None,
            ),
            "the composed task",
        )
        # a manual task the dashboard made: the positive control, never listed
        mine, run = w.start_task("My own task")
        # a plain draft the orchestrator makes in a user wake
        made = w.call(
            w.brain.call_in_wake,
            "user_message",
            "create_task",
            {"title": "Tidy the README", "repo": "app"},
        )
        assert not made.get("is_error"), made
        draft = made["content"][0]["text"]
        # one routine question the orchestrator answers, one it hands over
        _, answered = asked(w, run["id"], "routine", {"question": Q_ANSWER})
        w.wait(
            lambda: w.call(w.core.get_question, answered).status == "answered",
            "answered",
        )
        _, handed = asked(w, run["id"], "routine", {"question": Q_ESCALATE})
        w.wait(
            lambda: w.call(w.core.get_question, handed).body.get("escalated"),
            "handed over",
        )

        out = decisions(w)
        rows = out["rows"]
        assert [r["kind"] for r in rows] == [
            "escalation",
            "task_created",
            "task_created",
        ], rows
        esc, tidy, deliver = rows
        assert esc["href"] == f"/tasks/{mine['id']}", esc  # 4: its question's task
        assert esc["task_id"] == mine["id"] and esc["title"] == "My own task"
        assert esc["text"] == "Escalated: Core cannot run pnpm here", (
            esc
        )  # 3: cleaned, one line
        assert "<" not in esc["text"] and "alert" not in esc["text"].replace(
            "alert(1)", ""
        )
        assert (
            tidy["text"] == "Created a task: Tidy the README"
            and tidy["task_id"] in draft
        )
        assert deliver["text"] == "Created a delivery: Add a login button"  # 1
        assert (
            deliver["task_id"] == delivery["id"]
            and deliver["href"] == f"/tasks/{delivery['id']}"
        )
        listed = {r["task_id"] for r in rows if r["kind"] == "task_created"}
        assert mine["id"] not in listed  # 1: origin dashboard
        assert len([r for r in rows if r["kind"] == "escalation"]) == 1  # 2
        assert out["next_before"] is None

        # 5. paging: newest first, no gaps, no repeats
        seen: list[str] = []
        before = ""
        for _ in range(5):
            page = decisions(w, f"?limit=1{before}")
            seen += [r["id"] for r in page["rows"]]
            if page["next_before"] is None:
                break
            before = f"&before={page['next_before']}"
        assert seen == [r["id"] for r in rows], seen
        w.record(
            "decisions",
            rows=[[r["kind"], r["text"]] for r in rows],
            escalation_links_to_its_task=esc["href"] == f"/tasks/{mine['id']}",
            dashboard_task_listed=mine["id"] in listed,
            answered_question_listed=False,
        )
        w.write_artifact(ARTIFACT)
    finally:
        w.stop()
