"""P2c Task 6: a helper's usage counts against its parent's budget.

One artifact, `p2c_budget`, one world per test.

Ways it can fail, written before the code:
1. the cap sums only the task's own runs: a parent at 3k tokens with a helper
   at 8k runs on (11k of a 10k cap) and the helper pushes past the cap;
2. the helper is not stopped first: the parent's cap question is raised while
   the helper still runs, or the helper gets its OWN cap question;
3. the stopped helper is not failed with `parent budget reached`, or the
   parent is not told (it would wait forever);
4. after the helper stops, the parent's usual cap path is skipped (no question)
   or asks twice;
5. the roll-up eats the child's own numbers: the child's usage rows and
   totals must stay its own (report and digest read them);
6. a helper that adds no usage moves the parent's numbers, or trips a cap the
   parent is under;
7. (fix round 1) a request from a parent already over a cap is started anyway
   (a child task, a run, more spend) instead of refused at decide time;
8. a helper child raises its OWN cap question when the parent was extended
   past the base cap: only the parent's rolled-up cap may stop a helper;
9. the cap question's top runs do not tell a helper's run from the parent's.
"""

from switchboard.core import usage
from switchboard.runtimes.base import UsageSample
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.p2c_harness import HelperWorld
from tests.e2e.test_p2c_helpers import CHANGE, _child_run, _commit, _plain_run, _row

ARTIFACT = "p2c_budget"
CAP = 10_000


def report(w: HelperWorld, run_id: str, tokens: int, cost: float) -> None:
    """The fake Claude CLI's turn result: one running total for the run
    (031 Task 14: from the deleted test_m4r_usage_caps)."""
    sample = UsageSample(
        segment=f"{run_id}:s-1", seq=1, kind="running_total",
        input_tokens=tokens, output_tokens=0, cache_read_tokens=0,
        cache_write_tokens=0, reasoning_tokens=0, cost_usd=cost,
    )  # fmt: skip
    w.call(w.fake("claude").report_usage, run_id, sample)


def _budget(w: HelperWorld, task_id: str) -> usage.Budget:
    return w.call(usage.budget, w.core, task_id, w.config.settings.budget)


def _own(w: HelperWorld, task_id: str) -> dict:
    [row] = w.rows(
        "SELECT tokens, cost_usd FROM task_budgets WHERE task_id = ?", task_id
    )
    return {"tokens": row["tokens"], "cost_usd": round(row["cost_usd"], 4)}


def test_helper_usage_counts_against_parent(tmp_path, monkeypatch):
    w = HelperWorld(tmp_path, monkeypatch)
    w.edit_settings(budget={"max_task_tokens": CAP})
    w.start()
    w.manager.cap_interrupt_seconds = 10.0
    try:
        run = _plain_run(w, "Budget parent")
        rid, ptask = run["id"], run["task_id"]
        _commit(w, run)
        call = w.request_task(rid, "review", "review the change")
        w.wait(lambda: w.helpers() and _row(w)["state"] == "running", "the helper")
        child = _child_run(w, _row(w))
        report(w, rid, 3_000, 0.03)
        report(w, child["id"], 5_000, 0.05)
        assert w.tick(seconds=30) == []
        # 8k of 10k together: nothing happens yet.
        assert _row(w)["state"] == "running"
        assert _budget(w, ptask).tokens == 8_000
        w.record(
            "parent 3k + helper 5k is under the 10k cap: nothing stops",
            parent_budget_tokens=_budget(w, ptask).tokens,
            helper_state=_row(w)["state"],
        )

        report(w, child["id"], 8_000, 0.08)  # the helper alone: 8k < 10k
        w.tick(seconds=30)
        w.wait(lambda: w.call(call.done), "the parent told")
        answer = w.call(call.result)
        row = _row(w)
        assert (row["state"], row["reason"]) == ("failed", "parent budget reached")
        assert answer == (
            "Helper review ended failed (parent budget reached); continue without it."
        )
        assert _child_run(w, row)["status"] == "stopped"
        assert w.rows("SELECT 1 FROM questions WHERE run_id = ?", child["id"]) == [], (
            "the helper got its own cap question"
        )
        w.record(
            "11k together passes the cap: helper stopped first, parent told",
            row={"state": row["state"], "reason": row["reason"]},
            answer=answer,
            child_run=_child_run(w, row)["status"],
            child_own_numbers=_own(w, row["child_task_id"]),
            parent_own_numbers=_own(w, ptask),
            parent_budget_tokens=_budget(w, ptask).tokens,
        )

        # Then the parent's usual cap path: one run question, once.
        w.tick(seconds=30)
        w.tick(seconds=30)
        qs = w.rows("SELECT * FROM questions WHERE run_id = ?", rid)
        assert len(qs) == 1, qs
        body = w.api("GET", f"/api/questions/{qs[0]['id']}").json()["body"]
        assert body["error_kind"] == "budget"
        assert body["cap"] == {"kind": "tokens", "used": 11_000, "cap": CAP}
        assert body["actions"] == ["retry", "stop"]
        top = [(t["run_id"] == child["id"], t["tokens"]) for t in body["top_runs"]]
        assert top == [(True, 8_000), (False, 3_000)]
        assert [t["step_kind"] for t in body["top_runs"]] == ["helper:review", None]
        w.record(
            "the parent's own cap question follows, once, counting the helper",
            cap=body["cap"],
            actions=body["actions"],
            top_runs_tokens=[t[1] for t in top],
            top_runs_step_kinds=[t["step_kind"] for t in body["top_runs"]],
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "helper_usage")


