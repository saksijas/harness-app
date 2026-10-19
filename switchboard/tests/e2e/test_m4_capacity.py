# switchboard/tests/e2e/test_m4_capacity.py (Task 23)
"""Capacity (spec §17 scenario 11; D3, D15, §13.3).

Failure modes: the review substituted onto a Claude account while the only
Codex account cools; a waiting reason that does not name the account and its
reset time; a Telegram message for a capacity wait; the review not starting
when the cooldown ends; a manual Codex task overtaking the waiting review, or
a Claude task held behind it.

Also: no failure question for a capacity wait (the operator has nothing to
decide), and the review never lands on a builder account (independence) or
another runtime: while it waits, no review run exists at all."""

import time
from datetime import timedelta

from switchboard.core import account_state
from tests.e2e.m4_harness import QUEUE_FILES, Agents, World, to_build_gated

ARTIFACT_KEYS = (
    "m4_capacity",
    (
        "waiting",
        "queue",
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


def _runs(w: World, tid: str) -> list[dict]:
    return [
        {k: r[k] for k in ("id", "runtime", "account", "status")}
        for r in w.api("GET", f"/api/tasks/{tid}").json()["runs"]
    ]


def _questions(w: World) -> list[list]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT kind, status FROM questions ORDER BY rowid"
        ).fetchall()
    )
    wf_rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT kind, status FROM workflow_questions ORDER BY rowid"
        ).fetchall()
    )
    return [["run", r["kind"], r["status"]] for r in rows] + [
        ["workflow", r["kind"], r["status"]] for r in wf_rows
    ]


def _ticks(w: World, n: int = 10) -> None:
    """Let the daemon's tick (0.05 s: queue pump, stall and routine checks)
    run a few times."""
    time.sleep(0.05 * n)
    w.settle()


def _waiting_view(w: World, tid: str) -> tuple[dict, dict]:
    """(snapshot, task detail) read while the review is waiting. The queue
    pump retries the waiting step on every tick: `start_waiting_step` moves
    it to `pending`, finds no capacity and puts it back to
    `waiting_capacity`, so a read can land in that retry. Poll for a read
    outside it (both reads agree the step waits and the task is queued).
    Since the M4 final product fix a still-waiting step is left untouched
    (no flicker); the poll stays as a harmless guard."""

    def read() -> tuple[dict, dict] | None:
        snap = w.snapshot()
        detail = w.api("GET", f"/api/tasks/{tid}").json()
        open_step = detail["delivery"]["open_step"] or {}
        if (
            snap["steps"][-1][1:] == ["review", "initial", "waiting_capacity"]
            and open_step.get("state") == "waiting_capacity"
            and detail["status"] == "queued"
        ):
            return snap, detail
        return None

    return w.wait(read, "a read outside the queue's retry")


def _footprint(w: World) -> dict:
    """What a queue pass could write while the review waits: the event and
    reservation row counts, the open review step's row and the workflow's
    `updated_at`."""

    def read() -> dict:
        conn = w.core.conn
        step = conn.execute(
            "SELECT state, started_at, finished_at, run_id FROM workflow_steps"
            " WHERE kind = 'review' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        return {
            "events": conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            "reservations": conn.execute(
                "SELECT COUNT(*) FROM reservations"
            ).fetchone()[0],
            "step": dict(step),
            "workflow_updated_at": conn.execute(
                "SELECT updated_at FROM workflows"
            ).fetchone()[0],
        }

    return w.call(read)


