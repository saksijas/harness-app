# switchboard/tests/e2e/test_m4_plan_gate.py (stub; Task 20 replaces the body)
"""Plan gate (spec §17 scenario 1; D1, D2, D14, §9.2, §11).

Conversation -> create_delivery (user wake) -> Planner -> gate -> request
changes -> revised plan -> operator edit -> approve the edited version; a
stale approve is 409; create_delivery from a run_idle wake only drafts.

Failure modes: a delivery that starts from a non-user wake; a gate approved
with an older plan; an operator edit that answers the gate by itself; a
revision that loses the Planner's session; Telegram getting anything but the
gate before approval."""

import pytest

ARTIFACT_KEYS = (
    "m4_plan_gate",
    (
        "plan_versions",
        "sneaky",
        "steps",
        "candidates",
        "validations",
        "verdicts",
        "ops",
        "prs",
        "telegram",
        "cycles",
    ),
)


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 20")
def test_m4_plan_gate(tmp_path, monkeypatch):
    # w.chat('deliver: make POST /queue on a runtime-locked task answer 409 in app')
    # the scripted brain calls create_delivery (user wake, from_message_id, start)
    # plan step running; workflow admitted_via == 'orchestrator'
    # brief transcript[0].id == the chat message id
    # Agents.plan(criteria=[...]) + finish -> the plan gate question
    # telegram_texts() == [first_line(gate)] (D15: the gate only)
    # answer request_changes with feedback -> plan step purpose 'revision' running
    # the revision run RESUMES the first plan run's session (FakeRuntime.resumed)
    # Agents.plan + finish -> the second gate
    # PUT /api/workflows/{wf}/plan (operator edit) -> 200, the gate still pending
    # approve naming the gate's original plan_output_id -> 409 (stale)
    # approve naming the edited version -> 200
    # build step running; workflow approved_plan_id == the edited version
    # brain.call_in_wake('run_idle', 'create_delivery', start=True) -> a draft only
    # task 'Sneaky' is draft and its delivery status is draft
    # write_artifact('m4_plan_gate')
    pytest.fail("not built yet")
