# switchboard/tests/e2e/test_deliver_noise.py (Pair Task 14)
"""Deliver's noise fixes 1 and 3 (spec §6.4): a blocker repeated in a later
cycle stops the delivery with one item; a crashed run is retried once by
itself (resumed with a session, restarted without one).

Ways it can fail, written before the code:
1. the same packet in a second cycle starts a third build instead of
   stopping (the 39-times dispute);
2. a correction mixing one repeated packet with new ones keeps cycling (F4:
   any repeat stops, not only "every packet repeats");
3. the stop raises two items (a cap question and a stuck question, or two
   attention interrupts), or offers one_more_cycle;
4. different packets stop the loop (a false repeat: the key is too loose);
5. at the cap, packets that differ lose one_more_cycle, or a repeat at the
   cap still offers it;
6. a decision and the builder's blocker on the same issue in one cycle make
   two attention items (two pushes);
7. a decision repeated in a later cycle waits for the operator instead of
   being denied and stopping the delivery;
8. a crash asks the operator at once (no automatic retry), or retries
   forever: a restart is a new run, so a count per run never reaches the
   second crash;
9. a run with no session is "resumed" (there is nothing to resume), or a
   daemon restart before the session started asks instead of restarting.
Fix round 1:
10. a crash while a decision is pending resumes a run whose old question
    still blocks it (every later question refused) and stays on the card;
11. one failing validation check stops the delivery at its first repeat
    (its summary is the same for any failure), or a different failure, or
    the same failure twice, stops it; or the same failure three cycles in a
    row does not;
12. the stuck question's Manual or Cancel answers do not end the delivery.

Each test owns one world of `artifacts/deliver_noise.e2e.json`."""

from typing import Any

from switchboard.channels import render
from switchboard.workflow import blockers, records
from tests.e2e.m4_harness import (
    CHANGE,
    QUEUE_PY,
    Agents,
    World,
    asked,
    open_run,
    packet,
    pending_for,
    task_result,
    to_build,
    wf_events,
    write_world_artifact,
)

ARTIFACT = "deliver_noise"
P5 = packet("p5", "core/queue.py", (1, 1), "The status table has no 409 row.")
P6 = packet("p6", "core/queue.py", (2, 2), "The docstring names the wrong route.")
P7 = packet("p7", "core/queue.py", (1, 1), "Locked tasks still answer 202.")
DECISION = "Should a locked task answer 409 or 423?"


class Loop:
    """The build/review loop: each review requires `packets` and resolves
    the previous correction set; each correction build appends a line to
    core/queue.py (so every packet on it is in the re-review's delta)."""

    def __init__(self, w: World) -> None:
        self.w = w
        self.a = Agents(w)
        self.seen: set[str] = set()
        self.text = QUEUE_PY
        self.refs: list[str] = []
        self.n = 0
        self.build_run: dict | None = None

    def first_build(self, *, finish: bool = True) -> dict:
        _, brun = to_build(self.w, self.a, self.seen)
        self.build_run = brun
        if finish:
            self.a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
            self.a.finish(brun)
        return brun

    def review(self, packets: list[dict]) -> None:
        _, rrun = open_run(self.w, "review", self.seen)
        resolved = [
            {"packet_id": r, "status": "resolved", "note": ""} for r in self.refs
        ]
        verdict = "corrections_required" if packets else "approved"
        self.a.review(rrun, verdict=verdict, packets=packets, resolved=resolved)
        self.a.finish(rrun)

    def open_correction(self) -> tuple[dict, dict]:
        cstep, crun = open_run(self.w, "build", self.seen)
        assert cstep["purpose"] == "correction"
        self.refs = [p["ref"] for p in cstep["input"]["correction_set"]["packets"]]
        self.build_run = crun
        return cstep, crun

    def finish_correction(self, crun: dict) -> None:
        self.n += 1
        self.text += f"STATUS_{self.n} = {200 + self.n}\n"
        self.a.build(
            crun,
            files={"core/queue.py": self.text},
            message=f"queue: correction {self.n}",
            addressed=[
                {"packet_id": r, "status": "fixed", "note": "done"} for r in self.refs
            ],
        )
        self.a.finish(crun)

    def correction(self) -> None:
        _, crun = self.open_correction()
        self.finish_correction(crun)


