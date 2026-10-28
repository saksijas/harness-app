"""repolish Task 14: the one Inbox on the server (spec §12.2, R6, R7).

Ways it can fail, written before the test:
1. a permission question listed as both approval and question;
2. a failed run listed twice (from the run and from its failure question);
3. a snooze that survives new activity or ends early;
4. an unanswered question that can be cleared;
5. a malformed or unknown key that writes an event;
6. a snooze in the past accepted, or one a year ahead kept;
7. one broken row breaking the list;
8. a title that carries a question body, a command or a path;
9. (fix round 1) a routine question the orchestrator still owns listed for
   the operator, or a clear that hides the same key's later activity.
10. (final fix A-I1) the badge differs from the Needs you section, or the
    badge's count reads every task, every run's whole event history, the
    deliveries or the stack reviews on each overview poll.
"""

import asyncio
import json
import os
from datetime import timedelta

from switchboard import inbox  # repolish final fix (A-I1)
from switchboard.core.service import Core  # repolish final fix (A-I1)
from switchboard.workflow.routine import escalate_routine
from tests.e2e.m4_harness import ARTIFACTS
from tests.e2e.rp_harness import RPWorld

SECRETISH = "rm -rf /Users/me/project"
ACCOUNTS = (*(f"claude-{c}" for c in "abcdefg"), "codex-a")


def _items(w: RPWorld, cleared: bool = False) -> list[dict]:
    flag = "true" if cleared else "false"
    r = w.api("GET", f"/api/inbox/items?cleared={flag}")
    assert r.status_code == 200, r.text
    return r.json()["items"]


def _kinds(w: RPWorld, cleared: bool = False) -> list[str]:
    return [i["kind"] for i in _items(w, cleared)]


def _row(i: dict) -> list:
    return [
        i["section"],
        i["kind"],
        i["title"],
        i["detail"],
        i["primary"],
        i["href"].split("/")[1],
    ]


# repolish final fix (A-I1)
def _badge_is_needs_you(w: RPWorld) -> int:
    """The overview's badge equals the Needs you section's length."""
    badge = w.api("GET", "/api/overview").json()["needs_you"]
    section = [i for i in _items(w) if i["section"] == "needs_you"]
    assert badge == len(section), (badge, [i["key"] for i in section])
    return badge


def _badge_cost(w: RPWorld, monkeypatch) -> dict[str, int]:
    """What one overview poll reads: no unfiltered task list, no run's whole
    event history, no deliveries and no stack reviews."""
    seen = {"all_tasks": 0, "run_history": 0, "deliveries": 0, "stack": 0}
    list_tasks, events_for = Core.list_tasks, Core.events_for

    def spy_tasks(self, statuses=None):
        if not statuses:
            seen["all_tasks"] += 1
        return list_tasks(self, statuses)

    def spy_events(self, subject_type, subject_id):
        if subject_type == "run":
            seen["run_history"] += 1
        return events_for(self, subject_type, subject_id)

    def count(name, real):
        def spy(core):
            seen[name] += 1
            return real(core)

        return spy

    with monkeypatch.context() as m:
        m.setattr(Core, "list_tasks", spy_tasks)
        m.setattr(Core, "events_for", spy_events)
        m.setattr(inbox, "_delivered", count("deliveries", inbox._delivered))
        m.setattr(inbox, "_stack_reviews", count("stack", inbox._stack_reviews))
        assert w.api("GET", "/api/overview").status_code == 200
    return seen


# end repolish final fix


def _post(w: RPWorld, key: str, action: str, until=None) -> int:
    body = None if until is None else {"until": until.isoformat()}
    return w.api("POST", f"/api/inbox/items/{key}/{action}", json=body).status_code


