"""M4R Task 12: caps (spec §7.3, §7.4; R12-R15, F13, F14).

A task's agent time, tokens and cost are checked against its caps every tick
for a task with a running run, and in `_start_agent_step` before any agent
step starts. Reaching a cap interrupts the run, stops it and asks ONE
question: a delivery step gets the workflow cap question (Extend / Publish
draft / Take over / Cancel), a manual run a run question (Extend / Stop).
Extend adds a `budget_extensions` row and restarts from a checkpoint (Task
9's restart path). The daemon is M4's (`World`, FakeRuntime workers);
usage reaches Core the way the runtimes send it (`report_usage`), and the
tick is driven by the test on the scripted clock (the background tick is
parked), except where a test pins the daemon's own tick.

Ways it can fail, written down before the code:

Stopping (R15, F14)
1. A silent stop: the run is stopped and the step left open (or the run
   left `running` past the cap), or the step failed with no question; or
   the step `failed` and its question are separate writes, so a crash
   between them leaves one without the other. Expected: interrupt, wait
   for the turn (at most `cap_interrupt_seconds`), stop with
   `error_kind="budget"`, then step `failed` + the cap question +
   `task_budgets.cap_question_id` + `budget.cap_reached` in one
   transaction (an injected failure inside it: none of them lands, and the
   workflow still asks, as for any stopped run).
2. Two questions: a run question (M4's `failed`) beside the workflow one,
   a second cap question on the next tick, or a second one when another
   cap kind is reached while the first is pending (its body must not
   change either).
3. The interrupted turn's end (`turn_finished`) is read as the step's
   output, so the delivery moves on past the cap.
4. The body is stale or wrong: it must name the cap reached, used and
   allowed (after the interrupted turn's last usage), the top runs by
   tokens, `labels: budget`, and Extend's amount.
5. `publish_draft` offered with no candidate, or missing with one; applied,
   it must publish the latest candidate as a draft, exactly as M4's cycle
   cap does, the publish step naming THIS question, the PR body saying the
   budget cap (not "correction cycles") stopped it.

Extend
6. Extend adds the wrong amount (50% of the setting instead of the
   effective cap: the second extension adds 50% of the extended cap), no
   `budget_extensions` row, no `budget.extended`, or leaves
   `cap_question_id` set; the restart resumes the capped session, or
   starts without the checkpoint, or loses the lineage.
7. An extension of a cap the operator turned off (0) turns it back on.
8. A malformed `extend` plan entry is applied (refused before the
   compare-and-set, like any planned action).

What is counted
9. Agent time counts time waiting on the plan gate (10 hours there with 20
   agent-minutes must not ask), or misses 180 agent-minutes of running.
10. Unknown (Codex, unpriced) cost trips the cost cap, or the question
    hides that the cost is incomplete. Expected: the cap applies to the
    known part; the body says "cost incomplete: Codex unpriced".
11. Caps set to 0 ever ask.

At a step start
12. A step that would start over a cap starts (a run, a workspace or a
    capacity reservation is created) instead of asking; its Extend is a
    plain retry (nothing ran, nothing to restart from).

Manual runs
13. A manual run over a cap keeps running, gets no question, or a
    question whose `retry` resumes the capped session without extending;
    `stop` loses the worktree. The daemon's own tick never checks caps.

Telling the operator's tools
14. The `cap_reached` event hooks never fire, or fire with anything but
    Switchboard's facts (the cap kind as the cause).

No silent stop (F14) is asserted after every stop above: a pending
question or a new open step exists.
"""

import json
import math
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

import switchboard.app as app_module
from switchboard.core import caps, usage
from switchboard.runtimes.base import UsageSample
from switchboard.workflow import engine as engine_mod
from switchboard.workflow import prompting, records
from tests.e2e.m4_harness import (
    CHANGE,
    Agents,
    World,
    open_run,
    packet,
    pr_body_lines,
    to_build,
)