def review_corrections(loop: Loop, packets: list[dict]) -> dict | None:
    """One review requiring `packets`; then the correction build, unless the
    delivery stopped on a question (returned)."""
    loop.review(packets)
    loop.w.settle()
    if (q := loop.w.question()) is not None:
        return q
    loop.correction()
    return None


def attention_rows(w: World, *, open_only: bool = True) -> list[dict]:
    """Interrupt items, read from `attention_items` (Task 3 sends them)."""
    sql = (
        "SELECT event_kind, key, closed_at FROM attention_items"
        " WHERE decision = 'interrupt'"
    )
    if open_only:
        sql += " AND closed_at IS NULL"
    rows = w.call(lambda: w.core.conn.execute(sql + " ORDER BY rowid").fetchall())
    return [dict(r) for r in rows]


def all_attention(w: World) -> list[dict]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT event_kind, key, decision FROM attention_items ORDER BY rowid"
        ).fetchall()
    )
    return [dict(r) for r in rows]


def stuck_facts(w: World, q: dict) -> dict:
    body = q["body"]
    return {
        "kind": q["kind"],
        "error_kind": body["error_kind"],
        "detail": body["detail"],
        "rounds": body["rounds"],
        "actions": body["actions"],
        "packets": body["packets"],
        "text": render.stuck_text(q),
        "interrupts": [r["event_kind"] for r in attention_rows(w)],
        "events": len(wf_events(w, blockers.STUCK_EVENT)),
        "cycles": [w.workflow()["cycles_used"], w.workflow()["cycle_cap"]],
        "open_build": w.step("build", "running") is not None,
    }


