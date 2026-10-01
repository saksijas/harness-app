import pytest

from switchboard.core.service import AlreadyAnswered, Core
from switchboard.core.store import connect


@pytest.fixture
def core(tmp_path):
    return Core(connect(tmp_path / "db.sqlite"))


@pytest.fixture
def run(core):
    task = core.create_task("T", "app")
    return core.create_run(task.id, "claude", "build", "claude-a", "/wt", "sb/x")


def test_create_run_activates_task(core, run):
    assert run.status == "starting"
    assert core.get_task(run.task_id).status == "active"


def test_question_blocks_and_answer_resumes(core, run):
    core.set_run_status(run.id, "running")
    q = core.raise_question(run.id, "decision", {"questions": []})
    assert core.get_run(run.id).status == "waiting"
    assert core.pending_questions() == [q]
    answered = core.answer_question(q.id, {"answers": {}}, by="user", via="web")
    assert answered.status == "answered" and answered.answered_via == "web"
    assert core.get_run(run.id).status == "running"
    assert core.pending_questions() == []


def test_second_answer_rejected(core, run):
    q = core.raise_question(run.id, "permission", {"tool": "Bash"})
    core.answer_question(q.id, {"allow": True}, by="user", via="web")
    with pytest.raises(AlreadyAnswered) as err:
        core.answer_question(q.id, {"allow": False}, by="user", via="api")
    assert err.value.question.answered_via == "web"
    assert core.get_question(q.id).answer == {"allow": True}


def test_cancelled_question_cannot_be_answered(core, run):
    q = core.raise_question(run.id, "decision", {})
    core.cancel_question(q.id)
    with pytest.raises(AlreadyAnswered):
        core.answer_question(q.id, {}, by="user", via="web")


def test_question_event_keeps_row_kind_and_question_kind(core, run):
    q = core.raise_question(run.id, "decision", {})
    first = core.events_for("question", q.id)[0]
    assert first["kind"] == "question.raised"
    assert first["question_kind"] == "decision"


def test_events_for_row_values_win_over_data(core):
    with core.tx():
        core._event("x", "1", "real.kind", kind="spoofed", at="spoofed")
    ev = core.events_for("x", "1")[0]
    assert ev["kind"] == "real.kind" and ev["at"] != "spoofed"


def test_second_pending_question_rejected(core, run):
    core.raise_question(run.id, "decision", {})
    with pytest.raises(Exception):  # noqa: B017 - partial unique index
        core.raise_question(run.id, "decision", {})
    assert len(core.pending_questions()) == 1
    assert core.pending_question_for(run.id) is not None


def test_cancel_does_not_clobber_answered_or_log_event(core, run):
    q = core.raise_question(run.id, "decision", {})
    core.answer_question(q.id, {"a": 1}, by="u", via="web")
    core.cancel_question(q.id)
    assert core.get_question(q.id).status == "answered"
    kinds = [e["kind"] for e in core.events_for("question", q.id)]
    assert "question.cancelled" not in kinds


def test_answer_unknown_question_not_found(core):
    from switchboard.core.service import NotFound

    with pytest.raises(NotFound):
        core.answer_question("q_missing", {}, by="u", via="web")


def test_pending_questions_oldest_first_and_none_for_run(core, run):
    assert core.pending_question_for(run.id) is None
    t2 = core.create_task("T2", "app")
    run2 = core.create_run(t2.id, "claude", "build", "a", "/w2", "sb/y")
    q1 = core.raise_question(run.id, "decision", {})
    q2 = core.raise_question(run2.id, "decision", {})
    assert [q.id for q in core.pending_questions()] == [q1.id, q2.id]


def test_list_runs_filters_and_run_events(core, run):
    t2 = core.create_task("T2", "app")
    run2 = core.create_run(t2.id, "claude", "build", "a", "/w2", "sb/y")
    core.set_run_status(run2.id, "done")
    assert {r.id for r in core.list_runs(task_id=run.task_id)} == {run.id}
    active = core.list_runs(statuses=("starting", "running", "waiting"))
    assert [r.id for r in active] == [run.id]
    core.set_session(run.id, "sess-1")
    core.record_run_message(run.id, "hi")
    assert core.get_run(run.id).session_id == "sess-1"
    kinds = [e["kind"] for e in core.events_for("run", run.id)]
    assert kinds == ["run.created", "run.session", "run.message"]
    core.touch_run(run.id)


def test_list_runs_newest_first_within_the_same_second(tmp_path):
    from datetime import UTC, datetime

    fixed = datetime(2026, 9, 30, 12, 0, 0, tzinfo=UTC)
    core = Core(connect(tmp_path / "fixed.sqlite"), clock=lambda: fixed)
    task = core.create_task("T", "app")
    ids = [
        core.create_run(task.id, "claude", "build", "claude-a", "/wt", "b").id
        for _ in range(3)
    ]
    assert [r.id for r in core.list_runs()] == ids[::-1]
    assert [r.id for r in core.list_runs(task_id=task.id)] == ids[::-1]


def test_answer_writes_run_status_running_event(core, run):
    core.set_run_status(run.id, "running")
    q = core.raise_question(run.id, "decision", {})
    core.answer_question(q.id, {"a": 1}, by="u", via="web")
    statuses = [
        (e["status"], e.get("question_id"))
        for e in core.events_for("run", run.id)
        if e["kind"] == "run.status"
    ]
    assert statuses[-1] == ("running", q.id)


def test_answer_on_non_waiting_run_writes_no_run_status(core, run):
    core.set_run_status(run.id, "running")
    q = core.raise_question(run.id, "decision", {})
    core.set_run_status(run.id, "failed")
    before = len(core.events_for("run", run.id))
    core.answer_question(q.id, {"a": 1}, by="u", via="web")
    assert len(core.events_for("run", run.id)) == before