SECRET = "AGENT-SAID-THIS-SECRET"
TIGHT = {
    "max_task_minutes": 180,
    "max_task_tokens": 1000,
    "max_task_cost_usd": 5.0,
    "extend_percent": 50,
}


# --- helpers ------------------------------------------------------------------------


def world(tmp_path, monkeypatch, budget: dict | None = None, *, tick=False) -> World:
    """M4's world with `budget:` in switchboard.yaml; the daemon's own tick
    parked unless `tick` (the test drives it)."""
    w = World(tmp_path, monkeypatch)
    path = w.cfg / "switchboard.yaml"
    doc = yaml.safe_load(path.read_text())
    doc["budget"] = dict(TIGHT if budget is None else budget)
    path.write_text(yaml.safe_dump(doc))
    if not tick:
        monkeypatch.setattr(app_module, "TICK_SECONDS", 3600)
    w.start()
    w.manager.cap_interrupt_seconds = 0.2
    return w


async def report(
    w: World, rid: str, *, tokens: int = 0, cost: float | None = 0.0
) -> None:
    """On the daemon's loop: the run's runtime reports usage as Claude does,
    running totals of one segment per run, growing by `tokens` (and `cost`;
    None: unpriced, as Codex reports it)."""
    spent = w.__dict__.setdefault("_spent", {})
    seq, total, dollars = spent.get(rid, (0, 0, 0.0))
    seq, total = seq + 1, total + tokens
    dollars = None if cost is None else (dollars or 0.0) + cost
    spent[rid] = (seq, total, dollars)
    sample = UsageSample(
        segment=f"{rid}:seg",
        seq=seq,
        kind="running_total",
        input_tokens=total,
        output_tokens=0,
        cache_read_tokens=0,
        cache_write_tokens=0,
        reasoning_tokens=0,
        cost_usd=dollars,
    )
    await w.fake(w.core.get_run(rid).runtime).report_usage(rid, sample)


def spend(
    w: World, run: dict | str, *, tokens: int = 0, cost: float | None = 0.0
) -> None:
    """`report` from the test's thread."""
    rid = run if isinstance(run, str) else run["id"]
    w.call(report, w, rid, tokens=tokens, cost=cost)


def tick(w: World, seconds: float = 0.0, n: int = 1) -> list[str]:
    """`n` daemon ticks, the clock `seconds` further each time: agent time,
    then the caps (the order of `app.tick_forever`)."""

    async def go() -> list[str]:
        acted: list[str] = []
        for _ in range(n):
            w.clock.advance(timedelta(seconds=seconds))
            usage.add_agent_seconds(w.core, w.core.clock())
            acted += await w.engine.check_budgets()
        return acted

    out = w.call(go)
    w.settle()
    return out


def task_id(w: World) -> str:
    return w.workflow()["task_id"]


def budget_row(w: World, tid: str) -> dict:
    row = w.call(
        lambda: w.core.conn.execute(
            "SELECT * FROM task_budgets WHERE task_id = ?", (tid,)
        ).fetchone()
    )
    return dict(row)


def extensions(w: World, tid: str) -> list[dict]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT * FROM budget_extensions WHERE task_id = ? ORDER BY rowid", (tid,)
        ).fetchall()
    )
    return [dict(r) for r in rows]


def task_events(w: World, tid: str, kind: str) -> list[dict]:
    return [e for e in w.call(w.core.events_for, "task", tid) if e["kind"] == kind]


def run_statuses(w: World, run_id: str) -> list[tuple]:
    return [
        (e.get("status"), e.get("error_kind"))
        for e in w.call(w.core.events_for, "run", run_id)
        if e["kind"] == "run.status"
    ]


def workflow_questions(w: World) -> list[dict]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT id, status, body_json FROM workflow_questions"
            " WHERE workflow_id = ? ORDER BY rowid",
            (w._wf(),),
        ).fetchall()
    )
    return [{**dict(r), "body": json.loads(r["body_json"])} for r in rows]


