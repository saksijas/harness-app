"""M4L Task 10: the Linear harness end to end, as far as the plan gate.

Failure modes pinned (plan Task 10):
(1) the daemon built from a config with `linear_config_dir` has no Linear
    intake, or its loop polls on its own (ordering must stay test-driven);
(2) a poll does not turn an issue the operator labelled into a started
    delivery whose brief is the Linear issue;
(3) the plan gate does not name the issue by identifier;
(4) `deliver_linear_issue` starts a delivery outside a user-message wake, or
    a second delivery of an issue that already has one;
(5) the artifact differs between two runs (UUIDs, ids or times leaking).
"""

from switchboard.workflow import intake
from tests.e2e.m4l_harness import LinearWorld

TITLE = "Refuse queueing a locked task"


def test_m4l_harness_smoke(tmp_path, monkeypatch):
    w = LinearWorld(tmp_path, monkeypatch)
    w.start()
    try:
        assert w.linear is not None and w.linear_fake.requests == []  # (1) no loop
        assert intake.SOURCES["linear"].name == "linear"
        issue = w.issue(TITLE, labelled_by="me")
        w.poll()
        plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
        brief = w.brief()
        assert (brief["source"], brief["external_label"]) == (
            "linear",
            issue.identifier,
        )
        w.checkpoint("admitted by the label")

        w.agents.plan(w.run_of(plan), criteria=["POST /queue answers 409"])
        w.agents.finish(w.run_of(plan))
        gate = w.wait(lambda: w.question(), "the plan gate")
        head = w.first_line(gate)
        assert issue.identifier in head and TITLE not in head  # (3)
        w.wait(lambda: w.telegram.sent, "the plan gate on Telegram")
        assert w.telegram_texts() == [head]

        # (4) The orchestrator: refused outside a user wake (M4L final fixes
        # (5): not even a draft), and no second delivery of an issue.
        other = w.issue("Second issue", labelled_by=None)
        assert w.brain is not None
        draft = w.call(
            w.brain.call_in_wake,
            "run_idle",
            "deliver_linear_issue",
            {"issue": other.identifier, "start": True},
        )
        again = w.call(
            w.brain.call_in_wake,
            "user_message",
            "deliver_linear_issue",
            {"issue": issue.identifier},
        )
        assert draft.get("is_error") is True
        assert again.get("is_error") is True
        w.checkpoint("at the plan gate", tool_calls=w.brain_calls)
        w.write_artifact("m4l_harness_smoke")
    finally:
        w.stop()
    assert "linear" not in intake.SOURCES
