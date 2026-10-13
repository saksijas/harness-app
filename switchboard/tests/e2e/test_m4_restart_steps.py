# switchboard/tests/e2e/test_m4_restart_steps.py (Task 22)
"""Restart mid-steps (spec §17 scenario 9; §12).

Failure modes: a build turn lost at a restart; an output read lost between
`turn_finished` and the read; a freeze run twice (two candidates) or the
start held up by a blocked freeze (plan review I11); an interrupted
validation reused; a pending gate not re-sent or sent twice; an un-escalated
routine question reaching Telegram; a delivered workflow's task left open or
its notice sent twice (plan review I10); a "PR opened" row recorded before a
message Telegram already got is never re-sent (the `undelivered_messages`
ordering carry-over from Task 9).

Each test is one world; its transcript is `worlds.<name>` of
`artifacts/m4_restart_steps.e2e.json` (`write_world_artifact`)."""

import asyncio
import sys
import threading

from switchboard.runtimes import worker_tools
from switchboard.workflow import gitops, records
from tests.e2e.m4_harness import (
    T22_SNAPSHOT_KEYS,
    Agents,
    World,
    admit_to_build,
    admit_to_review,
    commit_build,
    end_turn,
    notices,
    stop_while_blocked,
    write_world_artifact,
)

ARTIFACT_KEYS = (
    "m4_restart_steps",
    (
        "worlds",
        "resent",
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


def _snap(w: World) -> dict:
    snap = w.snapshot()
    return {k: snap[k] for k in T22_SNAPSHOT_KEYS}


def _runs_of_kind(w: World, kind: str) -> list[dict]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT r.id, r.status FROM runs r JOIN workflow_steps s"
            " ON s.id = r.step_id WHERE s.workflow_id = ? AND s.kind = ?"
            " ORDER BY r.rowid",
            (w.wf_id, kind),
        ).fetchall()
    )
    return [{"id": r["id"], "status": r["status"]} for r in rows]


def _candidates(w: World) -> list:
    return w.call(records.candidates_of, w.core, w.wf_id)


def test_m4_restart_during_build(tmp_path, monkeypatch):
    """(a) the daemon restarts while the build run is `running`: the run is
    resumed with the restart prompt, the step waits; the agent then finishes
    and the delivery proceeds to review with one build run."""
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        f = admit_to_build(w, a, "Restart during the build")
        brun = f["build_run"]
        assert brun["status"] == "running"
        w.restart()
        resumed = [(s.run_id, p) for s, p in w.fake("claude").resumed]
        assert resumed == [(brun["id"], w.manager.RESTART_PROMPT)]
        w.settle()
        build = w.step("build")
        assert build["state"] == "running" and build["id"] == f["build_step"]["id"]
        assert w.run_of(build)["status"] == "running"
        assert _candidates(w) == []
        w.record(
            "restart during the build turn -> resumed, the step waits",
            task=f["task"],
            build_run=brun["id"],
            resumed=[[rid, prompt] for rid, prompt in resumed],
            build_step=build["state"],
            **_snap(w),
        )
        head = commit_build(a, brun)
        a.finish(brun)
        w.wait(lambda: w.step("review", "running"), "the review run", 60)
        cands = _candidates(w)
        assert [c.head_sha for c in cands] == [head]
        assert len(_runs_of_kind(w, "build")) == 1
        w.record(
            "the agent finishes -> freeze, validate, review",
            head=head,
            build_runs=_runs_of_kind(w, "build"),
            **_snap(w),
        )
        write_world_artifact(w, "m4_restart_steps", "during_build")
    finally:
        w.stop()