def not_silent(w: World) -> None:
    """F14: after a stop, the operator has a question or work goes on."""
    pending = w.question()
    open_steps = [s for s in w.steps() if s["state"] in records.OPEN_STATES]
    assert pending is not None or open_steps, "a silent stop"


def budget_of(w: World, tid: str) -> usage.Budget:
    return w.call(usage.budget, w.core, tid, w.config.settings.budget)


def hook_spy(w: World, monkeypatch) -> list[tuple[str, str, dict]]:
    """Records what reaches Task 11's `engine.hooks.fire_event` (then lets
    it through): (event, task id, the facts it was given)."""
    fired: list[tuple[str, str, dict]] = []
    hooks = w.engine.hooks
    real = hooks.fire_event

    def spy(event, task, **kwargs):
        fired.append((event, task.id, kwargs))
        real(event, task, **kwargs)

    monkeypatch.setattr(hooks, "fire_event", spy)
    return fired


def interrupt_ends_turn(w: World, monkeypatch, *, tokens: int = 0) -> list[str]:
    """The fake Claude's interrupt ends the turn the way the CLI does: the
    turn's last usage message, then its result (on the loop: `report`)."""
    fake = w.fake("claude")
    seen: list[str] = []

    async def interrupt(run_id: str) -> None:
        seen.append(run_id)
        if tokens:
            await report(w, run_id, tokens=tokens)
        await w.manager.turn_finished(run_id, "interrupted")

    monkeypatch.setattr(fake, "interrupt", interrupt)
    return seen


# --- 1-4: tokens over the cap mid-run --------------------------------------------


