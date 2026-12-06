"""P2e Task 5: Home (`GET /api/home`) and the Tasks list (`GET /api/task-list`
plus its snooze, wake, pin, unpin and top actions), in one world that holds a
task in every section:

- Needs you: a delivery waiting at the plan gate;
- Moving: a draft delivery (and the delivered one whose PR is watched, which
  Home lists under Ready);
- Snoozed: a draft snoozed from the Tasks list;
- Done: a manual task closed by hand, then the delivered task once its PR
  merges (auto-settle).

Ways this could lie, written down before the code:
1. Home's Needs you is rebuilt from tasks instead of `sb/inbox.py`, so its
   count disagrees with the tab badge (`/api/overview.needs_you`), or an inbox
   snooze no longer hides a card;
2. the 5-second cache serves a list from before a snooze, pin or inbox action
   (the cache must end at every new event);
3. a task with an open decision settles to Done or hides in Snoozed forever;
   an inbox snooze moves the task out of Needs you on the Tasks list;
4. a delivered task with an open PR watch is listed as Done, or as Ready
   without its PR row data; after the merge it stays Ready;
5. snooze, pin and top are kept in the browser only (a reload loses them),
   or act on a task id that does not exist (must be a 404);
6. Moving is not in the operator's order: a pinned task is not first, and
   "move to top" does not put a task above the newer ones;
7. capacity is missing from Home, or Home's counts disagree with its lists;
8. (fix round 1) a task that needs you without an Inbox item (a watched
   PR's failing checks) is missing from Home's Needs you;
9. (final fix) a manual task whose run finished its turn is listed twice on
   Home, under Moving and (its "finished its turn" item) under Ready, and
   counted twice.
"""

from datetime import timedelta

from tests.e2e.m4_harness import Agents, World, write_world_artifact
from tests.e2e.p2_harness import (
    P2World,
    deliver_original,  # 031 Task 14
)
from tests.e2e.test_p2_poller import CHECK_FAIL

ARTIFACT = "p2e_home"
FAILED_CHECKS = {"required": [CHECK_FAIL], "all": [CHECK_FAIL]}


def _sections(w) -> dict[str, list[str]]:
    rows = w.api("GET", "/api/task-list").json()["rows"]
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(r["section"], []).append(r["task"]["title"])
    return out


def _home(w) -> dict:
    r = w.api("GET", "/api/home")
    assert r.status_code == 200, r.text
    return r.json()


def _summary(home: dict) -> dict:
    """What Home answers, in words a transcript can hold."""
    return {
        "needs_you": [(i["kind"], i["title"], i["primary"]) for i in home["needs_you"]],
        "moving": [(t["title"], t["stage"]["reason"]) for t in home["moving"]],
        "moving_count": home["counts"]["moving"],
        "ready": [
            (r["task"]["title"], r["pr"]["number"], r["pr"]["state"], r["pr"]["checks"])
            for r in home["ready"]
        ],
        "review": [(i["kind"], i["title"]) for i in home["review"]],
        "capacity": sorted(c["alias"] for c in home["capacity"]),
        "counts": home["counts"],
    }