def test_m4_restart_before_output_read(tmp_path, monkeypatch):
    """(b) the build run's turn ends but the engine never hears of it (its
    kick is patched off for that turn), then the daemon restarts: recovery
    reads the output (run `idle`, step `running`, no output row) and the
    delivery proceeds."""
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        f = admit_to_build(w, a, "Restart before the output read")
        brun = f["build_run"]
        head = commit_build(a, brun)
        monkeypatch.setattr(w.engine, "kick", lambda wf_id: None)
        end_turn(w, brun)
        assert w.call(w.core.get_run, brun["id"]).status == "idle"
        assert w.step("build")["state"] == "running"
        assert _candidates(w) == []
        w.record(
            "turn_finished, the output not read when the daemon stops",
            task=f["task"],
            run_status="idle",
            **_snap(w),
        )
        w.restart()
        w.wait(lambda: w.step("review", "running"), "the review run", 60)
        assert [c.head_sha for c in _candidates(w)] == [head]
        assert len(_runs_of_kind(w, "build")) == 1
        assert w.fake("claude").resumed == []  # an idle run is not resumed
        w.record(
            "restart -> recovery reads the output",
            head=head,
            build_runs=_runs_of_kind(w, "build"),
            **_snap(w),
        )
        write_world_artifact(w, "m4_restart_steps", "before_output_read")
    finally:
        w.stop()


def test_m4_restart_during_freeze(tmp_path, monkeypatch):
    """(c) the daemon stops while the freeze measures (a patched
    `gitops.measure` blocks); on start the freeze runs again and blocks
    again - the app has started (the API answers) while it blocks, because
    `engine.recover()` only kicks (plan review I11); released, it produces
    one candidate."""
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        f = admit_to_build(w, a, "Restart during the freeze")
        brun = f["build_run"]
        head = commit_build(a, brun)
        real_measure = gitops.measure
        entered: list[int] = []
        gates = [threading.Event(), threading.Event()]

        def blocking_measure(*args, **kwargs):
            n = len(entered)
            entered.append(n)
            if n < len(gates):
                assert gates[n].wait(60), "the test never released measure"
            return real_measure(*args, **kwargs)

        monkeypatch.setattr(gitops, "measure", blocking_measure)
        end_turn(w, brun)
        w.wait(lambda: len(entered) == 1, "the first freeze measuring", 30)
        assert w.step("freeze")["state"] == "running"
        w.record("the freeze measuring when the daemon stops", task=f["task"],
                 **_snap(w))  # fmt: skip
        stop_while_blocked(w, gates[0].set)
        w.start()  # returns while the new freeze still blocks
        w.wait(lambda: len(entered) == 2, "the second freeze measuring", 30)
        assert not gates[1].is_set()
        r = w.api("GET", f"/api/tasks/{f['task']}")
        assert r.status_code == 200  # the daemon serves while freeze blocks
        assert _candidates(w) == []
        assert w.step("freeze")["state"] == "running"
        started = {
            "api_status": r.status_code,
            "freeze_step": w.step("freeze")["state"],
            "candidates": len(_candidates(w)),
        }
        gates[1].set()
        w.wait(lambda: w.step("review", "running"), "the review run", 60)
        w.settle()
        cands = _candidates(w)
        assert [c.head_sha for c in cands] == [head]
        freezes = [s for s in w.steps() if s["kind"] == "freeze"]
        assert [s["state"] for s in freezes] == ["succeeded"]
        assert len(entered) == 2
        w.record(
            "restart -> the app serves while freeze blocks; one candidate",
            head=head,
            while_blocked=started,
            measure_calls=len(entered),
            **_snap(w),
        )
        write_world_artifact(w, "m4_restart_steps", "during_freeze")
    finally:
        for g in gates:
            g.set()
        w.stop()


SLEEP_ONCE = (
    "import os, sys, time\n"
    "marker = sys.argv[1]\n"
    "if not os.path.exists(marker):\n"
    "    open(marker, 'w').close()\n"
    "    time.sleep(600)\n"
    "print('checks ok')\n"
)


