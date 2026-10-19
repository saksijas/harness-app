"""M4R Task 15, scenario 1: a build that hangs (spec §15 row 1; R1, R5-R10,
F1, F9, F11, F12).

A delivery's build run goes silent (no output, no tool) with work in its
worktree. The real tick judges it `silent` at 20 minutes; the stall policy
restarts the step once from a checkpoint; the restart hangs too and the
operator gets ONE question; Continue with a note restarts again; the third
stall asks again; Take over hands the task to the operator. A second world
stalls a correction build: its restart still carries the review's packets.

Ways it can fail, written before the test:
1. the stall fires before 20 minutes of silence, or not at 20 minutes;
2. a silent stop: the run is stopped and the step left open, or failed with
   no restart step and no question;
3. the first stall asks anything (a run question from M4's `failed`, a
   workflow question) or sends a notice with buttons, or none at all;
4. the restart resumes the stalled session, lands in another worktree, or
   reuses the stalled run;
5. the restart prompt is the plain build prompt (the checkpoint lost), lacks
   the approved plan, the diff stat, the 24 KiB-capped diff or the last
   summary, or carries the session's own text outside a fence (F12);
6. the second stall restarts again (the count read from memory), asks two
   questions (a run question and a workflow question), or asks again on a
   later tick while the first is pending ("asks exactly once");
7. the question's actions are not recommended-first, or lack `labels:
   stall`, the cause or the previous stalls;
8. Continue loses the operator's note or the lineage (the third stall
   restarts automatically instead of asking);
9. Take over leaves the delivery active, removes the worktree, or a later
   tick judges a run of it;
10. a correction build's restart loses the correction packets (F11).
"""

import re

from switchboard.workflow import records
from tests.e2e.m4_harness import (
    CHANGE,
    QUEUE_PY,
    commit_files,
    open_run,
    packet,
    to_build,
    write_world_artifact,
)
from tests.e2e.m4r_harness import (
    M4RWorld,
    fence_labels,
    fenced,
    outside_fences,
    section_headers,
)

ARTIFACT = "m4r_hang"
LAST_WORDS = "Running the whole suite now; it takes a while. LAST-WORDS-7f3a"
NOTE = "Run only tests/test_queue.py first, then the whole suite."
BIG = "".join(f"row {i:05d} {'x' * 64}\n" for i in range(600))  # ~42 KiB
P1 = packet("p1", "core/queue.py", (1, 2), "An unlocked task must answer 202.")
P2 = packet("p2", "tests/test_queue.py", (1, 2), "The test misses the 202 case.")
OMITTED = re.compile(r"([\d,]+) bytes of it were left out")


def _start_work(w: M4RWorld, brun: dict) -> None:
    """The builder commits part of the change (one file far over the 24 KiB
    prompt cap), leaves an uncommitted edit and an untracked file, says
    what it is doing and calls one tool; then it hangs."""
    ws = w.agents.workspace(brun)
    commit_files(ws, {"core/queue.py": QUEUE_PY, "data/big.txt": BIG}, "wip", w.clock)
    (ws / "README.md").write_text("app\n\nQueue rules: see core/queue.py.\n")
    (ws / "notes.txt").write_text("half done\n")
    w.agents.say(brun, LAST_WORDS)
    w.agents.use_tool(brun, "Bash", {"command": "python -m pytest -q"})
    w.agents.hang(brun)


def _restart_prompt(w: M4RWorld, run: dict) -> dict:
    """The prompt a restart run started with, and the facts the artifact
    keeps of it (its shape, never its full text)."""
    [entry] = w.prompts_for(run)
    prompt = entry["prompt"]
    omitted = OMITTED.search(prompt)
    return {
        "prompt": prompt,
        "fresh_session": entry["how"] == "start" and entry["session_id"] is None,
        "headers": section_headers(prompt),
        "fences": fence_labels(prompt),
        "omitted_bytes": int(omitted[1].replace(",", "")) if omitted else 0,
    }