def test_home_and_task_list(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        # Ready: a delivery to its PR, watched.
        f = deliver_original(w, a)
        delivered = f["task"]
        w.pr_read(1, headRefOid=f["head"], headRefName=f["branch"])
        w.poll()
        # Needs you: a second task waiting on the operator's answer (031 Task
        # 14: a composed task's question; a delivery's plan gate before).
        from switchboard.compose import admit
        from switchboard.compose import questions as compose_questions

        def needs_you() -> str:
            got = admit.admit_composed(
                w.core, w.config, title="Plan the export", repo="app",
                goal="Add a CSV export.", started_by="operator", origin="dashboard",
            )  # fmt: skip
            assert got.error is None and got.task is not None, got.error
            with w.core.tx():
                compose_questions.raise_ask_tx(
                    w.core, got.task.id, question="CSV or XLSX?",
                    options=["CSV", "XLSX"],
                )  # fmt: skip
            return got.task.id

        gate_task = w.call(needs_you)
        w.settle()

        def draft(title: str, mode: str = "deliver") -> str:
            r = w.api("POST", "/api/tasks", json={
                "title": title, "repo": "app", "mode": mode, "body": "Do it.",
                "start": False,
            })  # fmt: skip
            assert r.status_code == 201, r.text
            return r.json()["id"]

        moving = draft("Search filters")
        sleepy = draft("Login bug")
        done = draft("Fix the typo", mode="code")
        r = w.api("POST", f"/api/tasks/{done}/close", json={"status": "done"})
        assert r.status_code == 200, r.text

        # Snoozed (fail mode 5: on the server, until a time).
        until = (w.clock.now + timedelta(hours=1)).isoformat()
        r = w.api("POST", f"/api/task-list/{sleepy}/snooze", json={"until": until})
        assert r.status_code == 200, r.text
        assert r.json()["until"] == until
        assert (
            w.api(
                "POST", "/api/task-list/t_nope/snooze", json={"until": until}
            ).status_code
            == 404
        )

        sections = _sections(w)
        assert sections == {
            "needs_you": ["Plan the export"],
            "moving": ["Search filters", "Queue answers 409"],
            "snoozed": ["Login bug"],
            "done": ["Fix the typo"],
        }, sections
        w.record("sections", sections=sections)

        # Home answers the four questions (fail modes 1, 4, 7).
        home = _home(w)
        s = _summary(home)
        # 031 Task 14: the composed task's question (a plan gate's was "A plan
        # is ready for your approval"); H1: a compose ask's fixed title since
        # #121 (was "An agent has a question")
        assert [i[1] for i in s["needs_you"]] == ["The orchestrator has a question"]
        assert home["needs_you"][0]["task_id"] == gate_task
        assert (
            home["counts"]["needs_you"]
            == w.api("GET", "/api/overview").json()["needs_you"]
            == 1
        )
        assert s["moving"] == [("Search filters", "draft")]
        assert s["ready"] == [("Queue answers 409", 1, "watching", "waiting")]
        assert home["ready"][0]["pr"]["url"] == "https://github.com/octo/app/pull/1"
        assert s["capacity"], "no capacity rows"
        assert home["counts"] == {
            "needs_you": 1,
            "moving": 1,
            "ready": 1,
            "snoozed": 1,
            "done": 1,
        }
        w.record("home", **s)

        # Fail mode 2: the cache ends at the next event (an inbox snooze), and
        # fail mode 3: the task keeps its open decision on the Tasks list.
        key = home["needs_you"][0]["key"]
        r = w.api("POST", f"/api/inbox/items/{key}/snooze", json={"until": until})
        assert r.status_code == 200, r.text
        snoozed_home = _home(w)
        assert snoozed_home["needs_you"] == []
        # fix round 2: the snoozed item does not come back as a task row
        assert snoozed_home["needs_you_tasks"] == []
        assert snoozed_home["counts"]["needs_you"] == 0
        assert _sections(w)["needs_you"] == ["Plan the export"]
        r = w.api("POST", f"/api/inbox/items/{key}/restore")
        assert r.status_code == 200, r.text
        assert len(_home(w)["needs_you"]) == 1

        # Wake ends a snooze at once.
        r = w.api("POST", f"/api/task-list/{sleepy}/wake")
        assert r.status_code == 200, r.text
        assert "snoozed" not in _sections(w)

        # Fail mode 6: pin first, then "move to top".
        r = w.api("POST", f"/api/task-list/{delivered}/pin")
        assert r.status_code == 200, r.text
        rows = w.api("GET", "/api/task-list").json()["rows"]
        moving_rows = [r for r in rows if r["section"] == "moving"]
        assert [r["task"]["title"] for r in moving_rows] == [
            "Queue answers 409",
            "Login bug",
            "Search filters",
        ]
        assert moving_rows[0]["pinned"] is True
        assert moving_rows[0]["pr"]["number"] == 1
        w.clock.advance(timedelta(minutes=1))
        r = w.api("POST", f"/api/task-list/{moving}/top")
        assert r.status_code == 200, r.text
        order = _sections(w)["moving"]
        assert order == ["Queue answers 409", "Search filters", "Login bug"], order
        r = w.api("POST", f"/api/task-list/{delivered}/unpin")
        assert r.status_code == 200, r.text
        assert _sections(w)["moving"][0] == "Search filters"
        w.record("order", pinned_then_top=order, after_unpin=_sections(w)["moving"])

        # A manual Done of the delivered task (already closed when its PR
        # opened) settles it; Undo brings it back.
        assert w.api("POST", f"/api/task-list/{delivered}/done").status_code == 200
        assert "Queue answers 409" in _sections(w)["done"]
        assert w.api("POST", f"/api/task-list/{delivered}/undone").status_code == 200
        assert "Queue answers 409" in _sections(w)["moving"]

        # fix round 1: Done on an open task is refused (it is closed through
        # POST /api/tasks/{id}/close); a verb that changes nothing records
        # nothing (no event, so no list refresh and no cache miss).
        r = w.api("POST", f"/api/task-list/{moving}/done")
        assert r.status_code == 409, r.text
        before = w.call(w.core.last_event_id)
        for verb in ("unpin", "wake", "undone"):
            assert w.api("POST", f"/api/task-list/{moving}/{verb}").status_code == 200
        assert w.call(w.core.last_event_id) == before

        # fix round 1 (fail mode 8): the watched PR's checks turn failed. The
        # task needs you with no Inbox item of its own: Home lists it under
        # Needs you, counts it, and its "PR ready" item is not under Ready.
        w.pr_read(1, checks=FAILED_CHECKS)
        w.advance(5)
        w.poll()
        home = _home(w)
        assert [t["title"] for t in home["needs_you_tasks"]] == ["Queue answers 409"]
        assert home["needs_you_tasks"][0]["stage"]["reason"] == "checks_failing"
        assert home["counts"]["needs_you"] == 2
        assert home["ready"] == []
        assert not [i for i in home["review"] if i["task_id"] == delivered]
        w.record(
            "checks failing",
            needs_you_tasks=[t["title"] for t in home["needs_you_tasks"]],
            counts=home["counts"],
        )

        # Fail mode 4: the merge settles the delivery to Done.
        w.pr_read(1, state="MERGED", mergedAt="2026-10-05T10:00:00Z")
        w.advance(5)
        w.poll()
        sections = _sections(w)
        assert sections["done"] == ["Fix the typo", "Queue answers 409"], sections
        home = _home(w)
        assert home["ready"] == []
        assert home["counts"]["done"] == 2
        # fix round 1: a merged delivery's "PR ready" item leaves Ready too
        assert not [i for i in home["review"] if i["task_id"] == delivered]
        w.record("after merge", sections=sections, home=_summary(home))
        write_world_artifact(w, ARTIFACT, "home")
    finally:
        w.stop()


# P2e final fix (fail mode 9)
def test_idle_manual_task_listed_once(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        r = w.api("POST", "/api/tasks", json={
            "title": "Manual", "repo": "app", "mode": "code", "start": True,
        })  # fmt: skip
        assert r.status_code == 201, r.text
        tid = r.json()["id"]
        run = w.wait(
            lambda: next(iter(w.api("GET", f"/api/tasks/{tid}").json()["runs"]), None),
            "the manual run",
        )
        home = _home(w)
        assert [t["id"] for t in home["moving"]] == [tid]
        assert home["counts"]["moving"] == 1
        moving = [t["title"] for t in home["moving"]]
        w.record("running", moving=moving, counts=home["counts"])

        w.call(w.manager.turn_finished, run["id"], "done")
        w.settle()
        w.wait(
            lambda: w.api("GET", f"/api/runs/{run['id']}").json()["status"] == "idle",
            "the run idle",
        )
        home = _home(w)
        # Pair Task 5: the finished turn is a dot on the task, no card; the
        # task stays in Moving (once), flagged unread
        assert home["review"] == [] and home["counts"]["ready"] == 0
        assert [t["id"] for t in home["moving"]] == [tid]
        assert home["counts"]["moving"] == 1
        w.record(
            "idle",
            moving=[t["title"] for t in home["moving"]],
            review=[(i["kind"], i["title"]) for i in home["review"]],
            counts=home["counts"],
        )
        write_world_artifact(w, ARTIFACT, "idle manual")
    finally:
        w.stop()


# end P2e final fix