def test_m4_restart_during_validation(tmp_path, monkeypatch):
    """(d) the daemon restarts while a validation command runs (it sleeps on
    its first run): the attempt is `interrupted` (no digest), and a fresh
    attempt runs in a fresh checkout `…c1.check-2` and passes."""
    marker = tmp_path / "first-run"
    w = World(
        tmp_path,
        monkeypatch,
        validation=[
            {"name": "unit", "run": [sys.executable, "-c", SLEEP_ONCE, str(marker)]}
        ],
    )
    w.start()
    try:
        a = Agents(w)
        f = admit_to_build(w, a, "Restart during validation")
        brun = f["build_run"]
        head = commit_build(a, brun)
        end_turn(w, brun)
        w.wait(marker.exists, "the validation command running", 60)
        cand = w.wait(lambda: _candidates(w), "the candidate")[0]
        vals = w.call(records.validations_of, w.core, cand.id)
        assert [v.status for v in vals] == ["running"]
        w.record("validation running when the daemon stops", task=f["task"],
                 **_snap(w))  # fmt: skip
        w.restart()
        w.wait(lambda: w.step("review", "running"), "the review run", 60)
        vals = w.call(records.validations_of, w.core, cand.id)
        assert [(v.attempt, v.status) for v in vals] == [
            (1, "interrupted"),
            (2, "passed"),
        ]
        assert vals[0].evidence_digest is None
        checks = w.call(
            lambda: w.core.conn.execute(
                "SELECT path FROM workspaces WHERE task_id = ? AND kind = 'check'"
                " ORDER BY rowid",
                (f["task"],),
            ).fetchall()
        )
        names = [r["path"].rsplit("/", 1)[-1] for r in checks]
        assert names == [f"{f['task']}.c1.check", f"{f['task']}.c1.check-2"]
        assert [c.head_sha for c in _candidates(w)] == [head]
        w.record(
            "restart -> attempt interrupted, a fresh attempt in check-2",
            head=head,
            checkouts=names,
            **_snap(w),
        )
        write_world_artifact(w, "m4_restart_steps", "during_validation")
    finally:
        w.stop()


def _ask(w: World, run: dict, question: str, held: list) -> str:
    """The run's worker asks a routine question (the callback the
    `ask_orchestrator` tool calls); returns the question id."""
    body = worker_tools.routine_body({"question": question})

    async def go() -> None:
        held.append(w.fake("claude").ask(run["id"], "routine", body))

    w.call(go)
    q = w.wait(
        lambda: w.call(w.core.pending_question_for, run["id"]), "the routine question"
    )
    return q.id


class TelegramDown:
    """The Bot API hangs (unreachable) while `down`: nothing is stamped."""

    def __init__(self, w: World) -> None:
        self.down = False
        self.real = w.telegram.send_message

    async def send_message(self, *args, **kwargs):
        if self.down:
            await asyncio.Event().wait()  # until the daemon stops
        return await self.real(*args, **kwargs)