def _question_facts(w: M4RWorld, q: dict) -> dict:
    body = q["body"]
    return {
        "kind": q["kind"],
        "error_kind": body["error_kind"],
        "actions": body["actions"],
        "labels": body["labels"],
        "recommended": body["recommended"],
        "unblock": body["unblock"]["sentence"],
        "stall": {k: body["stall"][k] for k in ("seq", "lineage", "cause", "previous")},
    }


def test_m4r_hang(tmp_path, monkeypatch):
    # Pair Task 4: the first-stall notice is a web row, written when on
    w = M4RWorld(tmp_path, monkeypatch, heartbeat={"notify_first_stall": True})
    w.start()
    try:
        a, seen = w.agents, set()
        bstep, brun = to_build(w, a, seen)
        task_id = w.workflow()["task_id"]
        lineage = bstep["id"]
        _start_work(w, brun)
        stalled_session = w.run_of(bstep)["session_id"]
        assert stalled_session

        # 1. (1) silent at exactly 20 minutes, not before
        w.mark()
        assert w.tick(minutes=19, seconds=30) == []
        minute, verdict = w.tick_until("silent", limit_minutes=1)
        assert minute == 20 and verdict[0] == brun["id"]
        # (2) the step failed and a restart step runs, one stall row
        old = next(s for s in w.steps() if s["id"] == bstep["id"])
        assert (old["state"], old["error"]) == ("failed", "stalled: silent")
        rstep, rrun = open_run(w, "build", seen)
        assert rstep["purpose"] == "restart"
        assert rstep["input"]["restart"]["lineage"] == lineage
        stopped = w.run_of(bstep)
        assert stopped["status"] == "stopped" and not w.call(
            w.fake("claude").has_session, brun["id"]
        )
        [row1] = w.stall_rows()
        assert (row1["seq"], row1["cause"], row1["outcome"]) == (
            1,
            "silent",
            "restarted",
        )
        assert row1["restart_step_id"] == rstep["id"]
        assert row1["session_id"] == stalled_session
        # (3) no question of any kind; one notice, no buttons
        assert w.questions_for(task_id)[-1]["body"].get("gate") == "plan"
        assert all(q["status"] == "answered" for q in w.questions_for(task_id))
        notice = w.wait(w.stall_notices, "the first-stall notice")[0]
        assert not notice.get("buttons")
        # (4) a fresh session, the same worktree, a new run
        restart1 = _restart_prompt(w, rrun)
        assert restart1["fresh_session"]
        assert rrun["id"] != brun["id"] and rrun["worktree"] == brun["worktree"]
        assert rrun["session_id"] != stalled_session
        # (5) the checkpoint: restart-v1 around the build prompt, the plan,
        # the diff (stat, status, capped diff) and the last words, fenced
        p = restart1["prompt"]
        assert rstep["input"]["template"] == "restart-v1"
        assert "data/big.txt" in fenced(p, "diff_stat_untrusted")
        assert "?? notes.txt" in fenced(p, "git_status_untrusted")
        diff = fenced(p, "diff_untrusted")
        assert "core/queue.py" in diff and "README.md" in diff
        assert "row 00001" not in diff and restart1["omitted_bytes"] > 0
        assert LAST_WORDS in fenced(p, "previous_session_untrusted")
        assert LAST_WORDS not in outside_fences(p)
        assert "Change the route." in p  # the approved plan
        w.record(
            "1 the build hangs: silent at 20 min, restarted once",
            verdict={"minute": minute, "cause": verdict[1], "detail": verdict[2]},
            stall=_row(row1),
            old_step=[old["state"], old["error"]],
            stalled_run=[stopped["status"], brun["worktree"]],
            restart_step={
                "purpose": rstep["purpose"],
                "lineage": rstep["input"]["restart"]["lineage"],
                "of": rstep["input"]["restart"]["of"],
                "cause": rstep["input"]["restart"]["cause"],
                "template": rstep["input"]["template"],
            },
            restart_run={
                "fresh_session": restart1["fresh_session"],
                "worktree": rrun["worktree"],
                "account": rrun["account"],
            },
            restart_prompt={
                "headers": restart1["headers"],
                "fences": restart1["fences"],
                "diff_stat": fenced(p, "diff_stat_untrusted").splitlines(),
                "git_status": fenced(p, "git_status_untrusted").splitlines(),
                "omitted_bytes": restart1["omitted_bytes"],
                "last_words_fenced": True,
            },
            notice={
                "first_line": notice["text"].splitlines()[0],
                "buttons": bool(notice.get("buttons")),
            },
            run_questions=_run_questions(w, task_id),
            workflow_questions=[
                q["body"].get("gate") or q["body"].get("error_kind")
                for q in w.questions_for(task_id)
                if q["scope"] == "workflow"
            ],
        )

        # 2. (6) the restart hangs too: the second stall asks, exactly once
        a.hang(rrun)
        w.mark()
        minute2, verdict2 = w.tick_until("silent", limit_minutes=25)
        assert minute2 == 20 and verdict2[0] == rrun["id"]
        q2 = w.question()
        assert q2 is not None
        assert w.tick(minutes=45) == []  # no judged run, no second question
        pending = [q for q in w.questions_for(task_id) if q["status"] == "pending"]
        assert [q["id"] for q in pending] == [q2["id"]]
        assert _run_questions(w, task_id) == []
        rows = w.stall_rows()
        assert [(r["seq"], r["outcome"]) for r in rows] == [
            (1, "restarted"),
            (2, "asked"),
        ]
        assert rows[1]["lineage"] == lineage and rows[1]["question_id"] == q2["id"]
        assert len(w.stall_notices()) == 1  # the second stall sends no notice
        # (7) the question
        facts2 = _question_facts(w, q2)
        assert facts2["actions"] == ["retry_step", "manual", "cancel"]
        assert facts2["labels"] == "stall" and facts2["recommended"] == "retry_step"
        assert facts2["stall"]["previous"] == [{"seq": 1, "cause": "silent"}]
        # M4R final fix P (P3): the keyboard Telegram was sent: one long label
        # per row, Scrap alone, the recommended Continue first.
        keyboard2 = w.keyboard(q2)
        assert keyboard2 == [
            ["Continue (restart from checkpoint)"],
            ["Take over"],
            ["Scrap the delivery"],
        ]
        # end M4R final fix P
        w.record(
            "2 the restart hangs: one workflow question, asked once",
            verdict={"minute": minute2, "cause": verdict2[1]},
            stalls=[_row(r) for r in rows],
            question=facts2,
            telegram_keyboard=keyboard2,  # M4R final fix P
            pending_questions=len(pending),
            run_questions=_run_questions(w, task_id),
            verdicts_in_the_45_minutes_after=[],
            notices=len(w.stall_notices()),
        )

        # 3. (8) Continue with a note: restart 2, the note in its own fence
        r = w.answer(q2["id"], {"action": "retry_step", "note": NOTE})
        assert r.status_code == 200, r.text
        r2step, r2run = open_run(w, "build", seen)
        assert r2step["purpose"] == "restart"
        assert r2step["input"]["restart"]["lineage"] == lineage
        restart2 = _restart_prompt(w, r2run)
        assert restart2["fresh_session"] and r2run["worktree"] == brun["worktree"]
        assert fenced(restart2["prompt"], "operator_note") == NOTE
        assert NOTE not in outside_fences(restart2["prompt"])
        w.record(
            "3 Continue with a note: restart 2 carries the note",
            restart_step=[r2step["purpose"], r2step["input"]["restart"]["lineage"]],
            restart_run={
                "fresh_session": restart2["fresh_session"],
                "worktree": r2run["worktree"],
            },
            fences=restart2["fences"],
            note=fenced(restart2["prompt"], "operator_note"),
        )

        # 4. (8) the third stall asks again (never a second automatic restart)
        a.hang(r2run)
        w.mark()
        minute3, _ = w.tick_until("silent", limit_minutes=25)
        q3 = w.question()
        assert q3 is not None and q3["id"] != q2["id"]
        rows = w.stall_rows()
        assert [(r["seq"], r["outcome"]) for r in rows][-1] == (3, "asked")
        assert _run_questions(w, task_id) == []
        facts3 = _question_facts(w, q3)
        assert facts3["stall"]["previous"] == [
            {"seq": 1, "cause": "silent"},
            {"seq": 2, "cause": "silent"},
        ]

        # 5. (9) Take over: the delivery is the operator's, the worktree kept
        r = w.answer(q3["id"], {"action": "manual"})
        assert r.status_code == 200, r.text
        wf = w.workflow()
        task = w.call(w.core.get_task, task_id)
        assert wf["status"] == "manual" and task.status == "draft"
        assert w.agents.workspace(r2run).is_dir()
        assert w.tick(minutes=30) == []
        w.record(
            "4 the third stall asks again; Take over hands the task over",
            verdict={"minute": minute3},
            stalls=[_row(r) for r in rows],
            question=facts3,
            workflow=wf["status"],
            task=task.status,
            worktree_kept=True,
            steps=[[s["seq"], s["kind"], s["purpose"], s["state"]] for s in w.steps()],
            runs_of_task=[
                [r["status"], r["worktree"]]
                for r in w.rows(
                    "SELECT status, worktree FROM runs WHERE task_id = ?"
                    " ORDER BY created_at, rowid",
                    task_id,
                )
            ],
            telegram=w.telegram_kinds(),
        )
        write_world_artifact(w, ARTIFACT, "hang")
    finally:
        w.stop()