def test_helper_without_usage_adds_nothing(tmp_path, monkeypatch):
    w = HelperWorld(tmp_path, monkeypatch)
    w.edit_settings(budget={"max_task_tokens": CAP})
    w.start()
    try:
        run = _plain_run(w, "Quiet parent")
        rid, ptask = run["id"], run["task_id"]
        _commit(w, run, CHANGE)
        report(w, rid, 9_000, 0.09)
        before = _budget(w, ptask)
        w.request_task(rid, "review", "a helper that uses no model")
        w.wait(lambda: w.helpers() and _row(w)["state"] == "running", "the helper")
        w.tick(minutes=2)
        after = _budget(w, ptask)
        assert (after.tokens, after.cost_usd) == (before.tokens, before.cost_usd)
        assert after.minutes >= before.minutes  # agent time may tick; tokens do not
        assert _row(w)["state"] == "running"
        assert w.rows("SELECT 1 FROM questions WHERE run_id = ?", rid) == []
        w.record(
            "a helper with no usage leaves the parent's tokens and cost as they were",
            tokens=[before.tokens, after.tokens],
            helper_state=_row(w)["state"],
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "no_usage")


def test_parent_over_cap_is_refused_at_decide_time(tmp_path, monkeypatch):
    w = HelperWorld(tmp_path, monkeypatch)
    w.edit_settings(budget={"max_task_tokens": CAP})
    w.start()
    try:
        run = _plain_run(w, "Over cap parent")
        rid, ptask = run["id"], run["task_id"]
        _commit(w, run)
        report(w, rid, 10_500, 0.1)  # over the cap, before any tick looked
        spend = w.rows("SELECT COUNT(*) AS n FROM run_usage")[0]["n"]
        tasks = w.rows("SELECT COUNT(*) AS n FROM tasks")[0]["n"]
        runs = w.rows("SELECT COUNT(*) AS n FROM runs")[0]["n"]
        answers = {}
        for kind in ("review", "research", "test", "implement"):
            answers[kind] = w.request(rid, kind, f"a {kind} please")
        rows = [
            (h["kind"], h["state"], h["reason"], h["child_task_id"])
            for h in w.helpers()
        ]
        assert rows == [
            (k, "refused", "parent_budget", None)
            for k in ("review", "research", "test", "implement")
        ]
        assert set(answers.values()) == {
            "The task is at its budget cap; continue without a helper."
        }
        assert w.rows("SELECT COUNT(*) AS n FROM tasks")[0]["n"] == tasks
        assert w.rows("SELECT COUNT(*) AS n FROM runs")[0]["n"] == runs
        assert w.rows("SELECT COUNT(*) AS n FROM run_usage")[0]["n"] == spend
        assert _budget(w, ptask).tokens == 10_500
        w.record(
            "a parent over its cap is refused for every kind: no child, run or spend",
            rows=[list(r[:3]) for r in rows],
            answer=next(iter(answers.values())),
            new_tasks=0,
            new_runs=0,
            new_usage_rows=0,
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "refused_over_cap")


def test_helper_never_raises_its_own_cap_question(tmp_path, monkeypatch):
    w = HelperWorld(tmp_path, monkeypatch)
    w.edit_settings(budget={"max_task_tokens": CAP})
    w.start()
    try:
        run = _plain_run(w, "Extended parent")
        rid, ptask = run["id"], run["task_id"]
        _commit(w, run)
        # The operator extended the parent by 5k earlier: its cap is 15k.
        w.call(
            lambda: w.core.conn.execute(
                "INSERT INTO budget_extensions (id, task_id, kind, amount, by,"
                " created_at) VALUES ('bx_t6', ?, 'tokens', 5000, 'user', ?)",
                (ptask, w.core.now()),
            )
        )
        w.request_task(rid, "review", "review it")
        w.wait(lambda: w.helpers() and _row(w)["state"] == "running", "the helper")
        child = _child_run(w, _row(w))
        report(w, rid, 1_000, 0.01)
        report(w, child["id"], 12_000, 0.12)  # over the BASE cap, under 15k
        w.tick(minutes=1)
        assert _row(w)["state"] == "running"
        assert w.rows("SELECT 1 FROM questions WHERE run_id = ?", child["id"]) == []
        assert _child_run(w, _row(w))["status"] != "failed"
        assert _budget(w, ptask).cap_tokens == 15_000
        w.record(
            "extended parent: a helper over the base cap runs on, no own question",
            parent_cap=_budget(w, ptask).cap_tokens,
            parent_used=_budget(w, ptask).tokens,
            helper_state=_row(w)["state"],
            helper_questions=0,
        )
        report(w, child["id"], 15_000, 0.15)  # 16k together: the parent's cap
        w.tick(seconds=30)
        w.wait(lambda: _row(w)["state"] == "failed", "the helper stopped")
        assert _row(w)["reason"] == "parent budget reached"
        w.record(
            "past the parent's rolled-up cap the helper is stopped",
            state=_row(w)["state"],
            reason=_row(w)["reason"],
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "no_own_question")
