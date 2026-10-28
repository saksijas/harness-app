"""M4R Task 15, scenario 5: a manual run that stalls (spec §15 row 5, §5.4).

A manual task started from the dashboard runs on the Claude fake in its task
worktree; it commits part of a change, leaves an edit, says what it is doing
and hangs. The real tick judges it `silent` at 20 minutes: the stalled
session is closed, its id cleared, and the run resumes in a fresh session
with the task restated and the manual checkpoint (the cause, the worktree's
diff, the last message and tools). The fresh session reports its own id
(FakeRuntime.resume never does; the real runtimes do). It hangs again: one
run `failure` question with the stall body. `retry` is another checkpoint;
the stall after it asks again, and `stop` keeps the worktree and the task.

Ways it can fail, written before the test:
1. the first stall asks a question, stops the run, or resumes the stalled
   session (its id kept, `RunSpec.session_id` set);
2. the fresh session's prompt lacks the task, the diff stat or the last
   message, or carries the session's own text outside a fence;
3. the first stall restarts in silence: no button-less "⏸" notice (the
   controller's ruling: manual runs get the first-stall notice too);
4. the second stall restarts again (the count read from memory), asks two
   questions or a workflow one, or asks without the stall body (cause,
   previous stalls, the recommended action first, `labels: stall`);
5. a later tick asks again while the question is pending;
6. `retry` resumes the stalled session (M4's retry) instead of a fresh
   checkpoint, or the stall after it restarts automatically;
7. `stop` removes the worktree or closes the task.
"""

from pathlib import Path

from tests.e2e.m4_harness import commit_files, write_world_artifact
from tests.e2e.m4r_harness import (
    M4RWorld,
    fence_labels,
    fenced,
    outside_fences,
    section_headers,
)

ARTIFACT = "m4r_manual"
TITLE = "Keep the password on a failed login"
BODY = "The login form drops the password after a failed attempt."
LAST_WORDS = "Checking why the form resets; running the login tests. LAST-WORDS-91c2"
LOGIN = "def login(form):\n    return form.get('password')\n"


def _resumed(w: M4RWorld, run: dict, n: int) -> dict:
    """The `n`th prompt the run's sessions got (0: the start) and its shape."""
    entry = w.prompts_for(run)[n]
    prompt = entry["prompt"]
    return {
        "prompt": prompt,
        "how": entry["how"],
        "session_id": entry["session_id"],
        "headers": section_headers(prompt),
        "fences": fence_labels(prompt),
    }


def _session(w: M4RWorld, run: dict) -> str | None:
    return w.call(w.core.get_run, run["id"]).session_id


def _question(q: dict) -> dict:
    body = q["body"]
    return {
        "scope": q["scope"],
        "kind": q["kind"],
        "status": q["status"],
        "error_kind": body["error_kind"],
        "actions": body["actions"],
        "recommended": body["recommended"],
        "sentence": body["sentence"],
        "labels": body["labels"],
        "stall": {k: body["stall"][k] for k in ("seq", "lineage", "cause", "previous")},
    }


