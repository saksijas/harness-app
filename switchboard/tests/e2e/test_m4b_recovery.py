"""M4b Task 19, scenario 6: the agent-config gate, restart recovery and
capacity (M4b spec §5.2, §12, B6).

Failure modes, written down before the scenario:
(1) a reviewer starts (or a checkout is made) before the operator allows a
    stack whose PR changes agent configuration;
(2) the gate is not on Telegram, or its buttons are not Allow / Cancel, or a
    tap on Allow does not start the first review;
(3) a review step whose gate was never allowed starts anyway (ruling S7: a
    regression that skips the gate at intake, a hand-inserted step), or its
    failure offers a retry that would meet the same refusal;
(4) a restart while a reviewer runs loses the turn, starts a second run, a
    second checkout, or accepts the verdict twice;
(5) a restart between `turn_finished` and the output read loses the
    verdict, or records it (and its findings) twice;
(6) a capacity wait substitutes another runtime (Codex is free), is silent
    about the account and its reset time, sends a Telegram message, or
    writes events on every queue pass (O(n) instead of O(1));
(7) the review never starts once the cooldown ends;
(8) a crash after the finish transaction leaves the task open forever, or
    the restart sends the "Stack review ready" notice twice (recovery and
    the channel's re-send racing);
(9) cancelling at the gate leaves the task open or starts a run;
(10) anything written to GitHub (forbidden gh calls, a moved remote ref).

One artifact, `m4b_recovery.e2e.json`, a world per test
(`write_world_artifact`).
"""

from datetime import timedelta

from switchboard.core import account_state
from switchboard.workflow.stack import intake as stack_intake
from switchboard.workflow.stack import records as srec
from switchboard.workflow.stack.verdicts import SnapshotFacts, pr_step_input
from tests.e2e.m4_harness import end_turn, write_world_artifact
from tests.e2e.m4_harness import notices as all_notices
from tests.e2e.m4b_harness import (
    GATED_STACK,
    StackAgents,
    StackWorld,
    button_rows,
    event_count,
    get_stack,
    lock_packet,
    post_stack,
    step_outputs,
    step_runs,
    tap_button,
)

ARTIFACT = "m4b_recovery"
# M4b final fix 6. M4R final fix P: Cancel is always alone on its row (was
# [["Allow these changes", "Cancel review"]]).
GATE_BUTTONS = [["Allow these changes"], ["Cancel review"]]


def notices(w):
    """The stack-review notices (P1 Task 6: not the provider-out line)."""
    return [n for n in all_notices(w) if "at their limit" not in n["text"]]


def route_packet() -> dict:
    """A valid `pr` packet on #13 (`api/routes.py` lines 7-11)."""
    return lock_packet(
        pr_number=13,
        commit="@COMMIT_13_1@",
        file="api/routes.py",
        line_start=7,
        line_end=11,
        evidence="api/routes.py:9 takes the lock for nothing",
        acceptance_criterion="post_queue takes the lock once",
        required_correction="drop the empty with_lock call",
        summary_plain="The route takes the lock for nothing.",
    )


def _ends_clean(w: StackWorld) -> None:
    assert w.forbidden_gh_calls() == []
    assert w.remote_refs_unchanged()


def _ticks(w: StackWorld, n: int = 10) -> None:
    """M4b final fix 16: `n` queue passes on the daemon's loop, then settle
    (was a fixed 0.5 s sleep)."""
    for _ in range(n):
        w.call(w.manager.pump_queue)
    w.settle()


def _requested(w: StackWorld) -> dict:
    """A started stack review of #11, #12, #13 (201); its body."""
    r = post_stack(w)
    assert r.status_code == 201, r.text
    assert r.json()["snapshot"] is not None
    return r.json()