def test_m4r_hang_correction_restart_keeps_the_packets(tmp_path, monkeypatch):
    """(10) A correction build that hangs: its restart recomposes the
    correction prompt, so the packets the review asked for are still there
    (F11)."""
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = w.agents, set()
        _, brun = to_build(w, a, seen)
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(brun)
        _, rrun = open_run(w, "review", seen)
        a.review(rrun, verdict="corrections_required", packets=[P1, P2])
        a.finish(rrun)
        cstep, crun = open_run(w, "build", seen)
        assert cstep["purpose"] == "correction"
        refs = [p["ref"] for p in cstep["input"]["correction_set"]["packets"]]
        a.say(crun, "Working on the review's packets.")
        a.hang(crun)

        w.mark()
        minute, verdict = w.tick_until("silent", limit_minutes=25)
        assert minute == 20 and verdict[0] == crun["id"]
        rstep, rrun2 = open_run(w, "build", seen)
        assert rstep["purpose"] == "restart"
        assert rstep["input"]["restart"]["purpose"] == "correction"
        assert rstep["input"]["correction_set"] == cstep["input"]["correction_set"]
        restart = _restart_prompt(w, rrun2)
        p = restart["prompt"]
        assert restart["fresh_session"]
        found = [ref for ref in refs if f"[{ref}]" in fenced(p, "correction_set")]
        assert found == refs
        cands = w.call(records.candidates_of, w.core, w.wf_id)
        w.record(
            "a correction build hangs: its restart keeps the packets",
            verdict={"minute": minute, "cause": verdict[1]},
            stalled_step=[cstep["purpose"], cstep["input"]["correction_set"]["source"]],
            restart_step={
                "purpose": rstep["purpose"],
                "of_purpose": rstep["input"]["restart"]["purpose"],
                "lineage_is_the_correction": rstep["input"]["restart"]["lineage"]
                == cstep["id"],
            },
            fresh_session=restart["fresh_session"],
            packet_ids_in_restart_prompt=found,
            fences=restart["fences"],
            headers=restart["headers"],
            candidates=len(cands),
            stalls=[_row(r) for r in w.stall_rows()],
        )
        write_world_artifact(w, ARTIFACT, "correction")
    finally:
        w.stop()


def _row(r: dict) -> dict:
    return {
        "seq": r["seq"],
        "cause": r["cause"],
        "underlying": r["underlying"],
        "outcome": r["outcome"],
        "recommended": r["recommended"],
        "lineage": r["lineage"],
        "detail": r["detail"],
    }


def _run_questions(w: M4RWorld, task_id: str) -> list[dict]:
    return [
        {"kind": q["kind"], "status": q["status"]}
        for q in w.questions_for(task_id)
        if q["scope"] == "run"
    ]