def test_tokens_over_the_cap_mid_run_interrupt_stop_one_question(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        a, seen = Agents(w), set()
        bstep, brun = to_build(w, a, seen)
        tid = task_id(w)
        fired = hook_spy(w, monkeypatch)
        w.call(w.manager.message, brun["id"], f"Working on it {SECRET}")
        spend(w, brun, tokens=600, cost=0.1)
        assert tick(w) == []
        assert w.question() is None and w.run_of(bstep)["status"] == "running"

        interrupted = interrupt_ends_turn(w, monkeypatch, tokens=50)
        spend(w, brun, tokens=600, cost=0.1)  # 1200 of 1000
        assert tick(w) == [tid]

        # (1) interrupted, then stopped with error_kind budget, session closed
        assert interrupted == [brun["id"]]
        run = w.run_of(bstep)
        assert run["status"] == "stopped"
        assert ("stopped", "budget") in run_statuses(w, brun["id"])
        assert brun["id"] in w.fake("claude").closed
        # (3) the interrupted turn's end was not read as the build's output
        step = next(s for s in w.steps() if s["id"] == bstep["id"])
        assert step["state"] == "failed" and "budget" in (step["error"] or "")
        assert w.call(records.candidates_of, w.core, w.wf_id) == []
        assert [s["kind"] for s in w.steps()] == ["plan", "plan_gate", "build"]
        # (2) one question, a workflow one; no run question
        q = w.question()
        assert q is not None and q["kind"] == "failure"
        assert w.call(w.core.pending_question_for, brun["id"]) is None
        body = q["body"]
        # (4) the body: the cap, used after the turn's last usage, top runs
        assert body["error_kind"] == "budget" and body["labels"] == "budget"
        assert body["cap"] == {"kind": "tokens", "used": 1250, "cap": 1000}
        assert body["reached"] == "run"
        # (5) no candidate yet: no publish_draft
        assert body["actions"] == ["extend_budget", "manual", "cancel"]
        assert body["extend"] == {"kind": "tokens", "amount": 500, "percent": 50}
        [top] = body["top_runs"]
        assert top["run_id"] == brun["id"] and top["step_kind"] == "build"
        assert top["tokens"] == 1250 and top["account"] == brun["account"]
        assert body["budget"]["tokens"] == {"used": 1250, "cap": 1000, "extended": 0}
        assert body["budget"]["cost_complete"] is True and body["cost_note"] is None
        assert "token cap" in body["detail"] and SECRET not in json.dumps(body)
        entry = body["plan"]["extend_budget"]
        assert (entry["next"], entry["purpose"]) == ("build", "restart")
        assert entry["extend"] == {"kind": "tokens", "amount": 500}
        restart = entry["input"]["restart"]
        assert restart["cause"] == "budget" and restart["lineage"] == bstep["id"]
        assert restart["of"] == bstep["id"] and restart["run_id"] == brun["id"]
        # one write: the question id, the event
        assert budget_row(w, tid)["cap_question_id"] == q["id"]
        # (`kind` in an event's data would be its own kind: `cap_kind`)
        [reached] = task_events(w, tid, "budget.cap_reached")
        assert (reached["cap_kind"], reached["used"], reached["cap"]) == (
            "tokens",
            1250,
            1000,
        )
        assert reached["question_id"] == q["id"] and reached["run_id"] == brun["id"]
        # (14) the cap_reached event hooks: Switchboard's facts only
        [(_, fired_tid, facts)] = [f for f in fired if f[0] == "cap_reached"]
        assert fired_tid == tid and facts["cause"] == "tokens"
        assert facts["step"].id == bstep["id"] and facts["run_id"] == brun["id"]
        assert facts["workflow_id"] == w.wf_id
        # (2) the next ticks ask nothing more
        assert tick(w, 30, n=3) == []
        assert [x["id"] for x in workflow_questions(w)][-1] == q["id"]
        assert len([x for x in workflow_questions(w) if x["status"] == "pending"]) == 1
        assert interrupted == [brun["id"]]
        not_silent(w)
    finally:
        w.stop()


def test_the_failed_step_and_the_cap_question_are_one_write(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        a, seen = Agents(w), set()
        bstep, brun = to_build(w, a, seen)
        tid = task_id(w)
        real = caps.reached_tx

        def broken(*args, **kwargs):
            real(*args, **kwargs)
            raise RuntimeError("the daemon died here")

        monkeypatch.setattr(caps, "reached_tx", broken)
        spend(w, brun, tokens=1200)
        tick(w)  # the default fake never ends the turn: the wait runs out
        assert brun["id"] in w.fake("claude").interrupted
        # (1) neither the failed step nor the cap question landed
        assert all(
            x["body"].get("error_kind") != "budget" for x in workflow_questions(w)
        )
        assert budget_row(w, tid)["cap_question_id"] is None
        assert task_events(w, tid, "budget.cap_reached") == []
        # the run is stopped, so the workflow asks as for any stopped run
        assert w.run_of(bstep)["status"] == "stopped"
        q = w.wait(w.question, "the stopped run's question")
        assert q["body"]["error_kind"] == "run_stopped"
        not_silent(w)
    finally:
        w.stop()


# --- 6, 7: Extend -------------------------------------------------------------------


def test_extend_adds_half_the_effective_cap_and_restarts_from_a_checkpoint(
    tmp_path, monkeypatch
):
    w = world(tmp_path, monkeypatch)
    try:
        a, seen = Agents(w), set()
        bstep, brun = to_build(w, a, seen)
        tid = task_id(w)
        ws = a.workspace(brun)
        (ws / "notes.txt").write_text("half done\n")
        w.call(w.manager.message, brun["id"], f"Halfway there {SECRET}")
        w.call(w.manager.tool_use, brun["id"], "Bash", {"command": "pytest -q"})
        spend(w, brun, tokens=1200)
        tick(w)
        q = w.question()
        assert q["body"]["cap"]["kind"] == "tokens"
        fake = w.fake("claude")
        started, resumed = len(fake.started), len(fake.resumed)

        r = w.answer(q["id"], {"action": "extend_budget"})
        assert r.status_code == 200, r.text

        # (6) one row: half the cap; the event; the question id cleared
        [ext] = extensions(w, tid)
        assert (ext["kind"], ext["amount"], ext["question_id"]) == (
            "tokens",
            500,
            q["id"],
        )
        assert ext["by"] == "user"
        [extended] = task_events(w, tid, "budget.extended")
        assert extended["cap_kind"] == "tokens" and extended["amount"] == 500
        assert extended["cap"] == 1500 and extended["question_id"] == q["id"]
        assert budget_row(w, tid)["cap_question_id"] is None
        assert budget_of(w, tid).cap_tokens == 1500
        # the restart: a fresh session, the checkpoint, the lineage kept
        rstep, rrun = open_run(w, "build", seen)
        assert rstep["purpose"] == "restart"
        assert rstep["input"]["restart"]["lineage"] == bstep["id"]
        assert rstep["input"]["restart"]["cause"] == "budget"
        assert rstep["input"]["template"] == "restart-v1"
        assert len(fake.started) == started + 1 and len(fake.resumed) == resumed
        spec, prompt = fake.started[-1]
        assert spec.run_id == rrun["id"] and spec.session_id is None
        assert Path(spec.cwd).resolve() == ws.resolve()
        assert prompt.startswith("You are a fresh session restarting a step")
        assert prompting.STALL_CAUSES["budget"] in prompt
        assert "1,000" in prompt.split("<<<DATA", 1)[0]  # Core's cap line
        assert SECRET in prompt.split("<<<DATA previous_session_untrusted")[1]
        assert "notes.txt" in prompt  # the diff (git status)
        assert w.question() is None

        # (6) the second cap: 50% of the extended cap (1500 -> +750)
        spend(w, rrun, tokens=400)  # 1600 of 1500
        tick(w)
        q2 = w.question()
        assert q2["body"]["cap"] == {"kind": "tokens", "used": 1600, "cap": 1500}
        assert q2["body"]["extend"]["amount"] == 750
        entry = q2["body"]["plan"]["extend_budget"]
        assert entry["input"]["restart"]["lineage"] == bstep["id"]
        assert entry["input"]["restart"]["of"] == rstep["id"]
        r = w.answer(q2["id"], {"action": "extend_budget"})
        assert r.status_code == 200, r.text
        assert [e["amount"] for e in extensions(w, tid)] == [500, 750]
        assert budget_of(w, tid).cap_tokens == 2250
        r3step, r3run = open_run(w, "build", seen)
        assert r3step["input"]["restart"]["lineage"] == bstep["id"]

        # (7) the operator turns the token cap off: the extensions never
        # turn it back on
        path = w.cfg / "switchboard.yaml"
        doc = yaml.safe_load(path.read_text())
        doc["budget"]["max_task_tokens"] = 0
        path.write_text(yaml.safe_dump(doc))
        w.restart()
        w.manager.cap_interrupt_seconds = 0.2
        b = budget_of(w, tid)
        assert b.cap_tokens is None and b.extended_tokens == 1250
        spend(w, r3run, tokens=10_000_000)
        assert tick(w) == []
        assert w.question() is None
        assert w.run_of(r3step)["status"] == "running"
        not_silent(w)
    finally:
        w.stop()


def test_a_malformed_extend_entry_is_refused():
    good = {"next": "build", "purpose": "restart", "input": {}}
    engine_mod._check_entry(
        "extend_budget", {**good, "extend": caps.extend_entry("tokens", 500)}
    )
    for bad in (
        {"kind": "bogus", "amount": 5},
        {"kind": "tokens", "amount": -1},
        {"kind": "tokens", "amount": 0},
        {"kind": "tokens", "amount": math.nan},
        {"kind": "tokens", "amount": True},
        {"kind": "minutes"},
        "tokens",
    ):
        with pytest.raises(ValueError):
            engine_mod._check_entry("extend_budget", {**good, "extend": bad})


# --- 9: agent time ------------------------------------------------------------------


def test_agent_time_counts_running_only_not_the_plan_gate(tmp_path, monkeypatch):
    w = world(
        tmp_path,
        monkeypatch,
        {"max_task_minutes": 180, "max_task_tokens": 0, "max_task_cost_usd": 0},
    )
    try:
        a, seen = Agents(w), set()
        w.admit("Queue answers 409", "Make POST /queue on a locked task answer 409.")
        tid = task_id(w)
        _, prun = open_run(w, "plan", seen)
        tick(w)  # the first tick only sets the baseline
        assert tick(w, 30, n=40) == []  # 20 agent-minutes of planning
        a.plan(prun)
        a.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        assert tick(w, 30, n=1200) == []  # 10 hours on the gate
        assert budget_row(w, tid)["agent_seconds"] == 1200.0
        assert w.question()["id"] == gate["id"]
        r = w.answer(gate["id"], {"action": "approve"})
        assert r.status_code == 200, r.text
        bstep, _ = open_run(w, "build", seen)
        assert tick(w, 30, n=319) == []  # 179.5 agent-minutes
        assert w.question() is None
        assert tick(w, 30) == [tid]  # 180
        q = w.question()
        assert q["body"]["cap"] == {"kind": "minutes", "used": 180.0, "cap": 180.0}
        assert q["body"]["extend"] == {"kind": "minutes", "amount": 90, "percent": 50}
        assert "agent-time cap" in q["body"]["detail"]
        assert w.run_of(bstep)["status"] == "stopped"
        not_silent(w)
    finally:
        w.stop()


# --- 12, 2, 5: a step that would start over a cap -----------------------------------


def test_a_review_that_would_start_over_the_cap_asks_and_a_second_cap_waits(
    tmp_path, monkeypatch
):
    w = world(tmp_path, monkeypatch)
    try:
        a, seen = Agents(w), set()
        _, brun = to_build(w, a, seen)
        tid = task_id(w)
        spend(w, brun, tokens=1200, cost=0.5)  # no tick: the build finishes
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(brun)
        q = w.wait(w.question, "the cap question at the review's start")
        rstep = w.step("review")
        # (12) the review did not start: no run, no workspace, no reservation
        assert rstep["state"] == "failed" and q["body"]["cap"]["kind"] == "tokens"
        assert w.run_of(rstep) is None and rstep["workspace_id"] is None
        assert w.call(w.core.held_reservation, tid) is None
        assert len(w.fake("codex").started) == 0
        body = q["body"]
        assert body["reached"] == "start"
        assert body["actions"] == ["extend_budget", "publish_draft", "manual", "cancel"]
        entry = body["plan"]["extend_budget"]
        assert (entry["next"], entry["purpose"]) == ("review", "retry")
        assert entry["input"]["retry_of"] == rstep["id"]
        # (5) publish_draft: M4's entry, naming this question
        cand = w.call(records.latest_candidate, w.core, w.wf_id)
        draft = body["plan"]["publish_draft"]
        assert (draft["next"], draft["purpose"]) == ("publish", "initial")
        assert draft["input"]["cap_question"] == q["id"]
        assert draft["input"]["candidate_id"] == cand.id
        assert draft["input"]["not_approved"] is True
        assert draft["input"]["budget_cap"] == "tokens"
        labels = [
            b["text"] for row in w.telegram.sent[-1].get("buttons") or [] for b in row
        ]
        assert "Publish draft (not approved)" in labels and "Take over" in labels
        not_silent(w)

        # (2) a second cap kind while it is pending: nothing new, same body
        spend(w, brun, cost=5.5)  # the build's late result: cost 6.0 of 5.0
        assert tick(w, 30, n=2) == []
        w.call(w.engine.advance, w.wf_id)
        assert [x["id"] for x in workflow_questions(w) if x["status"] == "pending"] == [
            q["id"]
        ]
        assert w.question()["body"] == body
        both = budget_of(w, tid)
        assert both.tokens >= both.cap_tokens and both.cost_usd >= both.cap_cost_usd
        assert len(task_events(w, tid, "budget.cap_reached")) == 1

        # Extend the tokens: the retried review meets the cost cap at its
        # start, and asks about that one now
        r = w.answer(q["id"], {"action": "extend_budget"})
        assert r.status_code == 200, r.text
        q2 = w.wait(w.question, "the cost cap question")
        assert q2["id"] != q["id"] and q2["body"]["cap"]["kind"] == "cost_usd"
        assert q2["body"]["cap"]["used"] == pytest.approx(6.0)
        assert w.step("review")["purpose"] == "retry"
        r = w.answer(q2["id"], {"action": "extend_budget"})  # 5.0 -> 7.5
        assert r.status_code == 200, r.text
        _, rvrun = open_run(w, "review", seen)
        assert rvrun["runtime"] == "codex" and w.question() is None
        assert [e["kind"] for e in extensions(w, tid)] == ["tokens", "cost_usd"]
    finally:
        w.stop()


# --- 10, 5: unknown cost; publish_draft ------------------------------------------


def test_unpriced_codex_cost_never_trips_the_cost_cap_and_draft_publishes(
    tmp_path, monkeypatch
):
    w = world(
        tmp_path,
        monkeypatch,
        {"max_task_minutes": 0, "max_task_tokens": 0, "max_task_cost_usd": 2.0},
    )
    try:
        a, seen = Agents(w), set()
        _, brun = to_build(w, a, seen)
        tid = task_id(w)
        spend(w, brun, tokens=1000, cost=1.0)
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(brun)
        _, rrun = open_run(w, "review", seen)
        assert rrun["runtime"] == "codex"
        # (10) Codex reports tokens and no cost: unknown, never counted
        spend(w, rrun, tokens=50_000_000, cost=None)
        assert tick(w) == []
        b = budget_of(w, tid)
        assert b.cost_complete is False and b.cost_usd == pytest.approx(1.0)
        a.review(
            rrun,
            verdict="corrections_required",
            packets=[packet("p1", "core/queue.py", (1, 2), "Handle the 404 case.")],
        )
        a.finish(rrun)
        cstep, crun = open_run(w, "build", seen)
        assert cstep["purpose"] == "correction"
        spend(w, crun, tokens=10, cost=1.5)  # known: 2.5 of 2.0
        tick(w)
        q = w.question()
        body = q["body"]
        assert body["cap"]["kind"] == "cost_usd"
        assert body["cap"]["used"] == pytest.approx(2.5) and body["cap"]["cap"] == 2.0
        assert body["budget"]["cost_complete"] is False
        assert body["cost_note"] == "cost incomplete: Codex unpriced"
        assert "cost incomplete: Codex unpriced" in body["detail"]
        # (5) a candidate exists: publish_draft; the open corrections go with it
        assert body["actions"] == ["extend_budget", "publish_draft", "manual", "cancel"]
        draft = body["plan"]["publish_draft"]["input"]
        assert [p["summary_plain"] for p in draft["unresolved"]] == [
            "Handle the 404 case."
        ]
        r = w.answer(q["id"], {"action": "publish_draft"})
        assert r.status_code == 200, r.text
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        [pr] = w.prs()
        cands = w.call(records.candidates_of, w.core, w.wf_id)
        assert pr["isDraft"] is True and pr["headRefOid"] == cands[-1].head_sha
        lines = pr_body_lines(pr["body"])
        assert lines[0].startswith("> **Not approved by review.**"), lines[0]
        assert "the task's cost cap" in lines[0] and "correction cycle" not in lines[0]
        assert any("Handle the 404 case." in x for x in lines)
        pub = w.step("publish")
        assert pub["input"]["cap_question"] == q["id"]
    finally:
        w.stop()


# --- 11: caps off -----------------------------------------------------------------


def test_caps_set_to_zero_never_ask(tmp_path, monkeypatch):
    w = world(
        tmp_path,
        monkeypatch,
        {"max_task_minutes": 0, "max_task_tokens": 0, "max_task_cost_usd": 0},
    )
    try:
        a, seen = Agents(w), set()
        _, brun = to_build(w, a, seen)
        tid = task_id(w)
        spend(w, brun, tokens=10**9, cost=10_000.0)
        tick(w)
        assert tick(w, 30, n=1200) == []  # 10 hours of building
        assert w.question() is None
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(brun)
        open_run(w, "review", seen)  # the review starts over every "cap"
        assert w.question() is None
        assert task_events(w, tid, "budget.cap_reached") == []
    finally:
        w.stop()


# --- 13: a manual run, through the daemon's own tick ---------------------------------


def test_a_manual_run_over_a_cap_asks_retry_or_stop_and_retry_extends(
    tmp_path, monkeypatch
):
    w = world(tmp_path, monkeypatch, tick=True)
    try:
        task = w.call(
            w.core.create_task, "Fix login", "app", body="The login form drops it."
        )
        run = w.call(w.manager.start_task, task.id)
        assert run is not None and run.step_id is None
        fired = hook_spy(w, monkeypatch)
        w.call(w.manager.message, run.id, f"On it {SECRET}")
        fake = w.fake("claude")
        spend(w, run.id, tokens=1200)

        def pending() -> dict | None:
            q = w.call(w.core.pending_question_for, run.id)
            return None if q is None else w.api("GET", f"/api/questions/{q.id}").json()

        q = w.wait(pending, "the manual run's cap question")  # the daemon's tick
        assert run.id in fake.interrupted and run.id in fake.closed
        assert ("failed", "budget") in run_statuses(w, run.id)
        body = q["body"]
        assert q["kind"] == "failure" and body["error_kind"] == "budget"
        assert body["actions"] == ["retry", "stop"] and body["labels"] == "budget"
        assert body["cap"] == {"kind": "tokens", "used": 1200, "cap": 1000}
        assert body["extend"] == {"kind": "tokens", "amount": 500, "percent": 50}
        assert body["reached"] == "run" and SECRET not in json.dumps(body)
        assert budget_row(w, task.id)["cap_question_id"] == q["id"]
        assert len(task_events(w, task.id, "budget.cap_reached")) == 1
        [(_, fired_tid, facts)] = [f for f in fired if f[0] == "cap_reached"]
        assert fired_tid == task.id and facts["cause"] == "tokens"
        assert facts["step"] is None and facts["run_id"] == run.id
        assert facts["workflow_id"] is None
        resumed = len(fake.resumed)

        r = w.answer(q["id"], {"action": "retry"})
        assert r.status_code == 200, r.text
        w.wait(lambda: len(fake.resumed) > resumed, "the fresh session")
        [ext] = extensions(w, task.id)
        assert (ext["kind"], ext["amount"], ext["question_id"]) == (
            "tokens",
            500,
            q["id"],
        )
        assert budget_row(w, task.id)["cap_question_id"] is None
        cleared = [
            e
            for e in w.call(w.core.events_for, "run", run.id)
            if e["kind"] == "run.session_cleared"
        ]
        assert cleared and cleared[-1]["question_id"] == q["id"]
        spec, prompt = fake.resumed[-1]
        assert spec.session_id is None
        assert prompt.startswith("# Task: Fix login")  # restated, then the checkpoint
        assert prompting.STALL_CAUSES["budget"] in prompt
        assert SECRET in prompt.split("<<<DATA previous_session_untrusted")[1]
        assert w.call(w.core.get_run, run.id).status == "running"

        spend(w, run.id, tokens=400)  # 1600 of 1500
        q2 = w.wait(
            lambda: (p := pending()) and p["id"] != q["id"] and p,
            "the second cap question",
        )
        assert q2["body"]["extend"]["amount"] == 750
        r = w.answer(q2["id"], {"action": "stop"})
        assert r.status_code == 200, r.text
        stopped = w.call(w.core.get_run, run.id)
        assert stopped.status == "stopped" and Path(stopped.worktree).exists()
        assert len(extensions(w, task.id)) == 1
    finally:
        w.stop()