def test_m4b_gate_restart_capacity(tmp_path, monkeypatch):
    w = StackWorld(tmp_path, monkeypatch, stack=GATED_STACK)
    w.start()
    try:
        a = StackAgents(w)

        # 1. the request: agent config in #13 -> the stack_gate first, (1)(2)
        body = _requested(w)
        snap = body["snapshot"]
        assert snap["agent_config_paths"] == [".claude/settings.json"]
        steps = w.steps()
        assert [s["kind"] for s in steps] == ["stack_gate"]
        gate = w.wait(w.question, "the stack gate")
        assert gate["kind"] == "approval" and gate["body"]["gate"] == "stack_config"
        assert gate["body"]["actions"] == ["allow", "cancel"]
        assert w.fake("claude").started == [] and w.fake("codex").started == []
        assert w.checkouts() == []
        w.telegram_settled()
        (msg,) = w.telegram.sent
        assert button_rows(msg) == GATE_BUTTONS
        inbox = w.api("GET", "/api/inbox").json()
        assert gate["id"] in [q["id"] for q in inbox["questions"]]
        assert get_stack(w)["snapshot"]["question_id"] == gate["id"]
        w.record(
            "1 gated stack requested: the gate, no run",
            agent_config_paths=snap["agent_config_paths"],
            steps=[[s["kind"], s["state"]] for s in w.steps()],
            gate=w.first_line(gate),
            gate_paths=gate["body"]["paths"],
            buttons=button_rows(msg),
            inbox_has_gate=True,
            runs_started=0,
        )

        # 2. Allow on Telegram -> #11's review starts. (2)
        tap_button(w, msg, "Allow these changes")
        _, run11 = w.open_stack_run("review_pr", pr=11)
        assert a.checkout(run11).name.endswith(".pr11")
        assert w.call(w.core.get_question, gate["id"]).status == "answered"
        a.stack_verdict(run11)
        a.finish(run11)

        # 3. restart while #12's reviewer runs: resumed, the step stays
        #    running, one run, one checkout; then accepted once. (4)
        step12, run12 = w.open_stack_run("review_pr", pr=12)
        assert run12["status"] == "running"
        checkouts_before = w.checkouts()
        w.restart()
        resumed = [(s.run_id, p) for s, p in w.fake("claude").resumed]
        assert resumed == [(run12["id"], w.manager.RESTART_PROMPT)]
        w.settle()
        again = w.stack_step("review_pr", pr=12)
        assert again["id"] == step12["id"] and again["state"] == "running"
        assert w.run_of(again)["status"] == "running"
        assert w.checkouts() == checkouts_before
        assert w.fake("claude").started == []  # no new run after the restart
        w.record(
            "3 restart while #12 is reviewed: resumed",
            resumed=[[rid, "RESTART_PROMPT"] for rid, _ in resumed],
            pr12_step=[again["kind"], again["state"]],
            checkouts=[[c["name"], c["released"]] for c in w.checkouts()],
        )
        a.stack_verdict(run12, packets=[lock_packet()])
        a.finish(run12)
        assert step_outputs(w, step12["id"]) == [["stack_verdict", "accepted"]]
        assert step_runs(w, step12["id"]) == [run12["id"]]

        # 4. #13's turn ends but the engine never hears (its kick patched
        #    off); the only Claude account then starts cooling (weekly, 3 h)
        #    and the daemon restarts: recovery reads the verdict once. (5)
        step13, run13 = w.open_stack_run("review_pr", pr=13)
        a.stack_verdict(run13, packets=[route_packet()])
        monkeypatch.setattr(w.engine, "kick", lambda wf_id: None)
        end_turn(w, run13)
        assert w.call(w.core.get_run, run13["id"]).status == "idle"
        assert w.stack_step("review_pr", pr=13)["state"] == "running"
        assert step_outputs(w, step13["id"]) == []
        until = w.clock.now + timedelta(hours=3)
        w.call(
            account_state.set_typed_cooldown, w.core, "claude-a", until, "weekly",
            "weekly limit reached",
        )  # fmt: skip
        w.restart()
        w.wait(
            lambda: w.stack_step("review_pr", pr=13, state="succeeded"),
            "#13's verdict read on start",
            30,
        )
        w.settle()
        assert w.fake("claude").resumed == []  # an idle run is not resumed
        assert step_outputs(w, step13["id"]) == [["stack_verdict", "accepted"]]
        assert step_runs(w, step13["id"]) == [run13["id"]]
        ss = w.stack_view()["snapshot"]["id"]
        found = w.call(srec.findings_of, w.core, ss)
        assert [
            f.ref.rsplit("/", 1)[-1] for f in found if f.step_id == step13["id"]
        ] == ["p1"]
        assert len(found) == 2  # #12's and #13's, once each
        w.record(
            "4 restart before #13's output read: read once on start",
            outputs=step_outputs(w, step13["id"]),
            findings=[[f.pr_number, f.ref, f.file] for f in found],
        )

        # 5. the combined review waits for the cooling Claude account: named
        #    with its reset time, no Codex run, no Telegram message, O(1)
        #    events while it waits. (6)
        comb = w.wait(
            lambda: w.stack_step("review_combined", state="waiting_capacity"),
            "the combined review waiting",
            30,
        )
        _ticks(w)
        page = get_stack(w)
        reason = page["snapshot"]["waiting_reason"]
        # M4b final fix 14: the combined step reads "Whole-stack review".
        want = "Whole-stack review waiting for a claude account: "
        assert reason.startswith(want), reason
        assert "claude-a: weekly cooldown until" in reason, reason
        assert until.strftime("%Y-%m-%d") in reason
        assert "codex" not in reason
        assert page["snapshot"]["combined"]["step_state"] == "waiting_capacity"
        assert w.run_of(comb) is None
        assert w.fake("codex").started == [] and w.fake("claude").started == []
        sent = len(w.telegram.sent)
        # Pair Task 3: the provider-out notice is Unread (web only)
        assert sent == 1  # the gate
        before = event_count(w)
        for _ in range(1000):
            w.call(w.manager.pump_queue)
        w.settle()
        added = event_count(w) - before
        assert added <= 2, added
        assert w.stack_step("review_combined", state="waiting_capacity") is not None
        assert len(w.telegram.sent) == sent
        w.record(
            "5 the combined review waits for claude-a",
            waiting_reason=reason,
            combined=page["snapshot"]["combined"]["step_state"],
            codex_started=0,
            telegram_count=len(w.telegram.sent),
            events_added_by_1000_queue_passes=added,
        )

        # 6. the clock passes the reset -> the combined review runs on
        #    claude-a. (7) Its task's close then fails once (a crash after
        #    the finish transaction). (8)
        w.clock.advance(timedelta(hours=3, minutes=1))
        _, runc = w.open_stack_run("review_combined")
        assert runc["runtime"] == "claude" and runc["account"] == "claude-a"
        assert w.fake("codex").started == []
        assert a.checkout(runc).name.endswith(".stack")
        real_close = w.manager.close_task
        failed: list[bool] = []

        async def fail_once(task_id, status, *args, **kwargs):
            if not failed:
                failed.append(True)
                raise RuntimeError("killed before close_task")
            return await real_close(task_id, status, *args, **kwargs)

        monkeypatch.setattr(w.manager, "close_task", fail_once)
        a.stack_verdict(runc)
        a.finish(runc)
        w.wait_status("completed")
        assert failed
        tid = w.workflow()["task_id"]
        assert w.task(tid)["status"] not in ("done", "cancelled")
        assert [n["sent"] for n in notices(w)] == [False]
        w.record(
            "6 combined review on claude-a; completed, its task left open",
            run=[runc["runtime"], runc["account"]],
            workflow=w.workflow()["status"],
            task=w.task(tid)["status"],
            notice_rows=[[n["text"], n["sent"]] for n in notices(w)],
        )

        # 7. restart -> StackKind.recover closes the task and the notice is
        #    sent exactly once. (8)
        w.restart()
        w.wait(lambda: w.task(tid)["status"] == "done", "the task closed", 30)
        texts = w.wait(
            lambda: (t := w.telegram_settled()) and len(t) >= 2 and t,
            "the notice after the restart",
            30,
        )
        _ticks(w)
        texts = w.telegram_texts()
        ready = [t for t in texts if t.startswith("Stack review ready")]
        assert len(ready) == 1, texts
        # gate, notice: nothing else (Pair Task 3: the provider-out line is
        # web only)
        assert len(texts) == 2, texts
        assert [n["sent"] for n in notices(w)] == [True]
        cks = w.checkouts()
        names = [c["name"] for c in cks]
        assert names == [f"{tid}.pr11", f"{tid}.pr12", f"{tid}.pr13", f"{tid}.stack"]
        assert all(c["released"] and not c["exists"] for c in cks)
        assert w.stack_view()["snapshot"]["freshness"] == "current"
        _ends_clean(w)
        w.record(
            "7 restart -> recovered: task done, one notice",
            task=w.task(tid)["status"],
            telegram=texts,
            **w.stack_facts(),
        )
        write_world_artifact(w, ARTIFACT, "gate_restart_capacity")
    finally:
        w.stop()