def test_same_packet_in_two_cycles_stops_with_one_item(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        loop = Loop(w)
        loop.first_build()
        assert review_corrections(loop, [P5]) is None
        q = review_corrections(loop, [P5])
        assert q is not None
        rows = attention_rows(w)
        assert [r["event_kind"] for r in rows] == ["deliver.stuck_repeat"]
        assert w.question()["body"]["error_kind"] == "stuck_repeat"
        assert render.stuck_text(w.question()).startswith(
            "Stuck on the same issue after 2 rounds: "
        )
        facts = stuck_facts(w, q)
        assert facts["actions"] == ["publish_draft", "manual", "cancel"]
        assert facts["cycles"] == [1, 5] and not facts["open_build"]
        assert facts["events"] == 1
        assert facts["text"] == (
            "Stuck on the same issue after 2 rounds: The status table has no 409 row."
        )
        w.record("1 P5 twice -> one stuck_repeat item", stuck=facts)
        # publish_draft works from the stuck question (a draft PR).
        r = w.answer(q["id"], {"action": "publish_draft"})
        assert r.status_code == 200, r.text
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        prs = w.prs()
        assert len(prs) == 1 and prs[0]["isDraft"] is True
        w.record("2 publish_draft -> one draft PR", drafts=len(prs))
        write_world_artifact(w, ARTIFACT, "same_packet")
    finally:
        w.stop()


def test_one_repeated_packet_among_new_ones_stops(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        loop = Loop(w)
        loop.first_build()
        assert review_corrections(loop, [P5]) is None
        q = review_corrections(loop, [P5, P6])
        assert q is not None
        assert w.question()["body"]["error_kind"] == "stuck_repeat"
        facts = stuck_facts(w, q)
        assert facts["rounds"] == 2 and len(facts["packets"]) == 2
        assert facts["interrupts"] == ["deliver.stuck_repeat"]
        w.record("1 P5 then P5+P6 -> stuck", stuck=facts)
        write_world_artifact(w, ARTIFACT, "one_repeat_among_new")
    finally:
        w.stop()


def test_different_packets_keep_cycling(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        loop = Loop(w)
        loop.first_build()
        assert review_corrections(loop, [P5]) is None
        assert review_corrections(loop, [P6]) is None
        assert review_corrections(loop, [P7]) is None
        assert w.question() is None
        assert w.workflow()["cycles_used"] == 3
        # x 3: the plan gate's question has its own item (Task 3); no other.
        # Pair Task 4: answered, it is closed, so no interrupt is open.
        assert attention_rows(w) == []
        assert [
            r["event_kind"] for r in attention_rows(w, open_only=False)
        ] == ["deliver.plan_approval"]
        loop.review([])
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        keys = w.call(
            lambda: w.core.conn.execute(
                "SELECT packet_ref, first_cycle, last_cycle, seen FROM blocker_keys"
                " ORDER BY first_cycle"
            ).fetchall()
        )
        rows = [list(k) for k in keys]
        assert rows == [["p5", 1, 1, 1], ["p6", 2, 2, 1], ["p7", 3, 3, 1]]
        w.record("1 P5, P6, P7 -> three cycles, delivered", blocker_keys=rows)
        write_world_artifact(w, ARTIFACT, "different_packets")
    finally:
        w.stop()


def test_one_more_cycle_offered_only_when_packets_differ(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, delivery={"max_correction_cycles": 1})
    w.start()
    try:
        loop = Loop(w)
        loop.first_build()
        assert review_corrections(loop, [P5]) is None
        cap = review_corrections(loop, [P6])  # different: the cap question
        assert cap is not None
        assert cap["body"]["error_kind"] == "cycle_cap"
        assert cap["body"]["actions"] == [
            "one_more_cycle",
            "publish_draft",
            "manual",
            "cancel",
        ]
        r = w.answer(cap["id"], {"action": "one_more_cycle"})
        assert r.status_code == 200, r.text
        loop.correction()
        stuck = review_corrections(loop, [P6])  # the same again, at the cap
        assert stuck is not None
        facts = stuck_facts(w, stuck)
        assert facts["error_kind"] == "stuck_repeat"
        assert "one_more_cycle" not in facts["actions"]
        assert facts["cycles"] == [2, 2]
        w.record(
            "1 differ at the cap -> one_more_cycle; repeat -> stuck",
            cap_actions=cap["body"]["actions"],
            stuck=facts,
        )
        write_world_artifact(w, ARTIFACT, "cap")
    finally:
        w.stop()


def _ask(w: World, run_id: str) -> tuple[Any, str]:
    return asked(
        w,
        run_id,
        "decision",
        {"questions": [{"question": DECISION, "options": [{"label": "409"}]}]},
    )


def test_decision_then_blockers_same_packet_is_one_push(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        loop = Loop(w)
        brun = loop.first_build(finish=False)
        task, qid = _ask(w, brun["id"])
        assert [r["event_kind"] for r in attention_rows(w)] == ["decision.asked"]
        w.answer(qid, {"answers": {DECISION: "409"}}, via="core")
        assert task_result(w, task, "the answer") == {"answers": {DECISION: "409"}}
        loop.a.build(brun, files=CHANGE, message="queue", blockers=[DECISION])
        loop.a.finish(brun)
        q = w.wait(w.question, "the blockers question")
        assert q["body"]["error_kind"] == "blockers"
        # x 3: every question has an item (Task 3); the decision and the
        # blockers question share the blocker's one item.
        # Pair Task 4: a finished turn is its own Unread item; leave those out.
        items = [
            i
            for i in all_attention(w)
            if i["event_kind"] not in ("deliver.plan_approval", "run.turn_finished")
        ]
        assert len(items) == 1 and items[0]["event_kind"] == "decision.asked"
        assert items[0]["key"].startswith("blocker:")
        w.record(
            "1 decision then the same blocker -> one attention item",
            items=[[i["event_kind"], i["decision"]] for i in items],
            error_kind=q["body"]["error_kind"],
        )
        write_world_artifact(w, ARTIFACT, "decision_then_blockers")
    finally:
        w.stop()


def test_decision_repeated_in_a_later_cycle_is_denied(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        loop = Loop(w)
        brun = loop.first_build(finish=False)
        task, qid = _ask(w, brun["id"])
        w.answer(qid, {"answers": {DECISION: "409"}}, via="core")
        task_result(w, task, "the answer")
        loop.a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        loop.a.finish(brun)
        loop.review([P5])
        cstep, crun = loop.open_correction()
        task = _ask_task(w, crun["id"])
        got = task_result(w, task, "the denial")
        text = "Stuck on the same issue after 2 rounds: " + DECISION
        assert got == {"answers": {DECISION: text}, "deny": text}
        assert pending_for(w, crun["id"]) is None
        q = w.wait(w.question, "the stuck question")
        facts = stuck_facts(w, q)
        assert facts["error_kind"] == "stuck_repeat"
        assert facts["interrupts"] == ["deliver.stuck_repeat"]
        assert w.call(w.core.get_run, crun["id"]).status == "done"
        assert w.step("build", "failed")["id"] == cstep["id"]
        w.record("1 the same decision in cycle 2 -> denied, stuck", stuck=facts)
        write_world_artifact(w, ARTIFACT, "decision_repeat")
    finally:
        w.stop()


def _ask_task(w: World, run_id: str) -> Any:
    rt = w.runtimes[w.call(w.core.get_run, run_id).runtime]
    body = {"questions": [{"question": DECISION, "options": [{"label": "409"}]}]}
    return w.call(lambda: rt.ask(run_id, "decision", body))


# --- crashes (fix 3) ---------------------------------------------------------


def fail_run(w: World, run_id: str, kind: str, detail: str) -> None:
    w.call(w.manager.failed, run_id, kind, detail)
    w.settle()


def step_runs(w: World, step_id: str) -> list[dict]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT id, status, session_id FROM runs WHERE step_id = ?"
            " ORDER BY created_at, rowid",
            (step_id,),
        ).fetchall()
    )
    return [dict(r) for r in rows]


def crash_events(w: World, task_id: str) -> list[str]:
    return [
        e["kind"]
        for e in w.call(w.core.events_for, "task", task_id)
        if e["kind"] in ("crash.first", "crash.second")
    ]


def drop_session(w: World, run_id: str, status: str | None = None) -> None:
    def go() -> None:
        with w.core.tx():
            w.core.conn.execute(
                "UPDATE runs SET session_id = NULL WHERE id = ?", (run_id,)
            )
            if status is not None:
                w.core.conn.execute(
                    "UPDATE runs SET status = ? WHERE id = ?", (status, run_id)
                )

    w.call(go)


def test_transient_crash_auto_retries_once(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        _, r = to_build(w, a, seen)
        fake = w.fake(r["runtime"])
        task_id = w.workflow()["task_id"]
        fail_run(w, r["id"], "crash", "ClosedResourceError()")
        run = w.call(w.core.get_run, r["id"])
        assert run.status == "running"
        assert pending_for(w, r["id"]) is None and w.question() is None
        assert [s.run_id for s, _ in fake.resumed] == [r["id"]]
        first = crash_events(w, task_id)
        fail_run(w, r["id"], "crash", "ClosedResourceError()")
        q = pending_for(w, r["id"])
        assert q is not None and q.kind == "failure"
        assert q.body["error_kind"] == "crash"
        assert [s.run_id for s, _ in fake.resumed] == [r["id"]]  # not again
        w.record(
            "1 crash -> resumed quietly; crash again -> the failure question",
            after_first=first,
            after_second=crash_events(w, task_id),
            question={"kind": q.kind, "actions": q.body["actions"]},
            attention=[[i["event_kind"], i["decision"]] for i in all_attention(w)],
        )
        write_world_artifact(w, ARTIFACT, "crash_resume")
    finally:
        w.stop()


def test_crash_without_a_session_restarts_instead_of_resuming(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        bstep, r = to_build(w, a, seen)
        fake = w.fake(r["runtime"])
        task_id = w.workflow()["task_id"]
        drop_session(w, r["id"])
        started = len(fake.started)
        fail_run(w, r["id"], "crash", "never_started")
        runs = w.wait(
            lambda: (
                (got := step_runs(w, bstep["id"]))[1:]
                and got[-1]["status"] == "running"
                and got
            ),
            "the restarted run",
        )
        old, new = runs
        assert old["status"] == "stopped" and new["id"] != old["id"]
        assert [s.run_id for s, _ in fake.started[started:]] == [new["id"]]
        assert fake.resumed == []  # restarted, never resumed
        assert pending_for(w, old["id"]) is None and w.question() is None
        assert w.step("build", "running")["run_id"] == new["id"]
        # The count is per (task, step): the restarted run's crash is the second.
        fail_run(w, new["id"], "crash", "ClosedResourceError()")
        q = pending_for(w, new["id"])
        assert q is not None and q.kind == "failure"
        # The restarted run still works: it is the step's run.
        w.record(
            "1 no session -> restarted as a new run; its crash -> the question",
            runs=[[x["status"]] for x in runs],
            crashes=crash_events(w, task_id),
            question=q.body["error_kind"],
        )
        write_world_artifact(w, ARTIFACT, "crash_restart")
    finally:
        w.stop()


def test_restart_before_session_restarts_the_run(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        bstep, r = to_build(w, a, seen)
        drop_session(w, r["id"], status="starting")
        w.restart()  # the daemon stopped before the session started
        runs = w.wait(
            lambda: (
                (got := step_runs(w, bstep["id"]))[1:]
                and got[-1]["status"] == "running"
                and got
            ),
            "the restarted run",
        )
        w.settle()
        assert runs[0]["status"] == "stopped"
        assert w.question() is None
        assert pending_for(w, runs[0]["id"]) is None
        assert pending_for(w, runs[-1]["id"]) is None
        assert w.fake(r["runtime"]).resumed == []
        run = w.call(records.run_for_step, w.core, bstep["id"])
        assert run.status == "running" and run.id == runs[-1]["id"]
        w.record(
            "1 a daemon restart before the session -> a new run, no question",
            runs=[x["status"] for x in runs],
            crashes=crash_events(w, w.workflow()["task_id"]),
        )
        write_world_artifact(w, ARTIFACT, "boot_restart")
    finally:
        w.stop()


# --- fix round 1 ----------------------------------------------------------------


def test_crash_while_a_decision_is_pending_resumes_and_asks_again(
    tmp_path, monkeypatch
):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        _, r = to_build(w, a, seen)
        old_task, old_q = _ask(w, r["id"])
        fail_run(w, r["id"], "crash", "ClosedResourceError()")
        assert w.call(w.core.get_question, old_q).status == "cancelled"
        w.wait(lambda: w.call(old_task.done), "the old request ended")
        assert w.call(w.core.get_run, r["id"]).status == "running"
        assert pending_for(w, r["id"]) is None and w.question() is None
        new_task, new_q = _ask(w, r["id"])  # the resumed run asks again
        assert new_q != old_q
        w.answer(new_q, {"answers": {DECISION: "409"}}, via="core")
        assert task_result(w, new_task, "the answer") == {"answers": {DECISION: "409"}}
        w.record(
            "1 crash with a decision pending -> cancelled; resumed run asks again",
            old=w.call(w.core.get_question, old_q).status,
            new=w.call(w.core.get_question, new_q).status,
            crashes=crash_events(w, w.workflow()["task_id"]),
        )
        write_world_artifact(w, ARTIFACT, "crash_with_question")
    finally:
        w.stop()


def _failing_test(name: str) -> dict[str, str]:
    return {f"tests/test_{name}.py": f"def test_{name}():\n    assert 1 == 2\n"}


class ChecksLoop:
    """Builds whose required check fails: each correction build commits
    `files` (a failing test, or the fix) and answers the validation packets."""

    def __init__(self, w: World) -> None:
        self.w, self.a, self.seen, self.n = w, Agents(w), set(), 0

    def first(self, files: dict[str, str]) -> None:
        _, brun = to_build(self.w, self.a, self.seen)
        self.a.build(brun, files={**CHANGE, **files}, message="queue: first")
        self.a.finish(brun)

    def correction(self, files: dict[str, str]) -> None:
        cstep, crun = open_run(self.w, "build", self.seen)
        assert cstep["purpose"] == "correction"
        cs = cstep["input"]["correction_set"]
        assert cs["source"] == "validation"
        self.n += 1
        self.a.build(
            crun,
            files={**files, "core/queue.py": QUEUE_PY + f"N = {self.n}\n"},
            message=f"queue: check fix {self.n}",
            addressed=[
                {"packet_id": p["ref"], "status": "fixed", "note": "tried"}
                for p in cs["packets"]
            ],
        )
        self.a.finish(crun)


def _streak_rows(w: World) -> list[list]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT packet_ref, first_cycle, last_cycle, seen FROM blocker_keys"
            " ORDER BY rowid"
        ).fetchall()
    )
    return [list(r) for r in rows]


def test_the_same_failing_check_three_cycles_in_a_row_stops(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        loop = ChecksLoop(w)
        loop.first(_failing_test("cap"))  # cycle 1
        loop.correction(_failing_test("cap"))  # cycle 2: the same failure
        w.settle()
        assert w.question() is None  # two in a row: still cycling
        loop.correction(_failing_test("cap"))  # cycle 3
        q = w.wait(w.question, "the stuck question")
        facts = stuck_facts(w, q)
        assert facts["error_kind"] == "stuck_repeat" and facts["rounds"] == 3
        assert facts["text"] == (
            "Stuck on the same issue after 3 rounds: The required check unit failed."
        )
        assert facts["interrupts"] == ["deliver.stuck_repeat"]
        assert _streak_rows(w) == [["c1", 1, 3, 3]]
        w.record("1 the same failing test 3 cycles in a row -> stuck", stuck=facts)
        write_world_artifact(w, ARTIFACT, "checks_streak")
    finally:
        w.stop()


def test_a_different_failing_check_keeps_cycling(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        loop = ChecksLoop(w)
        cap_ok = {"tests/test_cap.py": "def test_cap():\n    assert 1 == 1\n"}
        other_ok = {"tests/test_other.py": "def test_other():\n    assert 1 == 1\n"}
        loop.first(_failing_test("cap"))  # cycle 1: test_cap fails
        loop.correction({**cap_ok, **_failing_test("other")})  # 2: test_other
        loop.correction({**other_ok, **_failing_test("cap")})  # 3: test_cap (reset)
        w.settle()
        assert w.question() is None
        assert w.workflow()["cycles_used"] == 3
        rows = _streak_rows(w)
        assert [r[3] for r in rows] == [1, 1, 1], rows  # no streak
        w.record("1 cap, other, cap: a different failure resets", keys=rows)
        write_world_artifact(w, ARTIFACT, "checks_reset")
    finally:
        w.stop()


def test_the_same_failing_check_twice_keeps_cycling(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        loop = ChecksLoop(w)
        loop.first(_failing_test("cap"))  # cycle 1
        loop.correction(_failing_test("cap"))  # cycle 2: the same failure
        w.settle()
        assert w.question() is None
        fixed = {"tests/test_cap.py": "def test_cap():\n    assert 1 == 1\n"}
        loop.correction(fixed)  # the check passes: on to review
        open_run(w, "review", loop.seen)
        assert _streak_rows(w) == [["c1", 1, 2, 2]]
        w.record("1 the same failure twice -> fixed -> review", keys=_streak_rows(w))
        write_world_artifact(w, ARTIFACT, "checks_twice")
    finally:
        w.stop()


def _to_stuck(w: World) -> dict:
    loop = Loop(w)
    loop.first_build()
    assert review_corrections(loop, [P5]) is None
    q = review_corrections(loop, [P5])
    assert q is not None and q["body"]["error_kind"] == "stuck_repeat"
    return q


def test_stuck_question_manual_and_cancel(tmp_path, monkeypatch):
    out = {}
    for action, status in (("manual", "manual"), ("cancel", "cancelled")):
        (tmp_path / action).mkdir()
        w = World(tmp_path / action, monkeypatch)
        w.start()
        try:
            q = _to_stuck(w)
            r = w.answer(q["id"], {"action": action})
            assert r.status_code == 200, r.text
            w.wait(lambda w=w, s=status: w.workflow()["status"] == s, status)
            w.settle()
            assert w.prs() == [] and w.step("build", "running") is None
            task = w.api("GET", f"/api/tasks/{w.workflow()['task_id']}").json()
            out[action] = [w.workflow()["status"], task["status"]]
        finally:
            w.stop()
    assert out == {"manual": ["manual", "draft"], "cancel": ["cancelled", "cancelled"]}
    w.record("1 stuck -> manual / cancel", outcomes=out)
    write_world_artifact(w, ARTIFACT, "stuck_answers")
