"""091 Task 6: a native task's phase on its card, and four notices (spec
2026-11-25-091 §7.3, §8). Artifact `native_status`.

Failure modes, written before the code (AGENTS.md):
1. a label is wrong at a step (a merged plan or an approved implementation
   PR read as still in review; an unapproved plan read as Building);
2. "Ready to merge" shown while one of two open PRs is not approved, or the
   checks are not green;
3. `needs_you` missing for an open question or a stopped-short session, or
   hiding behind a stale deferral that a delivery already followed;
4. `Fixing` shown for a nudge's turn or an idle session;
5. the phase read makes a gh call (the board must stay a stored-rows read);
6. a composed task gets a native phase, or its card changes;
7. a notice is sent twice (a second pass, a re-record), or not through the
   attention gate, or for a draft PR, or with another text.
"""

import pytest

from switchboard.native import status
from switchboard.web.cards import cards_for
from tests.e2e.native_harness import NativeOrchestratorWorld, NativeWorld


@pytest.fixture
def native_world(tmp_path, monkeypatch):
    w = NativeWorld(tmp_path, monkeypatch)
    yield w
    w.stop()


@pytest.fixture
def orch_world(tmp_path, monkeypatch):
    w = NativeOrchestratorWorld(tmp_path, monkeypatch)
    yield w
    w.stop()


def _phase(w: NativeWorld, task: str):
    return w.call(status.phase, w.core, task)


def _card(w: NativeWorld, task: str) -> str:
    [card] = w.call(cards_for, w.core, w.manager.config, [task], w.clock())
    assert card.why is not None, "a native card carries its phase"
    return card.why.label


def _notices(w: NativeWorld) -> list[str]:
    return [
        r["text"]
        for r in w.rows(
            "SELECT text FROM messages WHERE direction = 'core_to_user'"
            " AND kind = 'notice' ORDER BY rowid"
        )
        if r["text"].split(":")[0] in ("Plan PR opened", "PR opened", "Ready to merge")
        or r["text"].startswith("Plan approved by")
    ]