def test_m4b_cancel_at_the_gate(tmp_path, monkeypatch):
    """(9) a second world: Cancel on the gate's Telegram message."""
    w = StackWorld(tmp_path, monkeypatch, stack=GATED_STACK)
    w.start()
    try:
        _requested(w)
        w.wait(w.question, "the stack gate")
        w.telegram_settled()
        (msg,) = w.telegram.sent
        assert button_rows(msg) == GATE_BUTTONS
        tap_button(w, msg, "Cancel review")
        w.wait_status("cancelled")
        tid = w.workflow()["task_id"]
        w.wait(lambda: w.task(tid)["status"] == "cancelled", "the task cancelled")
        assert w.call(lambda: w.core.conn.execute(
            "SELECT COUNT(*) FROM runs").fetchone()[0]) == 0  # fmt: skip
        assert w.fake("claude").started == [] and w.checkouts() == []
        page = get_stack(w)
        assert page["snapshot"]["workflow_status"] == "cancelled"
        assert page["snapshot"]["question_id"] is None
        _ends_clean(w)
        w.record(
            "cancel at the gate",
            page_status=page["snapshot"]["workflow_status"],
            task=w.task(tid)["status"],
            runs=0,
            telegram=w.telegram_texts(),
            **w.stack_facts(),
        )
        write_world_artifact(w, ARTIFACT, "cancel_at_gate")
    finally:
        w.stop()


