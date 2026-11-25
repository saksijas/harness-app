"""091 Task 4: park, the nudge, and "stopped without a reason" (spec
2026-11-25-091 §7.1, §8). One artifact, `native_park`.

Failure modes, written before the code (AGENTS.md):
1. a parked task is judged stalled (or nudged) while it waits;
2. a turn that ends without parking is not nudged, or is nudged on every
   turn, or the nudge goes out as the operator's own words;
3. the second silent stop is not flagged to the operator, or flagged twice;
4. a turn that ends on an open question is nudged to park;
5. `park` waits on a PR the recorder missed and nothing watches it;
6. a park or a wake leaves the old nudge marks, so the next silent stop is
   flagged at once instead of nudged;
7. the `park` tool is served to a composed agent or any run outside the
   native lane, or the native lane's own policy refuses it;
8. a repo that is not native is nudged or its idle changed.
"""

import pytest

from switchboard.native import service as native_service
from switchboard.native.service import NUDGE, STOPPED_SHORT
from switchboard.runtimes import policy, worker_tools
from tests.e2e.native_harness import NativeWorld

PR_URL = "https://github.com/octo/app/pull/7"
# the launch's own events (091 Tasks 1 and 3), not the nudge's
LAUNCH = {"native.admitted", "native.origin_fetched", "native.push_hook_installed"}
PARKED = "Parked. End your turn now."


@pytest.fixture
def native_world(tmp_path, monkeypatch):
    w = NativeWorld(tmp_path, monkeypatch)
    yield w
    w.stop()