def test_rp_inbox(tmp_path, monkeypatch):
    # every run below holds a slot and an account (one run per account)
    w = RPWorld(tmp_path, monkeypatch, accounts=ACCOUNTS)
    w.orchestrator_first = False  # orchestrator first: the operator's card
    w.edit_settings(max_concurrent_runs=8)
    w.edit_settings(compose={"enabled": True})  # 031 Task 14: an open composed task
    w.start()
    steps: dict = {}
    try:
        w.deliver_one("Delivered thing")  # a delivered workflow with its PR
        build = w.scripted_build()  # its latest valid rate limit is a rejection
        w.ask(build, "permission", {"tool": "Bash", "input": {"command": SECRETISH}})
        asker = w.manual_run("Ask me")
        w.ask(
            asker,
            "decision",
            {"question": f"Delete {SECRETISH}?", "options": ["yes", "no"]},
        )
        w.fail(w.manual_run("Crash with a question"))  # (2) one stuck item, not two
        w.fail(w.manual_run("Crash alone"), no_question=True)  # failed, no question
        idle = w.manual_run("Finish a turn")
        w.call(w.manager.turn_finished, idle["id"], "done")
        w.settle()
        # (7) a broken row: a pending question whose time is not a time
        broken = w.manual_run("Broken row")
        qid = w.ask(broken, "decision", {"question": "x"})
        w.call(
            lambda: w.core.conn.execute(
                "UPDATE questions SET created_at = 'not a time' WHERE id = ?", (qid,)
            )
        )
        items = _items(w)
        steps["initial"] = [_row(i) for i in items]
        steps["needs_you"] = w.api("GET", "/api/overview").json()["needs_you"]
        # repolish final fix (A-I1): same count, narrow reads
        _badge_is_needs_you(w)
        cost = _badge_cost(w, monkeypatch)
        none = {"all_tasks": 0, "run_history": 0, "deliveries": 0, "stack": 0}
        assert cost == none, cost
        # Pair Task 5: a pause and a finished turn are Unread, a dot not a card
        assert not {"paused", "finished"} & {i["kind"] for i in items}
        # end repolish final fix
        assert all(SECRETISH not in json.dumps(i) for i in items)  # (8)
        assert all("/Users/" not in i["title"] + i["detail"] for i in items)
        keys = {i["kind"]: i["key"] for i in items}
        kinds = [i["kind"] for i in items]
        assert kinds.count("approval") == 1  # (1)
        assert kinds.count("stuck") == 2  # (2) two failed runs, one row each
        stuck = sorted(i["key"].split("_")[0] for i in items if i["kind"] == "stuck")
        assert stuck == ["stuck:q", "stuck:r"], stuck

        # (3) snooze a question: hidden; new activity on its run brings it back
        until = w.clock.now + timedelta(hours=1)
        steps["snooze"] = _post(w, keys["question"], "snooze", until)
        steps["after_snooze"] = _kinds(w)
        steps["needs_you_snoozed"] = w.api("GET", "/api/overview").json()["needs_you"]
        _badge_is_needs_you(w)  # repolish final fix (A-I1)
        w.clock.advance(timedelta(minutes=1))
        w.agents.say(asker, "Still waiting on you.")
        steps["after_activity"] = _kinds(w)
        _badge_is_needs_you(w)  # repolish final fix (A-I1)

        # snooze the delivery: hidden until the scripted clock passes `until`
        _post(w, keys["delivery"], "snooze", until)
        w.clock.advance(timedelta(minutes=58))
        steps["before_expiry"] = _kinds(w)
        w.clock.advance(timedelta(minutes=2))
        steps["after_expiry"] = _kinds(w)

        # (4) clear: allowed for a delivery, refused for a question; restore
        steps["clear_delivery"] = _post(w, keys["delivery"], "clear")
        steps["clear_again"] = _post(w, keys["delivery"], "clear")
        steps["clear_question"] = _post(w, keys["question"], "clear")
        steps["clear_stuck"] = _post(w, keys["stuck"], "clear")
        steps["after_clear"] = _kinds(w)
        steps["cleared_list"] = _kinds(w, cleared=True)
        steps["restore"] = _post(w, keys["delivery"], "restore")
        steps["after_restore"] = _kinds(w)
        steps["cleared_after_restore"] = _kinds(w, cleared=True)

        # (5) (6) bad keys and times write nothing
        before = len(w.events_of_kind("inbox."))
        steps["bad_keys"] = [
            _post(w, "question:q_x'--", "clear"),
            _post(w, "question:q_doesnotexist", "clear"),
            _post(w, keys["question"], "snooze", w.clock.now - timedelta(minutes=1)),
            w.api(
                "POST",
                f"/api/inbox/items/{keys['question']}/snooze",
                json={"until": "2026-10-06T09:00:00"},  # naive: no zone
            ).status_code,
        ]
        assert len(w.events_of_kind("inbox.")) == before, (
            "a refused call wrote an event"
        )
        _post(w, keys["question"], "snooze", w.clock.now + timedelta(days=365))
        steps["clamped_days"] = w.latest_snooze_days(keys["question"])
        steps["inbox_events"] = [e["kind"] for e in w.events_of_kind("inbox.")]

        # Pair Task 5: a finished turn (even a new one) is never a card
        w.clock.advance(timedelta(minutes=1))
        w.agents.say(idle, "One more thing.")
        w.call(w.manager.turn_finished, idle["id"], "done again")
        w.settle()
        steps["finished_after_new_turn"] = "finished" in _kinds(w)

        # fix round 1 (review 1): a routine question is the orchestrator's
        # (held in its wake here) until it is escalated to the operator
        w.__dict__["brain_hold"] = w.call(asyncio.Event)
        routine = w.ask(w.manual_run("Routine ask"), "routine", {"question": "Which?"})

        def routine_row() -> list:
            got = [i for i in _items(w) if i["question_id"] == routine]
            badge = w.api("GET", "/api/overview").json()["needs_you"]
            return [[i["kind"], i["title"], i["primary"]] for i in got] + [badge]

        steps["routine_before_escalation"] = routine_row()
        w.call(escalate_routine, w.manager, routine, "over to you", by="core")
        steps["routine_after_escalation"] = routine_row()
        _badge_is_needs_you(w)  # repolish final fix (A-I1)

        # repolish Task 15 fix round 1 (Ruling C24): a workflow question says
        # what waits (plan gate, stall, over budget); others stay generic. The
        # questions are written straight into an open workflow's table: the
        # list reads them as it reads any pending workflow question. (031
        # Task 14: an open composed task's; Deliver's open build was before.)
        from switchboard.compose import admit

        got = w.call(
            lambda: admit.admit_composed(
                w.core, w.config, title="Open work", repo="app", goal="g",
                started_by="operator", origin="dashboard",
            )
        )  # fmt: skip
        assert got.error is None, got.error
        wf = got.workflow_id
        bodies = {
            "q_wfplan": ("approval", {"gate": "plan", "actions": ["approve"]}),
            "q_wfstall": ("failure", {"error_kind": "stalled", "actions": ["retry"]}),
            "q_wfbudget": ("failure", {"error_kind": "budget", "actions": ["extend"]}),
            "q_wfcycle": ("failure", {"error_kind": "cycle_cap", "actions": ["x"]}),
        }

        def write_question(qid: str, kind: str, body: dict) -> None:
            w.core.conn.execute(
                "INSERT INTO workflow_questions (id, workflow_id, step_id, kind,"
                " body_json, status, created_at) VALUES (?, ?, NULL, ?, ?,"
                " 'pending', ?)",
                (qid, wf, kind, json.dumps(body), w.core.now()),
            )

        def cancel_question(qid: str) -> None:
            w.core.conn.execute(
                "UPDATE workflow_questions SET status = 'cancelled' WHERE id = ?",
                (qid,),
            )

        titles = {}
        for qid, (kind, body) in bodies.items():  # one pending per workflow
            w.call(write_question, qid, kind, body)
            got = [i for i in _items(w) if i["question_id"] == qid]
            titles[qid] = [[i["kind"], i["title"]] for i in got]
            w.call(cancel_question, qid)
        steps["workflow_titles"] = titles
        assert all(len(rows) == 1 for rows in titles.values()), titles
        # the delivery row carries its PR's state (draft / not approved)
        steps["delivery_detail"] = [
            i["detail"] for i in _items(w) if i["kind"] == "delivery"
        ]
        # end repolish Task 15 fix round 1
    finally:
        if (hold := w.__dict__.get("brain_hold")) is not None:
            w.call(hold.set)
        w.stop()
    rendered = json.dumps(steps, indent=2, sort_keys=True) + "\n"
    path = ARTIFACTS / "rp_inbox.e2e.json"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        path.write_text(rendered)
    assert path.read_text() == rendered


# repolish final fix (A-m3): a broken Inbox read never 500s the dashboard's
# main poll; the badge reads 0 and the error is logged.
def test_rp_inbox_error_keeps_overview_up(tmp_path, monkeypatch, caplog):
    w = RPWorld(tmp_path, monkeypatch)
    w.orchestrator_first = False  # orchestrator first: the operator's card
    w.start()
    try:
        w.ask(w.manual_run("Ask me"), "decision", {"question": "x?"})
        assert w.api("GET", "/api/overview").json()["needs_you"] == 1

        def broken(*_a, **_k):
            raise RuntimeError("inbox boom")

        monkeypatch.setattr(inbox, "_all", broken)
        r = w.api("GET", "/api/overview")
        assert r.status_code == 200, r.text
        assert r.json()["needs_you"] == 0
        assert "inbox boom" in caplog.text
    finally:
        w.stop()


# end repolish final fix
