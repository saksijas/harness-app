"""Pair Task 5: the Inbox and Home through the attention gate (noise fixes 5, 6).

Ways it could fail, written down before the code:
1. (fix 5) a delivered task's "PR ready" card stays after the PR merged or
   closed, or a card for a PR that is still open vanishes;
2. (fix 6) "Plan ready" comes back after the operator viewed the task and
   chatted with the run, or a viewed plan hides a NEW plan;
3. two cards for one task on Home (two pending questions of one task);
4. an idle run (run.turn_finished) is a card again instead of a dot on its task
   row; the dot stays after the operator viewed the task;
5. the items of a closed task stay;
6. a Moving row says nothing about its step and cycle, or a cycle off by one;
7. the acknowledge route answers for a task that does not exist.
"""

from datetime import timedelta

from switchboard import attention_store
from switchboard.attention import Event
from switchboard.attention_store import Presence
from tests.e2e.m4_harness import (
    CHANGE,
    Agents,
    World,
    open_run,
    packet,
    to_build,
    write_world_artifact,
)
from tests.e2e.p2_harness import P2World
from tests.e2e.test_m4_corrections import FIXED_QUEUE_PY, P1, P2
from tests.e2e.test_p2_fixup import deliver_original
from tests.e2e.test_plan_docs_pr import idle, plan_task, write_plan

ARTIFACT = "attention_inbox"


def _items(w) -> list[dict]:
    r = w.api("GET", "/api/inbox/items")
    assert r.status_code == 200, r.text
    return r.json()["items"]


def _keys(w) -> list[str]:
    return [i["key"] for i in _items(w)]


def _home(w) -> dict:
    r = w.api("GET", "/api/home")
    assert r.status_code == 200, r.text
    return r.json()


def _task_row(w, tid: str) -> dict:
    rows = w.api("GET", "/api/task-list").json()["rows"]
    [row] = [r for r in rows if r["task"]["id"] == tid]
    return row


def _read_unread_event(w, tid: str, key: str) -> None:
    """The gate's record of a finished turn (what Task 3's hook writes)."""
    ev = Event("run.turn_finished", key, tid, w.clock.now)
    w.call(attention_store.gate, w.core, ev, presence=Presence())


def test_ready_item_drops_when_pr_merged(tmp_path, monkeypatch):  # fix 5
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        f = deliver_original(w, a)
        tid = f["task"]
        w.pr_read(1, headRefOid=f["head"], headRefName=f["branch"])
        w.poll()
        # the positive control: the open PR is a card
        assert f"delivery:{tid}" in _keys(w)
        w.record("open pr", keys=_keys(w))
        w.pr_read(1, state="MERGED", mergedAt="2026-10-05T10:00:00Z")
        w.advance(5)
        w.poll()
        assert f"delivery:{tid}" not in _keys(w), _keys(w)
        assert not [i for i in _home(w)["review"] if i["task_id"] == tid]
        w.record("merged", keys=_keys(w))
        write_world_artifact(w, ARTIFACT, "merge")
    finally:
        w.stop()


def test_plan_ready_clears_on_view_and_stays_cleared(tmp_path, monkeypatch):  # fix 6
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        tid, run_id, tree = plan_task(w, "Plan the export")
        write_plan(tree, "# Export\n\nStep 1.\n")
        idle(w, run_id)
        [item] = [i for i in _items(w) if i["run_id"] == run_id]
        assert item["title"] == "Plan ready"  # the positive control
        w.record("plan ready", titles=[i["title"] for i in _items(w)])
        r = w.api("POST", f"/api/tasks/{tid}/ack")
        assert r.status_code == 200 and r.json()["acknowledged_at"], r.text
        assert not [i for i in _items(w) if i["run_id"] == run_id]
        # the operator chats with the run: it works and goes idle again
        w.clock.advance(timedelta(minutes=5))
        idle(w, run_id)
        assert not [i for i in _items(w) if i["run_id"] == run_id], _keys(w)
        assert not [i for i in _home(w)["review"] if i["run_id"] == run_id]
        # a NEW plan is a new notice
        w.clock.advance(timedelta(minutes=5))
        write_plan(tree, "# Export\n\nStep 1.\nStep 2.\n")
        idle(w, run_id)
        assert [i for i in _items(w) if i["run_id"] == run_id], "new plan hidden"
        w.record("after chat and new plan", titles=[i["title"] for i in _items(w)])
        assert w.api("POST", "/api/tasks/t_nope/ack").status_code == 404
        write_world_artifact(w, ARTIFACT, "plan ready")
    finally:
        w.stop()


