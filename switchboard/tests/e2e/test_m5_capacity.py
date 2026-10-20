# switchboard/tests/e2e/test_m5_capacity.py (Task 14)
"""Capacity waits under LangGraph (spec §5.3, §11.2 scenario 5; E8).

Failure modes: a graph save written on every 10-second queue tick while the
review waits for a cooling Codex account; an event written for the waiting
step; a waiting reason that differs from M4's; the review substituted onto
another account or runtime; the review not starting when the cooldown ends; a
second review run.

Also: the graph thread resumed (an invocation, a save, a pending write) by the
queue pump or by a clock that moves while nothing Core recorded changed; the
wait leaving the thread anywhere but `await_outcome` with the step's pause; a
failure question or a Telegram message for a capacity wait; the graph diverging
from Core when the review finally starts."""

from datetime import timedelta

from switchboard.core import account_state
from tests.e2e import m5_harness as m5
from tests.e2e.m4_harness import QUEUE_FILES, Agents, World, to_build_gated
from tests.e2e.test_m4_capacity import _footprint, _ticks, _waiting_view

ARTIFACT_KEYS = (
    "m5_capacity",
    ("waiting", "saves", "events", "steps", "verdicts"),
)

TEN_MINUTES = timedelta(minutes=10)
TICKS = 18  # ten-minute ticks: three simulated hours


def _step_events(w: World, step_id: str) -> int:
    """Events written about one step (whatever their subject type)."""

    def read() -> int:
        row = w.core.conn.execute(
            "SELECT COUNT(*) FROM events WHERE subject_id = ?", (step_id,)
        ).fetchone()
        return row[0]

    return w.call(read)


def _out_notices(w: World) -> int:
    """Provider-out notices: Unread rows on the web since Pair Task 3, never
    a Telegram message."""

    def read() -> int:
        row = w.core.conn.execute(
            "SELECT COUNT(*) FROM attention_items"
            " WHERE event_kind = 'capacity.waiting' AND decision = 'unread'"
            " AND message_id IS NOT NULL"
        ).fetchone()
        return row[0]

    return w.call(read)


def _pause(thread: dict) -> dict:
    """The parked thread's pause, without what changes from run to run."""
    pause = thread["interrupt"]
    return {
        "node": thread["node"],
        "reason": pause["reason"],
        "step_id": pause["step_id"],
        "run_id": pause["run_id"],
        "question_id": pause["question_id"],
    }