def test_m4_restart_with_questions_pending(tmp_path, monkeypatch):
    """(e) at the restart: delivery A's plan gate pending, B's routine
    question pending and not escalated, C's routine question escalated,
    none of them on the phone yet (Telegram unreachable), and delivery D
    delivered with its task still open (`close_task` failed). After the
    restart Telegram gets A's gate once, C's question once and D's "PR
    opened" once, never B's; answering A's gate works; D's task is done."""
    # B's and C's plan runs keep two Claude accounts busy (each waits on its
    # question); a third lets A's build start once its gate is answered.
    w = World(
        tmp_path,
        monkeypatch,
        accounts=("claude-a", "claude-b", "claude-c", "codex-a"),
    )
    w.brain_script["routine"] = {"legacy table": ("escalate", "a scope change")}
    tg = TelegramDown(w)
    monkeypatch.setattr(w.telegram, "send_message", tg.send_message)
    w.start()
    held: list = []
    try:
        a = Agents(w)
        # D: delivered, its task left open by a failed close_task.
        d = admit_to_review(w, a, "Delivered before the restart")
        d_wf = w.wf_id
        real_close = w.manager.close_task
        failed: list[bool] = []

        async def fail_once(task_id, status, *args, **kwargs):
            if not failed:
                failed.append(True)
                raise RuntimeError("killed before close_task")
            return await real_close(task_id, status, *args, **kwargs)

        monkeypatch.setattr(w.manager, "close_task", fail_once)
        a.review(d["review_run"], verdict="approved")
        a.finish(d["review_run"])
        w.wait(lambda: w.workflow()["status"] == "delivered", "D delivered", 60)
        w.settle()
        assert failed
        w.wait(lambda: len(w.telegram.sent) == 1, "D's gate on Telegram")
        tg.down = True  # nothing reaches the phone from here on

        # A: the plan gate pending.
        a_tid = w.admit("Gate pending at the restart", "Plan this.")
        a_wf = w.wf_id
        plan = w.wait(lambda: w.step("plan", "running"), "A's plan run")
        prun = w.wait(lambda: w.run_of(plan), "A's plan run row")
        a.plan(prun)
        a.finish(prun)
        gate = w.wait(w.question, "A's plan gate")
        # B: a routine question the orchestrator neither answers nor escalates.
        w.admit("Routine question kept", "Plan that.")
        b_wf = w.wf_id
        b_run = w.wait(
            lambda: (s := w.step("plan", "running")) and w.run_of(s), "B's plan run"
        )
        before = len(w.brain_prompts)
        q_b = _ask(w, b_run, "Which command runs the e2e tests?", held)
        w.wait(lambda: len(w.brain_prompts) > before, "the orchestrator's wake (B)")
        # C: a routine question the orchestrator escalates.
        w.admit("Routine question escalated", "Plan those.")
        c_wf = w.wf_id
        c_run = w.wait(
            lambda: (s := w.step("plan", "running")) and w.run_of(s), "C's plan run"
        )
        q_c = _ask(w, c_run, "May I drop the legacy table?", held)
        w.wait(
            lambda: w.call(w.core.get_question, q_c).body.get("escalated") is True,
            "C's question escalated",
        )
        assert w.call(w.core.get_question, q_b).body.get("escalated") is not True
        assert len(w.telegram.sent) == 1  # only D's gate got through
        d_task = w.api("GET", f"/api/tasks/{d['task']}").json()
        assert d_task["status"] not in ("done", "cancelled")
        w.record(
            "at the restart: A gate, B routine (kept), C routine (escalated),"
            " D delivered with its task open; Telegram unreachable",
            deliveries={"A": a_tid, "D": d["task"]},
            questions={"gate": gate["id"], "kept": q_b, "escalated": q_c},
            d_task=d_task["status"],
            d_notice_rows=notices(w),
            telegram=[t for t in w.telegram_texts()],
        )

        tg.down = False
        held.clear()
        w.restart()
        sent_before = 1

        def resent() -> list[str]:
            return w.telegram_texts()[sent_before:]

        w.wait(lambda: len(resent()) >= 3, "the re-sent messages", 30)
        w.settle()
        w.call(w.core.get_question, q_c)  # still pending, escalated
        texts = resent()
        w.wf_id = a_wf
        assert texts.count(w.first_line(gate)) == 1
        opened = [t for t in texts if t.startswith("PR opened: ")]
        # P1 Task 10: title, a one-line summary, then the link
        assert len(opened) == 1
        assert opened[0].startswith("PR opened: Delivered before the restart. ")
        assert opened[0].endswith(" https://github.com/octo/app/pull/1")
        assert len(texts) == 3, texts
        everything = " ".join(m["text"] for m in w.telegram.sent)
        assert "legacy table" in everything
        assert "e2e tests" not in everything  # never the un-escalated one
        # D closed done, its one notice row sent.
        w.wf_id = d_wf
        d_task = w.wait(
            lambda: (
                (t := w.api("GET", f"/api/tasks/{d['task']}").json())["status"]
                == "done"
                and t
            ),
            "D's task closed",
        )
        rows = notices(w)
        assert len(rows) == 1 and rows[0]["sent"] is True
        # Answering A's gate after the restart works.
        w.wf_id = a_wf
        r = w.answer(gate["id"], {"action": "approve"})
        assert r.status_code == 200, r.text
        w.wait(lambda: w.step("build", "running"), "A's build run")
        assert w.call(w.core.get_question, q_b).status == "pending"
        w.record(
            "after the restart",
            resent=sorted(texts),
            d_task=d_task["status"],
            d_notice_rows=rows,
            gate_answer=r.status_code,
            a_steps=w.snapshot()["steps"],
            b_question=[
                w.call(w.core.get_question, q_b).status,
                bool(w.call(w.core.get_question, q_b).body.get("escalated")),
            ],
            workflows={
                "A": w.call(records.get_workflow, w.core, a_wf).status,
                "B": w.call(records.get_workflow, w.core, b_wf).status,
                "C": w.call(records.get_workflow, w.core, c_wf).status,
                "D": w.call(records.get_workflow, w.core, d_wf).status,
            },
        )
        write_world_artifact(w, "m4_restart_steps", "questions_pending")
    finally:
        w.stop()