def test_m4b_s7_refuses_an_ungated_review(tmp_path, monkeypatch):
    """(3) ruling S7: intake regresses and skips the gate (its first step is
    patched to `review_pr` for a stack with agent config). The review step
    re-checks at launch and refuses: no run, no checkout, a failure question
    offering only cancel."""

    def no_gate(taken):
        return "review_pr", pr_step_input(SnapshotFacts.from_taken(taken), 1)

    monkeypatch.setattr(stack_intake, "_first_step", no_gate)
    w = StackWorld(tmp_path, monkeypatch, stack=GATED_STACK)
    w.start()
    try:
        _requested(w)
        q = w.wait(w.question, "the S7 failure question")
        assert [s["kind"] for s in w.steps()] == ["review_pr"]
        step = w.stack_step("review_pr", pr=11)
        assert step["state"] == "failed" and w.run_of(step) is None
        assert q["kind"] == "failure"
        assert q["body"]["error_kind"] == "agent_config_not_allowed"
        assert q["body"]["actions"] == ["cancel"]
        assert "PR #13" in q["body"]["detail"]
        assert w.fake("claude").started == [] and w.checkouts() == []
        w.telegram_settled()
        (msg,) = w.telegram.sent
        # M4b final fix 14: a failure body carries no repo_slug/prs; the
        # heading reads them from the task's (Switchboard-made) title.
        assert msg["text"].splitlines()[0] == "🧭 Stack review of 3 PRs on octo/app"
        assert "Stack review stopped (agent_config_not_allowed)" in msg["text"]
        assert button_rows(msg) == [["Cancel review"]]
        tap_button(w, msg, "Cancel review")
        w.wait_status("cancelled")
        tid = w.workflow()["task_id"]
        w.wait(lambda: w.task(tid)["status"] == "cancelled", "the task cancelled")
        assert w.call(lambda: w.core.conn.execute(
            "SELECT COUNT(*) FROM runs").fetchone()[0]) == 0  # fmt: skip
        _ends_clean(w)
        w.record(
            "S7: a review step without an allowed gate is refused",
            failure=[q["body"]["error_kind"], q["body"]["actions"]],
            buttons=button_rows(msg),
            telegram=w.telegram_texts(),
            **w.stack_facts(),
        )
        write_world_artifact(w, ARTIFACT, "s7_ungated_review")
    finally:
        w.stop()