def test_m4r_manual(tmp_path, monkeypatch):
    # Pair Task 4: the first-stall notice is a web row, written when on
    w = M4RWorld(tmp_path, monkeypatch, heartbeat={"notify_first_stall": True})
    w.orchestrator_first = False  # orchestrator first: the operator's card
    w.start()
    try:
        a = w.agents
        r = w.api(
            "POST",
            "/api/tasks",
            json={"title": TITLE, "repo": "app", "body": BODY, "start": True},
        )
        assert r.status_code == 201, r.text
        task_id = r.json()["id"]
        run = w.wait(
            lambda: (
                (got := w.api("GET", f"/api/tasks/{task_id}").json()["runs"]) and got[0]
            ),
            "the manual run",
        )
        assert run["status"] == "running"
        wt = Path(run["worktree"])
        commit_files(wt, {"login.py": LOGIN}, "login: keep the password", w.clock)
        (wt / "login.py").write_text(LOGIN + "\n# TODO: the reset path\n")
        a.say(run, LAST_WORDS)
        a.use_tool(run, "Bash", {"command": "python -m pytest -q tests/test_login.py"})
        a.hang(run)
        sessions = [_session(w, run)]
        assert sessions[0]

        # 1. (1, 2, 3) silent at 20 min: the session cleared, a fresh one
        # resumed with the task and the checkpoint; no question, one notice
        w.mark()
        minute, verdict = w.tick_until("silent", limit_minutes=25)
        assert minute == 20 and verdict[0] == run["id"]
        assert w.call(w.core.get_run, run["id"]).status == "running"
        sessions.append(_session(w, run))
        assert sessions[1] is None
        [row1] = w.stall_rows()
        assert (row1["seq"], row1["lineage"], row1["outcome"]) == (
            1,
            run["id"],
            "restarted",
        )
        assert row1["session_id"] == sessions[0]
        assert w.questions_for(task_id) == []
        first = _resumed(w, run, 1)
        assert (first["how"], first["session_id"]) == ("resume", None)
        p = first["prompt"]
        assert p.startswith(f"# Task: {TITLE}\n\n{BODY}")
        assert "login.py" in fenced(p, "diff_stat_untrusted")
        assert "login.py" in fenced(p, "git_status_untrusted")
        assert LAST_WORDS in fenced(p, "previous_session_untrusted")
        assert LAST_WORDS not in outside_fences(p)
        notices = w.wait(w.stall_notices, "the first-stall notice")
        assert len(notices) == 1 and not notices[0].get("buttons")
        assert notices[0]["text"].startswith(f'⏸ Run of "{TITLE}" stalled:')
        cleared = w.run_events(run, "run.session_cleared")
        a.session_started(run, "sess-2")  # the fresh session reports its id
        sessions.append(_session(w, run))
        w.record(
            "1 the manual run hangs: silent at 20 min, a fresh session",
            verdict={"minute": minute, "cause": verdict[1], "detail": verdict[2]},
            stall={
                "seq": row1["seq"],
                "lineage_is_the_run": row1["lineage"] == run["id"],
                "outcome": row1["outcome"],
                "recommended": row1["recommended"],
                "stalled_session": row1["session_id"],
            },
            run_status="running",
            session_ids=sessions,
            session_cleared_events=[e["session_id"] for e in cleared],
            resumed={
                "how": first["how"],
                "session_id": first["session_id"],
                "headers": first["headers"],
                "fences": first["fences"],
                "diff_stat": fenced(p, "diff_stat_untrusted").splitlines(),
                "git_status": fenced(p, "git_status_untrusted").splitlines(),
                "last_words_fenced": True,
                "task_restated": True,
            },
            questions=[],
            notice={
                "first_line": notices[0]["text"].splitlines()[0],
                "buttons": bool(notices[0].get("buttons")),
            },
        )

        # 2. (4, 5) silent again: one run failure question, asked once
        a.hang(run)
        w.mark()
        minute2, verdict2 = w.tick_until("silent", limit_minutes=25)
        assert minute2 == 20 and verdict2[0] == run["id"]
        [q2] = w.questions_for(task_id)
        facts2 = _question(q2)
        assert (facts2["scope"], facts2["kind"]) == ("run", "failure")
        assert facts2["actions"] == ["retry", "stop", "requeue"]
        assert facts2["recommended"] == "retry" and facts2["labels"] == "stall"
        assert facts2["stall"]["previous"] == [{"seq": 1, "cause": "silent"}]
        assert w.tick(minutes=30) == []
        assert [q["id"] for q in w.questions_for(task_id)] == [q2["id"]]
        rows = w.stall_rows()
        assert [(x["seq"], x["outcome"]) for x in rows] == [
            (1, "restarted"),
            (2, "asked"),
        ]
        assert rows[1]["question_id"] == q2["id"]
        assert rows[1]["session_id"] == "sess-2"
        status2 = w.call(w.core.get_run, run["id"]).status
        assert status2 == "waiting"
        assert len(w.stall_notices()) == 1  # the second stall sends no notice
        w.record(
            "2 silent again: one run failure question with the stall body",
            verdict={"minute": minute2, "cause": verdict2[1]},
            question=facts2,
            run_status=status2,
            stalls=[
                [x["seq"], x["cause"], x["outcome"], x["session_id"]] for x in rows
            ],
            workflow_questions=[
                q for q in w.questions_for(task_id) if q["scope"] != "run"
            ],
            telegram=w.telegram_kinds(),
        )

        # 3. (6) retry: another fresh-session checkpoint, never the old one
        r = w.answer(q2["id"], {"action": "retry"})
        assert r.status_code == 200, r.text
        sessions.append(_session(w, run))
        assert sessions[-1] is None
        again = _resumed(w, run, 2)
        assert (again["how"], again["session_id"]) == ("resume", None)
        assert again["prompt"].startswith(f"# Task: {TITLE}")
        assert "login.py" in fenced(again["prompt"], "diff_stat_untrusted")
        assert w.call(w.core.get_run, run["id"]).status == "running"
        cleared = w.run_events(run, "run.session_cleared")
        assert [e["session_id"] for e in cleared] == [sessions[0], "sess-2"]
        assert cleared[-1]["question_id"] == q2["id"]
        a.session_started(run, "sess-3")
        sessions.append(_session(w, run))
        w.record(
            "3 retry: another fresh session from the checkpoint",
            session_ids=sessions,
            resumed={
                "how": again["how"],
                "session_id": again["session_id"],
                "headers": again["headers"],
                "fences": again["fences"],
            },
            session_cleared_events=[e["session_id"] for e in cleared],
        )

        # 4. (6, 7) the stall after it asks again; stop keeps the worktree
        a.hang(run)
        w.mark()
        minute3, _ = w.tick_until("silent", limit_minutes=25)
        q3 = next(q for q in w.questions_for(task_id) if q["status"] == "pending")
        facts3 = _question(q3)
        assert facts3["stall"]["seq"] == 3
        r = w.answer(q3["id"], {"action": "stop"})
        assert r.status_code == 200, r.text
        final = w.call(w.core.get_run, run["id"])
        task = w.call(w.core.get_task, task_id)
        assert final.status == "stopped" and wt.is_dir()
        assert task.status not in ("done", "cancelled")
        assert w.tick(minutes=30) == []
        w.record(
            "4 the stall after a retry asks again; stop keeps the worktree",
            verdict={"minute": minute3},
            question=facts3,
            run_status=final.status,
            task_status=task.status,
            worktree_kept=wt.is_dir(),
            stalls=[
                [x["seq"], x["cause"], x["outcome"], x["session_id"]]
                for x in w.stall_rows()
            ],
            telegram=w.telegram_kinds(),
        )
        write_world_artifact(w, ARTIFACT, "manual")
    finally:
        w.stop()
