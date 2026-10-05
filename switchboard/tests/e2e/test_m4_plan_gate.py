# switchboard/tests/e2e/test_m4_plan_gate.py (Task 20)
"""Plan gate (spec §17 scenario 1; D1, D2, D14, §9.2, §11).

Conversation -> create_delivery (user wake) -> Planner -> gate -> request
changes -> revised plan -> operator edit -> approve the edited version; a
stale approve is 409; create_delivery from a run_idle wake only drafts.

Failure modes: a delivery that starts from a non-user wake; a gate approved
with an older plan; an operator edit that answers the gate by itself; a
revision that loses the Planner's session; Telegram getting anything but the
gate before approval."""

from tests.e2e.m4_harness import Agents, World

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

SNAPSHOT_KEYS = (
    "steps",
    "candidates",
    "validations",
    "verdicts",
    "ops",
    "prs",
    "telegram",
    "cycles",
)


def test_m4_plan_gate(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        # 1. the operator asks in the dashboard chat; the scripted brain calls
        # create_delivery in that user wake (from_message_id, start).
        m = w.chat(
            "deliver: make POST /queue on a runtime-locked task answer 409 in app"
        )
        created = w.wait(
            lambda: [c for c in w.brain_calls if c["tool"] == "create_delivery"],
            "the create_delivery call",
        )
        assert len(created) == 1 and not created[0]["is_error"], created
        plan1 = w.wait(lambda: w.step("plan", "running"), "the plan run")
        wf = w.workflow()
        brief = w.brief()
        assert wf["admitted_via"] == "orchestrator"
        assert brief["transcript"][0]["id"] == m
        run1 = w.wait(lambda: w.run_of(plan1), "the plan run row")
        w.record(
            "1 conversation -> create_delivery (user wake)",
            message=m,
            brain_calls=[[c["tool"], c["is_error"]] for c in w.brain_calls],
            workflow={
                k: wf[k]
                for k in ("id", "status", "admitted_by", "admitted_via", "branch")
            },
            brief_transcript=[[x["id"], x["direction"]] for x in brief["transcript"]],
            plan_run={k: run1[k] for k in ("id", "runtime", "status")},
        )

        # 2. the Planner's output raises the gate; Telegram gets the gate only.
        a.plan(run1, criteria=["POST /queue answers 409 for a locked task"])
        a.finish(run1)
        gate = w.wait(w.question, "the plan gate")
        w.wait(lambda: w.telegram.sent, "the gate on Telegram")
        assert gate["kind"] == "approval" and gate["body"]["gate"] == "plan"
        assert w.telegram_texts() == [w.first_line(gate)]  # D15: the gate only
        w.record(
            "2 the plan gate",
            question={
                "id": gate["id"],
                "version": gate["body"]["version"],
                "plan_output_id": gate["body"]["plan_output_id"],
                "criteria": gate["body"]["acceptance_criteria"],
                "actions": gate["body"]["actions"],
            },
            telegram=w.snapshot()["telegram"],
        )

        # 3. request changes -> a revision run that resumes the Planner's session.
        r = w.answer(
            gate["id"],
            {"action": "request_changes", "feedback": "also cover the API 409 text"},
        )
        assert r.status_code == 200, r.text
        plan2 = w.wait(
            lambda: w.step("plan", "running", purpose="revision"), "the revision"
        )
        run2 = w.wait(lambda: w.run_of(plan2), "the revision run row")
        resumed_spec, resumed_prompt = w.fake("claude").resumed[-1]
        assert resumed_spec.session_id == run1["session_id"]
        assert resumed_spec.run_id == run2["id"]
        assert "also cover the API 409 text" in resumed_prompt
        w.record(
            "3 request changes -> revision resumes the Planner session",
            answer_status=r.status_code,
            revision_run={k: run2[k] for k in ("id", "runtime", "status")},
            resumed_session_is_first_plan_session=(
                resumed_spec.session_id == run1["session_id"]
            ),
            feedback_in_prompt=True,
        )

        # 4. the revised plan -> the second gate; the operator edits the plan.
        a.plan(run2, criteria=["409", "the error names the runtime"])
        a.finish(run2)
        gate2 = w.wait(
            lambda: (q := w.question()) and q["id"] != gate["id"] and q,
            "the second gate",
        )
        assert gate2["body"]["plan_output_id"] != gate["body"]["plan_output_id"]
        edited = w.api(
            "PUT", f"/api/workflows/{w.wf_id}/plan", json={"markdown": "# Edited\n- x"}
        )
        assert edited.status_code == 200, edited.text
        assert w.question()["id"] == gate2["id"]  # the edit does not answer the gate
        assert w.question()["status"] == "pending"

        # 5. approving the version the gate was raised for is stale: 409.
        stale = w.api(
            "POST",
            f"/api/questions/{gate2['id']}/answer",
            json={
                "answer": {
                    "action": "approve",
                    "plan_output_id": gate2["body"]["plan_output_id"],
                }
            },
        )
        assert stale.status_code == 409, stale.text
        assert w.question()["id"] == gate2["id"]
        ok = w.api(
            "POST",
            f"/api/questions/{gate2['id']}/answer",
            json={
                "answer": {"action": "approve", "plan_output_id": edited.json()["id"]}
            },
        )
        assert ok.status_code == 200, ok.text
        w.settle()
        build = w.wait(lambda: w.step("build", "running"), "the build")
        wf = w.workflow()
        assert wf["approved_plan_id"] == edited.json()["id"]
        # Telegram still has only the two gates (D15).
        assert w.telegram_texts() == [w.first_line(gate), w.first_line(gate2)]
        delivery = w.api("GET", f"/api/workflows/{w.wf_id}").json()
        versions = [[v["version"], v["author"], v["id"]] for v in delivery["plans"]]
        w.record(
            "4-5 edit, stale approve 409, approve the edited version",
            second_gate={
                "id": gate2["id"],
                "version": gate2["body"]["version"],
                "plan_output_id": gate2["body"]["plan_output_id"],
            },
            edited={k: edited.json()[k] for k in ("id", "kind", "author", "version")},
            stale_status=stale.status_code,
            ok_status=ok.status_code,
            approved_plan_id=wf["approved_plan_id"],
            build_step=[build["seq"], build["kind"], build["state"]],
        )

        # 6. create_delivery from a run_idle wake: a draft only.
        w.call(
            w.brain.call_in_wake,
            "run_idle",
            "create_delivery",
            {"title": "Sneaky", "repo": "app", "request": "x", "start": True},
        )
        sneaky = w.task_by_title("Sneaky")
        assert sneaky["status"] == "draft"
        assert sneaky["delivery"]["status"] == "draft"
        sneaky_call = w.brain_calls[-1]
        assert sneaky_call["tool"] == "create_delivery"

        snap = w.snapshot()
        w.record(
            "6 create_delivery in a run_idle wake drafts only",
            plan_versions=versions,
            sneaky={
                "task": sneaky["id"],
                "status": sneaky["status"],
                "delivery_status": sneaky["delivery"]["status"],
                "tool_result": sneaky_call["result"],
                "is_error": sneaky_call["is_error"],
            },
            **{k: snap[k] for k in SNAPSHOT_KEYS},
        )
        w.write_artifact("m4_plan_gate")
    finally:
        w.stop()