def test_m5_capacity_wait_writes_no_save(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, executor="langgraph")
    w.start()
    try:
        a = Agents(w)
        f = to_build_gated(w, a)
        tid, brun, wf = f["task"], f["build_run"], w.wf_id
        # The only Codex account hits its weekly limit while the build runs, so
        # the review step meets it; the cooldown outlasts the three hours.
        until = w.clock.now + TICKS * TEN_MINUTES + timedelta(minutes=5)
        w.call(
            account_state.set_typed_cooldown,
            w.core,
            "codex-a",
            until,
            "weekly",
            "weekly limit reached",
        )
        a.build(brun, files=QUEUE_FILES, message="queue: 409 for a locked task")
        a.finish(brun)

        # 1. the review waits for capacity; the graph parks at await_outcome
        #    with the step's pause, and the reason is M4's own text.
        review = w.wait(
            lambda: w.step("review", "waiting_capacity"), "the review waiting", 60
        )
        _ticks(w)
        snap, detail = _waiting_view(w, tid)
        reason = detail["delivery"]["waiting_reason"]
        assert reason.startswith("Review waiting for a codex account: "), reason
        assert "codex-a: weekly cooldown until" in reason, reason
        assert until.strftime("%Y-%m-%d") in reason, reason
        assert "claude" not in reason  # no other runtime offered
        assert detail["status"] == "queued"
        assert detail["delivery"]["executor"]["name"] == "langgraph"
        assert detail["delivery"]["executor"]["available"] is True
        assert w.run_of(review) is None and w.fake("codex").started == []
        parked = m5.thread_row(w, wf)
        assert parked["node"] == "await_outcome", parked
        # the pause carries the engine's Wait ("capacity"); the text the
        # operator reads is M4's, composed from the step on every read
        assert parked["interrupt"]["reason"] == "capacity"
        assert parked["interrupt"]["step_id"] == review["id"]
        assert parked["interrupt"]["run_id"] is None
        assert [q for q in m5.question_rows(w, wf) if q[1] == "failure"] == []
        # Pair Task 3: the plan gate on Telegram; the provider-out notice is
        # Unread (the web only)
        assert len(w.telegram.sent) == 1
        assert w.wait(lambda: _out_notices(w) == 1, "the provider-out notice")
        before = {
            "saves": m5.save_counts(w, wf),
            "footprint": _footprint(w),
            "step_events": _step_events(w, review["id"]),
            "thread": parked,
        }
        w.record(
            "1 the only Codex account cools: the review waits, the graph parks",
            task=tid,
            waiting={
                "step": [review["seq"], review["kind"], review["state"]],
                "reason": reason,
                "review_run": None,
                "codex_started": len(w.fake("codex").started),
                "executor": detail["delivery"]["executor"]["name"],
            },
            parked=_pause(parked),
            saves=before["saves"],
            invocations=parked["invocations"],
            threads=m5.thread_count(w),
            steps=snap["steps"],
        )

        # 2. three simulated hours in ten-minute ticks, the queue pump running
        #    (the daemon's own tick, and one explicit pass per simulated tick):
        #    no save, no pending write, no invocation, no event for the step.
        started_at = w.clock.now
        for _ in range(TICKS):
            w.clock.advance(TEN_MINUTES)
            w.call(w.manager.pump_queue)
            _ticks(w, 2)
        assert w.clock.now - started_at == TICKS * TEN_MINUTES
        assert w.clock.now < until  # still cooling
        snap, detail = _waiting_view(w, tid)
        after = {
            "saves": m5.save_counts(w, wf),
            "footprint": _footprint(w),
            "step_events": _step_events(w, review["id"]),
            "thread": m5.thread_row(w, wf),
        }
        assert after["saves"] == before["saves"], (before["saves"], after["saves"])
        assert after["thread"] == before["thread"]  # no invocation, same position
        assert after["footprint"] == before["footprint"], (before, after)
        assert after["step_events"] == before["step_events"]
        assert detail["delivery"]["waiting_reason"] == reason
        assert w.step("review", "waiting_capacity") is not None
        assert w.fake("codex").started == [] and w.run_of(review) is None
        assert len(w.telegram.sent) == 1  # Pair Task 3: still the gate only
        assert _out_notices(w) == 1  # P1 Task 6: still the one notice
        assert [q for q in m5.question_rows(w, wf) if q[1] == "failure"] == []
        w.record(
            "2 three simulated hours of ten-minute ticks: nothing written",
            ticks=TICKS,
            simulated_minutes=TICKS * 10,
            waiting={
                "reason_unchanged": detail["delivery"]["waiting_reason"] == reason,
                "step_events_added": after["step_events"] - before["step_events"],
                "events_added": after["footprint"]["events"]
                - before["footprint"]["events"],
                "reservations_added": after["footprint"]["reservations"]
                - before["footprint"]["reservations"],
                "step_unchanged": after["footprint"]["step"]
                == before["footprint"]["step"],
            },
            saves={
                "before": before["saves"],
                "after": after["saves"],
                "added": after["saves"]["saves"] - before["saves"]["saves"],
            },
            invocations=[
                before["thread"]["invocations"],
                after["thread"]["invocations"],
            ],
            telegram_count=len(w.telegram.sent),
        )

        # 3. the cooldown ends: the next tick starts the review on codex-a, and
        #    the graph follows Core (one review run, no divergence).
        w.clock.advance(TEN_MINUTES)
        assert w.clock.now > until
        review = w.wait(lambda: w.step("review", "running"), "the review starts", 60)
        rrun = w.wait(lambda: w.run_of(review), "the review run row")
        assert rrun["runtime"] == "codex" and rrun["account"] == "codex-a"
        assert [s.run_id for s, _ in w.fake("codex").started] == [rrun["id"]]
        w.settle()
        running = w.wait(
            lambda: (
                (t := m5.thread_row(w, wf))["interrupt"]["run_id"] == rrun["id"] and t
            ),
            "the graph following the review run",
        )
        assert running["node"] == "await_outcome"
        assert running["interrupt"]["step_id"] == review["id"]
        assert running["invocations"] == after["thread"]["invocations"] + 1
        # the counter sees a save when one is written (it is not blind)
        assert m5.save_counts(w, wf)["saves"] > after["saves"]["saves"]
        w.record(
            "3 the cooldown ends: the review starts on codex-a",
            review_run={k: rrun[k] for k in ("id", "runtime", "account", "status")},
            parked=_pause(running),
            invocations=running["invocations"],
            saves=m5.save_counts(w, wf),
        )

        # 4. the review approves -> delivered with one PR; one review run, one
        #    graph thread, no divergence, nothing left the machine.
        a.review(rrun, verdict="approved")
        a.finish(rrun)
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        done = m5.effects(w)
        reviews = {k: n for k, n in done["runs_per_step"].items() if "review" in k}
        assert reviews == {f"{review['seq']}:review": 1}, done  # one review run
        assert done["prs"] == 1 and done["diverged"] == 0
        assert m5.thread_count(w) == 1
        end = m5.thread_row(w, wf)
        assert end["node"] == "__end__" and end["diverged"] == 0
        assert m5.outbound() == []
        snap = w.snapshot()
        assert [t[0] for t in snap["telegram"]][-1].startswith("PR opened: ")
        w.record(
            "4 approved -> delivered with one PR",
            effects={k: done[k] for k in ("runs_per_step", "prs", "diverged")},
            thread=[end["graph"], end["node"], end["diverged"]],
            outbound_connections=m5.outbound(),
            steps=snap["steps"],
            verdicts=snap["verdicts"],
        )
        w.write_artifact("m5_capacity")
        m5.write_companion(w, "m5_capacity")
    finally:
        w.stop()