def test_park_records_and_is_not_a_stall(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("x")
    assert (
        w.tool(task, "park", {"reason": "plan PR out", "waiting_on": [PR_URL]})
        == PARKED
    )
    w.reply(task, "Parked.")
    n = w.native(task)
    assert n.park_reason == "plan PR out" and n.waiting_on == (PR_URL,)
    assert n.parked_at is not None and n.nudged_at is None
    w.advance(minutes=45)
    w.stall_tick()
    assert w.stalls(task) == [] and w.sent_texts(task) == []
    assert w.task_events(task, "native.parked") == [
        {"kind": "native.parked", "reason": "plan PR out", "waiting_on": [PR_URL]}
    ]
    w.record(
        "native park state",
        task=task,
        parked=n.parked_at is not None,
        reason=n.park_reason,
        waiting_on=list(n.waiting_on),
        prs=w.native_pr_rows(task),
        watches=w.rows("SELECT slug, number, origin, task_id FROM pr_watches"),
        sent=w.sent_texts(task),
        stalls=w.stalls(task),
    )
    w.artifact("native_park")


def test_a_parked_running_session_is_not_a_stall_but_an_unparked_one_is(native_world):
    w = native_world
    w.native_repo()
    parked, loose = w.admit("parked"), w.admit("loose")
    w.tool(parked, "park", {"reason": "waiting", "waiting_on": ["operator"]})
    w.advance(minutes=45)
    w.stall_tick()
    assert w.stalls(parked) == []  # still `running`: the park alone keeps it out
    assert w.stalls(loose) == [w.run(loose).id]  # the control: judged and stalled


def test_idle_without_park_is_nudged_once_then_needs_the_operator(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("x")
    w.reply(task, "I looked around.")
    assert w.sent_texts(task) == [NUDGE]
    assert w.native(task).nudged_at is not None
    assert w.native(task).stopped_short_at is None
    w.reply(task, "Still nothing.")
    assert w.sent_texts(task) == [NUDGE]
    assert w.native(task).stopped_short_at is not None
    assert w.telegram_texts()[-1].endswith("stopped without a reason")
    assert w.telegram_texts()[-1] == f"x: {STOPPED_SHORT.lower()}"
    assert [e["kind"] for e in w.call(w.core.events_for, "task", task)
            if e["kind"].startswith("native.") and e["kind"] not in LAUNCH] == [
        "native.nudged", "native.stopped_short"]  # fmt: skip
    [short] = w.task_events(task, "native.stopped_short")
    assert short["last"] == "Still nothing."
    w.reply(task, "Third.")  # flagged once: no second notice, no second nudge
    assert w.sent_texts(task) == [NUDGE]
    assert sum(t.endswith("stopped without a reason") for t in w.telegram_texts()) == 1


def test_a_park_after_the_nudge_resets_the_marks(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("x")
    w.reply(task, "Hm.")
    assert w.native(task).nudged_at is not None
    w.tool(task, "park", {"reason": "ok", "waiting_on": []})
    assert w.native(task).nudged_at is None
    w.reply(task, "Parked.")
    assert w.sent_texts(task) == [NUDGE] and w.native(task).stopped_short_at is None
    assert w.task_events(task, "native.stopped_short") == []


def test_an_open_question_is_not_stopping_short(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("x")
    pending = w.ask(task)
    w.wait(lambda: w.call(w.core.pending_question_for, w.run(task).id), "the question")
    w.reply(task, "I asked.")
    assert w.sent_texts(task) == []
    assert w.native(task).nudged_at is None and w.native(task).stopped_short_at is None
    assert not pending.done()


def test_park_records_a_pr_the_recorder_missed(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("x")
    # 091 merge of Task 3: the real `prs.record` reads the PR from GitHub and
    # takes only a PR from a branch the session pushed, so the session pushes
    # and opens it with the URL sent to a file (the recorder sees no URL)
    w.session_commits(task, {"src/fee.py": "x = 1\n"}, branch="x-build")
    assert w.bash(task, "git push -u origin x-build").allowed
    got = w.bash(
        task,
        "gh pr create --repo octo/app --head x-build --base main --title x > pr.txt",
    )
    assert got.allowed, got.reason
    url = (w.worktree(task) / "pr.txt").read_text().strip()
    number = int(url.rsplit("/", 1)[1])
    assert w.native_pr_rows(task) == []  # the recorder saw no URL
    w.tool(task, "park", {"reason": "PR out", "waiting_on": [url, "operator"]})
    [pr] = w.native_pr_rows(task)
    assert (pr["slug"], pr["number"], pr["url"]) == ("octo/app", number, url)
    [watch] = w.rows("SELECT slug, number, task_id, origin FROM pr_watches")
    assert (watch["slug"], watch["number"], watch["origin"]) == (
        "octo/app",
        number,
        "delivery",
    )
    assert watch["task_id"] == task
    w.tool(task, "park", {"reason": "again", "waiting_on": [url]})  # recorded: kept
    assert len(w.native_pr_rows(task)) == 1
    assert len(w.rows("SELECT * FROM pr_watches")) == 1


def test_park_refuses_a_bad_call(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("x")
    assert w.tool(task, "park", {"reason": "", "waiting_on": []}).startswith(
        "invalid park"
    )
    assert w.tool(task, "park", {"reason": "r" * 501, "waiting_on": []}).startswith(
        "invalid"
    )
    assert w.tool(task, "park", {"reason": "r", "waiting_on": ["x"] * 21}).startswith(
        "invalid"
    )
    assert w.native(task).parked_at is None


def test_park_tool_is_absent_outside_the_lane(native_world):
    w = native_world
    composed = w.composed_build_spec()  # "app" still composed: the other lane
    assert composed.native_lane is False
    w.native_repo()
    task = w.admit("x")
    assert w.served_tools(w.spec(task)) == ["park"]
    assert "park" not in w.served_tools(composed)
    park_id = "mcp__switchboard_worker__park"
    assert park_id == policy.PARK_TOOL_ID == worker_tools.PARK_TOOL_ID
    path = w.repo_path
    assert policy.decide(park_id, {}, path, (), native_lane=True).kind == "allow"
    assert policy.decide(park_id, {}, path, ()).kind == "deny"
    assert policy.decide(park_id, {}, path, (), skip_permissions=True).kind == "deny"


def test_a_composed_repo_idle_is_unchanged(native_world):
    w = native_world  # "app" left composed
    spec = w.composed_build_spec()
    run_id = spec.run_id
    w.call(w.manager.turn_finished, run_id, "Done.")
    assert w.call(w.core.get_run, run_id).status == "idle"
    assert [t for r, t, _ in w.fake("claude").sent if r == run_id] == []
    assert w.rows("SELECT * FROM native_tasks") == []


def test_native_text_constants():
    assert (
        NUDGE
        == "You stopped without parking. Continue, or park and say what you wait on."
    )
    assert STOPPED_SHORT == "Stopped without a reason"
    assert native_service.park.__name__ == "park"


# --- 091 final fix I6: a park nothing can end says so ------------------------------


def _card(w, task: str) -> str:
    from switchboard.native import status

    return w.call(status.phase, w.core, task).text


def _park_notices(w) -> list[str]:
    return [
        r["text"]
        for r in w.rows(
            "SELECT text FROM messages WHERE direction = 'core_to_user'"
            " AND kind = 'notice' AND text LIKE '%needs you:%' ORDER BY rowid"
        )
    ]


def test_i6_waiting_on_is_required():
    assert "waiting_on" in worker_tools.PARK_SCHEMA["required"]
    with pytest.raises(ValueError, match="waiting_on"):
        worker_tools.park_body({"reason": "x"})


def test_i6_a_park_on_the_operator_needs_you_once(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("Fee retry")
    pr = w.open_pr(task, {"src/fee.py": "x = 1\n"}, "x-build")  # a live watch
    got = w.tool(task, "park", {
        "reason": "which fee table?", "waiting_on": ["operator", pr["url"]],
    })  # fmt: skip
    assert got == PARKED
    w.reply(task, "Parked.")
    assert _card(w, task) == "Needs you: which fee table?"
    assert _park_notices(w) == ["Fee retry: needs you: which fee table?"]
    _card(w, task)  # reading again sends nothing
    w.stall_tick()
    assert len(_park_notices(w)) == 1
    # a new park is a new notice
    w.tool(task, "park", {"reason": "still unsure", "waiting_on": ["operator"]})
    assert _park_notices(w)[1:] == ["Fee retry: needs you: still unsure"]


def test_i6_a_park_with_nothing_to_wake_it_needs_you(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("Fee retry")
    w.tool(task, "park", {"reason": "done for now", "waiting_on": []})
    w.reply(task, "Parked.")
    assert _card(w, task) == "Needs you: done for now"
    assert _park_notices(w) == ["Fee retry: needs you: done for now"]


def test_i6_a_park_on_a_watched_pr_is_not_needs_you(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("Fee retry")
    w.impl_pr_out_and_parked(task)
    assert _card(w, task) == "In review"
    assert _park_notices(w) == []


# --- 091 final fix N2, N3: the normal completion is not "needs you" -----------------


def test_n2_the_last_merge_and_the_final_park_need_no_one(native_world):
    from switchboard.native.status import PARK_NEEDS_YOU

    w = native_world
    w.native_repo()
    task = w.admit("Fee retry")
    pr = w.impl_pr_out_and_parked(task)
    w.merge(pr)
    w.poll()
    assert w.sent_texts(task)[-1] == f"{pr['url']} merged"
    w.session_parks(task)  # parks on nothing: the task is done
    assert w.call(w.core.get_task, task).status == "done"
    assert _park_notices(w) == []
    assert _card(w, task) == "Done"
    key = f"native:{task}:{PARK_NEEDS_YOU}:%"
    assert w.rows("SELECT 1 FROM attention_items WHERE key LIKE ?", key) == []


def test_n3_the_park_notice_is_an_interrupt_kind():
    from switchboard.attention import INTERRUPT_KINDS
    from switchboard.native.status import PARK_NEEDS_YOU

    assert PARK_NEEDS_YOU in INTERRUPT_KINDS
