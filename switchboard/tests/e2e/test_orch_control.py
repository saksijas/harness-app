"""Orchestrator control (E2E): dismiss a question by cancelling.

The real daemon in M4R's world (the tick gated by the test, the real
heartbeat, prompts logged), the fake runtimes, the fake `gh` and the bare
"GitHub" remote. Tools are called as the orchestrator's model calls them,
inside a chosen wake (`World.tool`).

031 Task 14: steering (S1), pause (S2), targets (S4), notes (S5), progress
(S6), amend (S7) and the plan-gate dismissal drove Deliver deliveries and
went with Deliver: a composed task's pause, resume, notes and progress are
tests/e2e/test_compose_progress.py's, test_compose_restart.py's and
test_compose_wakes.py's, its target test_compose_admit.py's, and
`open_task`'s issue test_compose_replaces_deliver.py's.

Ways it can fail, written down before the code:

Dismiss by cancelling (S3)
10. A pending permission or failure question is answered (not cancelled), or
    the close goes ahead without the explicit flag, with status done, or in
    a non-user wake.
11. No `question.dismissed` record names the orchestrator, or the attention
    item stays open.

The scenario writes `artifacts/orch_control_dismiss.e2e.json`.
"""

import json
from pathlib import Path
from typing import Any

from tests.e2e.m4_harness import asked, wf_events
from tests.e2e.m4r_harness import M4RWorld


def _text(result: dict) -> str:
    return result["content"][0]["text"]


def _ok(result: dict) -> dict:
    assert not result.get("is_error"), _text(result)
    return json.loads(_text(result))


def _err(result: dict) -> str:
    assert result.get("is_error") is True, _text(result)
    return _text(result)


class World(M4RWorld):
    """M4R's world plus the orchestrator's tools called in a chosen wake."""

    _msgs = 0

    def tool(self, kind: str, name: str, args: dict[str, Any]) -> dict:
        """Call one orchestrator tool inside a wake of `kind`; a user wake
        gets a fresh message id each call (the per-message guards)."""
        assert self.brain is not None
        msg = None
        if kind == "user_message":
            World._msgs += 1
            msg = f"m_{World._msgs:012x}"
        tools = self.brain.tools

        async def go() -> dict:
            with tools.in_wake(kind, msg):
                return await self.brain.call(name, args)

        return self.call(go)

    def events(self, kind: str) -> list[dict]:
        return wf_events(self, kind)

    def kv(self, key: str) -> str | None:
        return self.call(self.core.get_kv, key)

    def waiting_on(self) -> str | None:
        return self.call(self.engine.waiting_reason, self._wf())

    def outputs_of(self, step_id: str) -> int:
        return len(self.rows("SELECT id FROM step_outputs WHERE step_id = ?", step_id))

    def question_row(self, qid: str) -> dict:
        return dict(self.call(self.core.get_question, qid).__dict__)

    def wait_status(self, status: str, seconds: float = 90) -> None:
        self.wait(
            lambda: self.workflow()["status"] == status,
            f"the delivery {status}",
            seconds,
        )


def _run(w: World, name: str, scenario: Any) -> None:
    w.start()
    try:
        scenario(w)
    finally:
        w.stop()
    w.write_artifact(f"orch_control_{name}")


def _event(e: dict) -> dict:
    return {k: v for k, v in e.items() if k != "at"}


# --- S3 dismiss by cancelling -------------------------------------------------------


def test_dismiss(tmp_path: Path, monkeypatch) -> None:
    w = World(tmp_path, monkeypatch)
    w.orchestrator_first = False  # orchestrator first: the operator's card
    _run(w, "dismiss", _dismiss)


def _manual(w: World, title: str) -> dict:
    return _ok(
        w.tool(
            "user_message",
            "create_task",
            {"title": title, "body": "look", "repo": "app", "start": True},
        )
    )


def _dismissed(w: World, qid: str) -> list[dict]:
    return [
        _event(e)
        for e in w.call(w.core.events_for, "question", qid)
        if e["kind"] == "question.dismissed"
    ]


def _attention_open(w: World, qid: str) -> int:
    return len(
        w.rows(
            "SELECT key FROM attention_items WHERE key LIKE ? AND closed_at IS NULL",
            f"%{qid}%",
        )
    )


def _dismiss(w: World) -> None:
    # a manual task with a pending permission question (S3a, S3b, S3e)
    m = _manual(w, "Manual with a question")
    _, qid = asked(
        w, m["run_id"], "permission", {"tool": "Bash", "input": {"command": "ls"}}
    )
    close = {"task_id": m["task_id"], "status": "cancelled", "dismiss_question": True}
    msg = _err(w.tool("events", "close_task", close))
    assert "user message" in msg
    plain = _err(
        w.tool(
            "user_message",
            "close_task",
            {"task_id": m["task_id"], "status": "cancelled"},
        )
    )
    assert "dismiss_question=true" in plain
    done = _err(w.tool("user_message", "close_task", {**close, "status": "done"}))
    assert "cancelled" in done
    assert w.question_row(qid)["status"] == "pending"
    assert w.call(w.core.get_task, m["task_id"]).status == "active"
    assert _dismissed(w, qid) == []
    w.record(
        "1 refused: no user wake, no flag, status done",
        events=msg,
        plain=plain,
        done=done,
    )
    got = _ok(w.tool("user_message", "close_task", close))
    assert got["status"] == "cancelled" and got["dismissed"] == [qid]
    q = w.question_row(qid)
    assert q["status"] == "cancelled" and q["answer"] is None
    [d] = _dismissed(w, qid)
    assert d["by"] == "orchestrator" and d["message_id"]
    assert _attention_open(w, qid) == 0
    r = w.answer(qid, {"allow": True})
    assert r.status_code != 200
    w.record(
        "2 cancelled with its permission question dismissed",
        result=got,
        event=d,
        late_answer=r.status_code,
    )

    # a manual task whose run failed: its failure question (close_task)
    f = _manual(w, "Manual that failed")
    w.call(w.manager.failed, f["run_id"], "unknown_error", "boom")
    w.settle()
    fq = w.wait(
        lambda: w.call(w.core.pending_question_for, f["run_id"]), "the failure q"
    )
    got = _ok(
        w.tool(
            "user_message",
            "close_task",
            {"task_id": f["task_id"], "status": "cancelled", "dismiss_question": True},
        )
    )
    assert w.question_row(fq.id)["status"] == "cancelled" and _dismissed(w, fq.id)
    w.record("3 a failed run's failure question dismissed by the close", result=got)

    # stop_run with a failure question (S3d)
    s = _manual(w, "Manual stop")
    w.call(w.manager.failed, s["run_id"], "unknown_error", "boom")
    w.settle()
    sq = w.wait(
        lambda: w.call(w.core.pending_question_for, s["run_id"]), "the failure q"
    )
    assert "dismiss_question=true" in _err(
        w.tool("user_message", "stop_run", {"run_id": s["run_id"]})
    )
    assert "user message" in _err(
        w.tool("events", "stop_run", {"run_id": s["run_id"], "dismiss_question": True})
    )
    assert w.question_row(sq.id)["status"] == "pending"
    got = _ok(
        w.tool(
            "user_message",
            "stop_run",
            {"run_id": s["run_id"], "dismiss_question": True},
        )
    )
    assert got["status"] == "stopped" and got["dismissed"] == [sq.id]
    assert w.question_row(sq.id)["status"] == "cancelled" and _dismissed(w, sq.id)
    w.record("4 stop_run dismissed its failure question", result=got)