def test_a_task_walks_every_phase(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("fee")
    title = w.call(w.core.get_task, task).title
    assert _phase(w, task).label == "Designing" and _card(w, task) == "Designing"

    plan = w.plan_pr_out_and_parked(task)
    assert _phase(w, task).label == "Plan in review"
    assert _card(w, task) == "Plan in review"

    w.review(plan, by="okudrenko", state="APPROVED", body="LGTM")
    w.poll()
    assert _phase(w, task).label == "Building"
    w.session_parks(task, on=plan)

    impl = w.impl_pr_out_and_parked(task)
    assert _phase(w, task).label == "In review" and _card(w, task) == "In review"
    assert not _phase(w, task).fixing

    w.review(impl, by="okudrenko", state="CHANGES_REQUESTED", body="Fix x.")
    assert w.poll() == [task]
    p = _phase(w, task)
    assert p.fixing and p.needs_you is None
    assert _card(w, task) == "Fixing"
    w.session_parks(task, on=impl)
    assert not _phase(w, task).fixing

    w.review(impl, by="okudrenko", state="APPROVED", body="ok")
    w.poll()
    assert _phase(w, task).label == "In review", "approved, checks not passed"
    w.ci(impl, passed=["lint"])
    w.poll()
    p = _phase(w, task)
    assert p.label == "Ready to merge" and _card(w, task) == "Ready to merge"
    assert [(x.role, x.state, x.review, x.checks) for x in p.prs][-1] == (
        "implementation",
        "OPEN",
        "APPROVED",
        "passed",
    )
    w.poll()  # a second pass sends nothing new

    w.merge(impl)
    assert w.poll() == [task]  # "merged" wakes the session; it parks: done
    w.session_parks(task)
    assert w.call(w.core.get_task, task).status == "done"
    assert _phase(w, task).label == "Done" and _card(w, task) == "Done"

    notices = _notices(w)
    assert notices == [
        f"Plan PR opened: {plan['url']}",
        f"Plan approved by okudrenko; building: {title}",
        f"PR opened: {impl['url']}",
        f"Ready to merge: {impl['url']}",
    ], notices
    w.record(
        "native status",
        task=task,
        notices=notices,
        final=status.as_dict(_phase(w, task)),
    )
    w.write_artifact("native_status")


def test_an_open_question_and_a_stopped_session_need_you(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("fee")
    w.ask(task, "Which name?")
    p = _phase(w, task)
    assert p.needs_you == "Which name?"
    assert _card(w, task) == "Needs you: Which name?"

    task2 = w.admit("other")
    w.reply(task2, "I looked around.")  # stops without parking: nudged
    w.reply(task2, "Still looking.")  # again: flagged
    assert w.native(task2).stopped_short_at is not None
    assert _phase(w, task2).needs_you == status_stopped()
    assert _card(w, task2).startswith("Needs you: ")


def status_stopped() -> str:
    from switchboard.native import service

    return service.STOPPED_SHORT


def test_a_deferred_wake_needs_you_until_it_is_delivered(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("fee")
    pr = w.plan_pr_out_and_parked(task)
    w.stop_all()
    w.review(pr, by="okudrenko", state="CHANGES_REQUESTED", body="x")
    w.poll()
    p = _phase(w, task)
    assert p.needs_you and "stop-all" in p.needs_you
    w.stop_all(False)
    w.poll()
    assert _phase(w, task).needs_you is None


def test_composed_task_has_no_native_phase(native_world):
    w = native_world  # "app" stays composed
    spec = w.composed_build_spec()
    assert not spec.native_lane
    [t] = w.rows("SELECT id FROM tasks ORDER BY rowid DESC LIMIT 1")
    assert _phase(w, t["id"]) is None
    [card] = w.call(cards_for, w.core, w.manager.config, [t["id"]], w.clock())
    assert card.why is None


def test_the_read_path_makes_no_gh_call(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("fee")
    w.plan_pr_out_and_parked(task)
    before = len(w.gh_state()["calls"])
    for _ in range(2):
        assert w.api("GET", "/api/board").status_code == 200
    _phase(w, task)
    assert len(w.gh_state()["calls"]) == before


def test_a_draft_pr_announces_when_it_turns_ready_and_once(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("fee")
    w.session_commits(task, {"src/a.py": "x = 1\n"}, branch="x-d")
    assert w.bash(task, "git push -u origin x-d").allowed
    pr = w.session_opens_pr(task, head="x-d", draft=True)
    assert _notices(w) == []
    w._gh_update(pr, isDraft=False)
    w.poll()
    w.poll()
    assert _notices(w) == [f"PR opened: {pr['url']}"]


def test_the_orchestrators_task_read_carries_the_phase(native_world):
    from switchboard.core.snapshot import task_snapshot

    w = native_world
    w.native_repo()
    task = w.admit("fee")
    plan = w.plan_pr_out_and_parked(task)
    got = w.call(task_snapshot, w.core, [task])["tasks"]
    assert [(t["task_id"], t["phase"], t["fixing"], t["needs_you"]) for t in got] == [
        (task, "Plan in review", False, None)
    ]
    assert got[0]["prs"][0]["url"] == plan["url"] and got[0]["prs"][0]["role"] == "plan"


def _two_prs(w, task):
    """Two open implementation PRs of one task (the session pushes both)."""
    one = w.open_pr(task, {"src/a.py": "a = 1\n"}, "x-a")
    two = w.open_pr(task, {"src/b.py": "b = 1\n"}, "x-b")
    return one, two


def test_the_operators_status_read_carries_each_native_task(orch_world):
    import json

    w = orch_world
    w.native_repo()
    task = w.admit("fee")
    one, two = _two_prs(w, task)
    w.review(one, by="ana", state="APPROVED", body="ok")
    w.ci(one, passed=["lint"])
    w.pr_poll()
    w.review(two, by="ana", state="CHANGES_REQUESTED", body="no")
    w.pr_poll()
    w.session_parks(task, on=two)
    got = w.tool_call("status", {})
    assert got["is_error"] is False, got
    out = json.loads(got["result"])
    [n] = [x for x in out["native"] if x["task_id"] == task]
    assert n["title"] == "fee" and n["phase"] == "In review"
    assert [(p["url"], p["role"], p["state"], p["review"]) for p in n["prs"]] == [
        (one["url"], "implementation", "OPEN", "APPROVED"),
        (two["url"], "implementation", "OPEN", "CHANGES_REQUESTED"),
    ]
    assert n["prs"][0]["checks"] == "passed"
    assert set(n) >= {"fixing", "needs_you"}
    # a closed native task is not listed
    w.call(w.manager.close_task, task, "done")
    out = json.loads(w.tool_call("status", {})["result"])
    assert [x for x in out["native"] if x["task_id"] == task] == []


def test_a_phase_read_that_fails_keeps_the_task_in_the_snapshot(
    native_world, monkeypatch
):
    from switchboard.core.snapshot import task_snapshot

    w = native_world
    w.native_repo()
    task = w.admit("fee")

    def boom(*a, **k):
        raise RuntimeError("no phase")

    monkeypatch.setattr(status, "phase", boom)
    [t] = w.call(task_snapshot, w.core, [task])["tasks"]
    assert t["task_id"] == task and t["title"] == "fee"
    assert t["phase"] is None and t["error"] == "phase unavailable"


def test_ready_to_merge_waits_for_every_open_pr_then_one_notice_each(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("fee")
    one, two = _two_prs(w, task)
    w.review(one, by="okudrenko", state="APPROVED", body="ok")
    w.ci(one, passed=["lint"])
    w.poll()
    assert _phase(w, task).label == "In review"
    assert [n for n in _notices(w) if n.startswith("Ready")] == []
    w.review(two, by="okudrenko", state="APPROVED", body="ok")
    w.ci(two, passed=["lint"])
    w.poll()
    w.poll()
    assert _phase(w, task).label == "Ready to merge"
    ready = [n for n in _notices(w) if n.startswith("Ready")]
    assert sorted(ready) == sorted(
        [f"Ready to merge: {one['url']}", f"Ready to merge: {two['url']}"]
    )