def test_m4_restart_notice_order(tmp_path, monkeypatch):
    """Task 9 carry-over (`undelivered_messages` ordering): D's "PR opened"
    row is recorded by `deliver_tx`, and while its task closes another
    notice - recorded later - reaches the phone; the daemon then dies before
    D's notice is sent (Telegram unreachable), its task already closed. After
    the restart D's notice is sent, once (`resend_undelivered` skips a row
    older than the newest sent one, so recovery must post it)."""
    w = World(tmp_path, monkeypatch)
    tg = TelegramDown(w)
    monkeypatch.setattr(w.telegram, "send_message", tg.send_message)
    w.start()
    try:
        a = Agents(w)
        d = admit_to_review(w, a, "Notice older than a sent one")
        channel = w.engine.notify_operator.__self__
        real_close = w.manager.close_task

        async def close_meanwhile(task_id, status, *args, **kwargs):
            # Another delivery's notice, recorded after D's row, gets through.
            channel.notice(
                "PR opened: Another delivery https://github.com/octo/app/pull/9"
            )
            while not any(
                m["text"].startswith("PR opened: Another") for m in w.telegram.sent
            ):
                await asyncio.sleep(0.01)
            tg.down = True  # D's notice, posted after the close, never arrives
            return await real_close(task_id, status, *args, **kwargs)

        monkeypatch.setattr(w.manager, "close_task", close_meanwhile)
        a.review(d["review_run"], verdict="approved")
        a.finish(d["review_run"])
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        task = w.api("GET", f"/api/tasks/{d['task']}").json()
        assert task["status"] == "done"
        rows = notices(w)
        # P1 Task 10: each notice is title, ". <summary>", link
        heads = [
            (r["text"].split(". ")[0].split(" https")[0], r["sent"]) for r in rows
        ]
        assert heads == [
            ("PR opened: Notice older than a sent one", False),
            ("PR opened: Another delivery", True),
        ]
        w.record(
            "D's notice older than a sent one, unsent, task closed",
            task=d["task"],
            notice_rows=[[r["text"], r["sent"]] for r in rows],
            telegram=w.telegram_texts(),
        )
        tg.down = False
        w.restart()
        w.wait(
            lambda: any(
                t.startswith("PR opened: Notice older") for t in w.telegram_texts()
            ),
            "D's notice after the restart",
            15,
        )
        w.settle()
        opened = [
            t for t in w.telegram_texts() if t.startswith("PR opened: Notice older")
        ]
        assert len(opened) == 1
        rows = notices(w)
        assert all(r["sent"] for r in rows)
        w.record(
            "restart -> D's notice sent once",
            notice_rows=[[r["text"], r["sent"]] for r in rows],
            telegram_texts=w.telegram_texts(),
            **_snap(w),
        )
        write_world_artifact(w, "m4_restart_steps", "notice_order")
    finally:
        w.stop()