def test_m4_capacity(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        f = to_build_gated(w, a)
        tid, brun = f["task"], f["build_run"]
        # The only Codex account hits its weekly limit before the review
        # (set while the build runs, so the review step meets it).
        until = w.clock.now + timedelta(hours=3)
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

        # 1. after validation the review waits for capacity.
        review = w.wait(
            lambda: w.step("review", "waiting_capacity"), "the review waiting", 60
        )
        _ticks(w)
        snap, detail = _waiting_view(w, tid)
        reason = detail["delivery"]["waiting_reason"]
        stamp = until.strftime("%Y-%m-%d")
        assert reason.startswith("Review waiting for a codex account: ")
        assert "codex-a: weekly cooldown until" in reason and stamp in reason
        assert "claude" not in reason  # no other runtime offered
        assert detail["status"] == "queued"
        # no substitution: no review run on any runtime, Codex never started,
        # Claude only ran the plan and the build.
        assert w.run_of(review) is None
        assert w.fake("codex").started == []
        claude_runs = [s.run_id for s, _ in w.fake("claude").started]
        assert sorted(r["id"] for r in _runs(w, tid)) == sorted(claude_runs)
        assert len(claude_runs) == 2  # plan, build
        # nothing to decide: no failure question; P1 Task 6: the one provider-out
        # notice and nothing else.
        assert [q for q in _questions(w) if q[1] == "failure"] == []
        # Pair Task 3: the provider-out notice is Unread (capacity.waiting):
        # the web shows it, Telegram gets the plan gate only
        assert len(w.telegram.sent) == 1
        w.record(
            "1 the only Codex account cools: the review waits",
            task=tid,
            task_status=detail["status"],
            waiting={
                "step": [review["seq"], review["kind"], review["state"]],
                "reason": reason,
                "review_run": None,
                "codex_started": len(w.fake("codex").started),
                # in start order (plan, build): never a review run
                "task_runs": [
                    {k: r[k] for k in ("id", "runtime", "account", "status")}
                    for r in (vars(w.call(w.core.get_run, rid)) for rid in claude_runs)
                ],
            },
            questions=_questions(w),
            **{k: snap[k] for k in SNAPSHOT_KEYS},
        )

        # 1b. the wait is quiet: 1000 more queue passes while codex-a still
        #     cools add no event, no reservation and no step change (each
        #     pass used to flip the step waiting_capacity -> pending -> back,
        #     claim and release the workspace, and write an event each time).
        before = _footprint(w)
        for _ in range(1000):
            w.call(w.manager.pump_queue)
        w.settle()
        after = _footprint(w)
        assert after["events"] - before["events"] <= 2, (before, after)
        assert after["reservations"] == before["reservations"]
        assert after["step"] == before["step"]
        assert after["workflow_updated_at"] == before["workflow_updated_at"]
        assert w.step("review", "waiting_capacity") is not None
        w.record(
            "1b 1000 queue passes while the review waits",
            waiting={
                "events_added": after["events"] - before["events"],
                "reservations_added": after["reservations"] - before["reservations"],
                "step_unchanged": after["step"] == before["step"],
            },
        )

        # 2. a manual Codex task queued behind the review waits its turn;
        #    a manual Claude task queued after it starts at once.
        cx = w.api(
            "POST",
            "/api/tasks",
            json={"title": "Manual codex", "repo": "app", "runtime": "codex",
                  "start": True},
        )  # fmt: skip
        assert cx.status_code in (200, 201, 202), cx.text
        cx = cx.json()
        cl = w.api(
            "POST",
            "/api/tasks",
            json={"title": "Manual claude", "repo": "app", "start": True},
        )
        assert cl.status_code in (200, 201, 202), cl.text
        cl = cl.json()
        cl_runs = w.wait(lambda: _runs(w, cl["id"]), "the Claude task's run")
        _ticks(w)
        cx_detail = w.wait(
            lambda: (
                (d := w.api("GET", f"/api/tasks/{cx['id']}").json())["status"]
                == "queued"
                and d
            ),
            "the manual Codex task queued",
        )
        assert _runs(w, cx["id"]) == []
        assert cl_runs[0]["runtime"] == "claude"
        assert w.fake("codex").started == []
        _waiting_view(w, tid)  # the review still waits
        assert len(w.telegram.sent) == 1  # Pair Task 3: the gate only
        w.record(
            "2 the queue while the review waits",
            queue={
                "codex_task": [cx["id"], cx_detail["status"], _runs(w, cx["id"])],
                "claude_task": [
                    cl["id"],
                    w.api("GET", f"/api/tasks/{cl['id']}").json()["status"],
                    [[r["runtime"], r["status"]] for r in cl_runs],
                ],
            },
            telegram_count=len(w.telegram.sent),
        )

        # 3. the clock passes the reset; the next tick starts the review on
        #    codex-a, ahead of the manual Codex task (FIFO per runtime).
        w.clock.advance(timedelta(hours=3, minutes=1))
        review = w.wait(lambda: w.step("review", "running"), "the review starts", 30)
        rrun = w.wait(lambda: w.run_of(review), "the review run row")
        assert rrun["runtime"] == "codex" and rrun["account"] == "codex-a"
        assert [s.run_id for s, _ in w.fake("codex").started] == [rrun["id"]]
        _ticks(w)
        assert _runs(w, cx["id"]) == []  # codex-a is busy with the review
        w.wait(
            lambda: w.api("GET", f"/api/tasks/{cx['id']}").json()["status"] == "queued",
            "the manual Codex task still queued",
        )
        detail = w.api("GET", f"/api/tasks/{tid}").json()
        w.record(
            "3 the cooldown ends: the review starts on codex-a first",
            review_run={k: rrun[k] for k in ("id", "runtime", "account", "status")},
            waiting_reason=detail["delivery"]["waiting_reason"],
            codex_task_status="queued",
            telegram_count=len(w.telegram.sent),
        )

        # 4. the review approves -> one PR; then the manual Codex task gets
        #    codex-a.
        a.review(rrun, verdict="approved")
        a.finish(rrun)
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        cx_runs = w.wait(lambda: _runs(w, cx["id"]), "the manual Codex run", 30)
        assert cx_runs[0]["runtime"] == "codex" and cx_runs[0]["account"] == "codex-a"
        snap = w.snapshot()
        texts = [t[0] for t in snap["telegram"]]
        # Pair Task 3: the provider-out notice is web only
        assert len(texts) == 2 and texts[1].startswith("PR opened: ")
        assert [q for q in _questions(w) if q[1] == "failure"] == []
        w.record(
            "4 approved -> delivered; the manual Codex task runs next",
            codex_task_runs=[[r["runtime"], r["account"]] for r in cx_runs],
            questions=_questions(w),
            **{k: snap[k] for k in SNAPSHOT_KEYS},
        )
        w.write_artifact("m4_capacity")
    finally:
        w.stop()
