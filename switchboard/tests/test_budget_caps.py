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
    World,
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


# 031 Task 14: the delivery step's caps (the workflow cap question, Extend's
# checkpoint restart, publish_draft, a review over the cap) went with Deliver;
# a composed task's caps are tests/e2e/test_compose_caps.py's.


# --- 6, 7: Extend -------------------------------------------------------------------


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


# --- 12, 2, 5: a step that would start over a cap -----------------------------------


# --- 10, 5: unknown cost; publish_draft ------------------------------------------


# --- 11: caps off -----------------------------------------------------------------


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