def test_unread_shows_as_dot_not_card(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        r = w.api("POST", "/api/tasks", json={
            "title": "Manual", "repo": "app", "mode": "code", "start": True,
        })  # fmt: skip
        tid = r.json()["id"]
        run = w.wait(
            lambda: next(iter(w.api("GET", f"/api/tasks/{tid}").json()["runs"]), None),
            "the manual run",
        )
        w.call(w.manager.turn_finished, run["id"], "done")
        w.settle()
        w.wait(
            lambda: w.api("GET", f"/api/runs/{run['id']}").json()["status"] == "idle",
            "the run idle",
        )
        _read_unread_event(w, tid, f"turn:{run['id']}")
        home = _home(w)
        assert home["needs_you"] == [] and home["review"] == []
        assert _items(w) == []
        assert _task_row(w, tid)["unread"] is True
        assert [t["unread"] for t in home["moving"]] == [True]
        w.record("dot", cards=len(_items(w)), unread=True)
        assert w.api("POST", f"/api/tasks/{tid}/ack").status_code == 200
        assert _task_row(w, tid)["unread"] is False
        assert [t["unread"] for t in _home(w)["moving"]] == [False]
        w.record("viewed", unread=False)
        write_world_artifact(w, ARTIFACT, "unread")
    finally:
        w.stop()


def test_one_item_per_task_on_home(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        r = w.api("POST", "/api/tasks", json={
            "title": "Asker", "repo": "app", "mode": "code", "start": True,
        })  # fmt: skip
        tid = r.json()["id"]
        run = w.wait(
            lambda: next(iter(w.api("GET", f"/api/tasks/{tid}").json()["runs"]), None),
            "the run",
        )
        # a second run of the same task, so two questions are pending at once
        second = w.call(
            w.core.create_run,
            tid, run["runtime"], "reviewer", "claude-b", run["worktree"], "other",
        )  # fmt: skip
        w.call(w.core.raise_question, run["id"], "decision", {"question": "A or B?"})
        w.clock.advance(timedelta(seconds=5))
        w.call(w.core.raise_question, second.id, "decision", {"question": "C or D?"})
        assert len([i for i in _items(w) if i["task_id"] == tid]) == 1
        home = _home(w)
        assert len(home["needs_you"]) == 1
        assert home["counts"]["needs_you"] == 1
        assert w.api("GET", "/api/overview").json()["needs_you"] == 1
        w.record("two questions", cards=len(home["needs_you"]))
        write_world_artifact(w, ARTIFACT, "one per task")
    finally:
        w.stop()


def test_closed_task_items_drop(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        r = w.api("POST", "/api/tasks", json={
            "title": "Doomed", "repo": "app", "mode": "code", "start": True,
        })  # fmt: skip
        tid = r.json()["id"]
        run = w.wait(
            lambda: next(iter(w.api("GET", f"/api/tasks/{tid}").json()["runs"]), None),
            "the run",
        )
        w.call(w.core.raise_question, run["id"], "decision", {"question": "A or B?"})
        assert [i["task_id"] for i in _items(w)] == [tid]  # the control
        # the item of a closed task is gone, though its question is still pending
        w.call(
            w.core.conn.execute,
            "UPDATE tasks SET status = 'cancelled' WHERE id = ?",
            (tid,),
        )
        assert _items(w) == []
        w.record("closed", cards=0)
        write_world_artifact(w, ARTIFACT, "closed")
    finally:
        w.stop()


def test_moving_row_shows_step_and_cycle(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        seen: set[str] = set()
        _, brun = to_build(w, a, seen)
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(brun)
        _, r1run = open_run(w, "review", seen)
        a.review(r1run, verdict="corrections_required", packets=[P1, P2])
        a.finish(r1run)
        _, crun = open_run(w, "build", seen)
        row = _moving(w)
        assert (row["step"], row["cycle"]) == ("Build", 1)
        w.record("first cycle", at_step=row["step"], cycle=row["cycle"])
        a.build(crun, files={"core/queue.py": FIXED_QUEUE_PY}, message="fix",
                addressed=[
                    {"packet_id": p, "status": "fixed", "note": "ok"}
                    for p in _refs(w)
                ])  # fmt: skip
        a.finish(crun)
        _, r2run = open_run(w, "review", seen)
        row = _moving(w)
        assert (row["step"], row["cycle"]) == ("Review", 1)
        resolved = [
            {"packet_id": p, "status": "resolved", "note": ""} for p in _refs(w)
        ]
        a.review(
            r2run,
            verdict="corrections_required",
            packets=[packet("p1", "core/queue.py", (3, 4), "Still wrong.")],
            resolved=resolved,
        )
        a.finish(r2run)
        _, c2run = open_run(w, "build", seen)
        row = _moving(w)
        assert (row["step"], row["cycle"]) == ("Build", 2), row
        assert isinstance(row["age_seconds"], int) and row["age_seconds"] >= 0
        w.record("second cycle", at_step=row["step"], cycle=row["cycle"])
        assert c2run
        write_world_artifact(w, ARTIFACT, "cycle")
    finally:
        w.stop()


def _refs(w) -> list[str]:
    """The first verdict's two packets (the ones a re-review resolves)."""
    from switchboard.workflow import records

    cands = w.call(records.candidates_of, w.core, w.wf_id)
    vd = w.call(records.verdicts_of, w.core, cands[0].id)[0]
    return [f"{vd.id}/p1", f"{vd.id}/p2"]


def _moving(w) -> dict:
    moving = _home(w)["moving"]
    assert len(moving) == 1, moving
    return moving[0]
