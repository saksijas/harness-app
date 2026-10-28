"""Workers' questions go to the orchestrator first, through the real daemon
(docs/superpowers/specs/2026-10-28-questions-to-orchestrator-first.md).

Failure modes: a manual run's decision question reaching Telegram before the
orchestrator escalated it, or its answer never reaching the run; an
escalation without its why and recommendation on Telegram; a failure the
orchestrator retried not starting a new run, or one it was told to stop
being stopped; with the orchestrator off, a decision question never reaching
the operator; the counts endpoint disagreeing with what happened.

One artifact, `orch_first_questions`: the questions' facts, the Telegram
lines and the counts, for the orchestrator-up world and then (one daemon at
a time) the orchestrator-off world."""

from tests.e2e.m4_harness import (
    SCRIPTED_RECOMMENDATION,
    SCRIPTED_WHY,
    World,
    asked,
    pending_for,
    run_questions,
    task_result,
    telegram_lines,
)

Q_DB = "Which database should the cache use?"
Q_NAME = "May I rename the public queue_status function?"
DECISION_DB = {"questions": [{"question": Q_DB, "options": [{"label": "sqlite"}]}]}
DECISION_NAME = {"questions": [{"question": Q_NAME, "options": [{"label": "yes"}]}]}
WHY = "renaming a public function is the operator's scope call"
RECOMMENDATION = "keep the name; add an alias"


def _manual(w: World, title: str, started_by: str | None = "operator") -> dict:
    task = w.call(w.core.create_task, title, "app")
    if started_by is not None:

        def mark() -> None:
            with w.core.tx():
                w.core.conn.execute(
                    "UPDATE tasks SET started_by = ? WHERE id = ?",
                    (started_by, task.id),
                )

        w.call(mark)
    run = w.call(w.manager.start_task, task.id)
    assert run is not None
    return {"task": task.id, "run": run.id}


def _q(w: World, qid: str) -> dict:
    q = w.call(w.core.get_question, qid)
    return {
        "kind": q.kind,
        "status": q.status,
        "answered_by": q.answered_by,
        "answer": q.answer,
        "held": q.body.get("orchestrator_first") is True,
        "escalated_by": q.body.get("escalated_by"),
        "why": q.body.get("why"),
        "recommendation": q.body.get("recommendation"),
    }


def _orchestrator_up(w: World) -> None:
    w.brain_script["routine"] = {
        Q_DB: ("answers", {Q_DB: "sqlite"}),
        Q_NAME: ("escalate", "Rename queue_status? It is public.", WHY, RECOMMENDATION),
        "error_kind: crash": ("action", "retry"),
    }
    sent = len(w.telegram.sent)
    # 1. a decision the orchestrator answers: never on Telegram
    a = _manual(w, "cache backend")
    task, qid = asked(w, a["run"], "decision", DECISION_DB)
    got = task_result(w, task, "the decision's answer")
    w.record("answered", question=_q(w, qid), run_got=got["answers"],
             telegram=telegram_lines(w, sent))  # fmt: skip
    assert got["answers"] == {Q_DB: "sqlite"}
    assert telegram_lines(w, sent) == []
    w.call(w.manager.stop, a["run"])  # one run slot in this world
    # 2. a decision it escalates: on Telegram with its why and recommendation
    b = _manual(w, "queue rename")
    task_b, qid_b = asked(w, b["run"], "decision", DECISION_NAME)
    w.wait(lambda: _q(w, qid_b)["escalated_by"], "the escalation")
    w.wait(lambda: len(w.telegram.sent) > sent, "the Telegram post")
    lines = telegram_lines(w, sent)
    w.record("escalated", question=_q(w, qid_b), telegram=lines)
    assert f"Why it reached you: {WHY}" in lines[-1]
    assert f"Recommended: {RECOMMENDATION}" in lines[-1]
    w.answer(qid_b, {"answers": {Q_NAME: "no"}})
    task_result(w, task_b, "the operator's answer")
    w.call(w.manager.stop, b["run"])
    # 3. a failure it retries once: the run resumes
    c = _manual(w, "flaky build")
    w.manager.config.settings.auto_retry_crash = False
    w.call(w.manager.failed, c["run"], "crash", "the agent crashed")
    qid_c = w.wait(lambda: run_questions(w, c["run"]), "the failure")[0]
    w.wait(lambda: _q(w, qid_c)["status"] == "answered", "the retry")
    status = w.wait(
        lambda: (st := w.call(w.core.get_run, c["run"]).status) != "failed" and st,
        "the run resumed",
    )
    w.record("retried", question=_q(w, qid_c), run_status=status)
    assert status in ("running", "idle")
    counts = w.api("GET", "/api/question-routing").json()
    w.record("counts", counts=counts)
    assert counts["orchestrator_answered"] == 2 and counts["reached_operator"] == 1


def _orchestrator_off(w: World) -> None:
    sent = len(w.telegram.sent)
    d = _manual(w, "no orchestrator")
    task, qid = asked(w, d["run"], "decision", DECISION_DB)
    w.wait(lambda: len(w.telegram.sent) > sent, "the Telegram post")
    w.record("off", question=_q(w, qid), telegram=telegram_lines(w, sent))
    assert _q(w, qid)["held"] is False
    assert pending_for(w, d["run"]).id == qid
    w.answer(qid, {"answers": {Q_DB: "postgres"}})
    got = task_result(w, task, "the operator's answer")
    assert got["answers"] == {Q_DB: "postgres"}


def test_orch_first_questions(tmp_path, monkeypatch):
    assert SCRIPTED_WHY and SCRIPTED_RECOMMENDATION
    (tmp_path / "up").mkdir()
    (tmp_path / "off").mkdir()
    w = World(tmp_path / "up", monkeypatch)
    w.start()
    try:
        _orchestrator_up(w)
    finally:
        w.stop()
    off = World(tmp_path / "off", monkeypatch, orchestrator=False)
    off.transcript = w.transcript
    off.aliases = w.aliases
    off.start()
    try:
        _orchestrator_off(off)
    finally:
        off.stop()
    w.write_artifact("orch_first_questions")
