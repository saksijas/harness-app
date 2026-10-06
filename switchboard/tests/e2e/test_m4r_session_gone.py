"""M4R Task 15, scenario 4: session gone and usage limit (spec §15 row 4;
R11, F7, F8).

A delivery's build on the Claude fake: the CLI exits mid-turn with a command
open (no result, no close), and the real tick judges `session_gone`; the
restart runs on the same account. M3c then puts that account in cooldown
(its weekly limit) while the restart sits quiet, and the restart's `silent`
stall is labelled `usage_limit`: the question recommends Continue on the
free account, and that restart prefers no account and never lands on the
limited one. Its own process then dies under a live session (the process
probe says so): `session_gone` again, and the question asks again. Ticks
are 10 s, the daemon's own tick, so the timing is exact in seconds.

Ways it can fail, written before the test:
1. a session that disappears mid-turn is judged before `session_gone_seconds`
   (120 s) of absence, or never; its open command makes it `tool_hung` or
   `tool_overrun` instead (session_gone must win);
2. a live session whose process is dead is not `session_gone`, or is
   judged before 120 s;
3. a stall on an account M3c cooled down is labelled with the heartbeat's
   cause (here `silent`) and treated as a quiet session: restarted on the
   limited account, or the question recommends a plain Continue;
4. the usage_limit question does not keep `underlying: silent`, does not
   name the free account, or its Continue does not exclude the limited one;
5. the restart after Continue prefers the limited account (or any), lands
   on it, or resumes a session;
6. agent text, or a time, reaches the question's sentence.
"""

from datetime import timedelta

from switchboard.core import account_state
from tests.e2e.m4_harness import open_run, to_build, write_world_artifact
from tests.e2e.m4r_harness import M4RWorld, spans

ARTIFACT = "m4r_session_gone"
PID = 7272


def _gone(w: M4RWorld, run: dict, seen: dict) -> list[list]:
    """10 s ticks from now until the run's verdict (at most 5 minutes): the
    spans in seconds. After the first tick, `seen` gets when the heartbeat
    first missed the session and the tools it still holds open."""

    def act(at: int) -> None:
        if at == 20:  # the first 10 s tick is done
            state = w.call(w.manager.heartbeat.state, run["id"])
            since = state.session_missing_since
            seen["first_seen_missing"] = (since - w.origin).total_seconds()
            seen["open_tools"] = list(state.open_tools)

    w.mark()
    marks = w.watch(30, seconds=10, act=act)
    assert marks[-1][1] != "none", marks
    return spans(marks)


def _question(q: dict) -> dict:
    body = q["body"]
    restart = body["plan"]["retry_step"]["input"]["restart"]
    return {
        "actions": body["actions"],
        "recommended": body["recommended"],
        "labels": body["labels"],
        "unblock": {
            "action": body["unblock"]["action"],
            "sentence": body["unblock"]["sentence"],
            "free_account": body["unblock"]["free_account"],
            "has_reset_time": body["unblock"]["resets_at"] is not None,
        },
        "stall": {
            k: body["stall"][k] for k in ("seq", "cause", "underlying", "previous")
        },
        "continue_excludes": restart.get("exclude_accounts", []),
    }


def test_m4r_session_gone_and_usage_limit(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = w.agents, set()
        bstep, brun = to_build(w, a, seen)
        task_id = w.workflow()["task_id"]
        limited = brun["account"]
        free = next(x for x in ("claude-a", "claude-b") if x != limited)

        # 1. (1) the CLI exits mid-turn with a command open: gone at 120 s
        # of absence (first seen at the first 10 s tick), never anything else
        a.open_tool(brun, "cmd-1", "Bash", {"command": "python -m pytest -q"})
        a.die(brun)
        seen1: dict = {}
        died = _gone(w, brun, seen1)
        assert died == [[10, 120, "none"], [130, 130, "session_gone"]], died
        assert seen1 == {"first_seen_missing": 10.0, "open_tools": ["cmd-1"]}
        [row1] = w.stall_rows()
        assert (row1["cause"], row1["outcome"]) == ("session_gone", "restarted")
        assert row1["evidence"]["open_tool"]["name"] == "Bash"
        rstep, rrun = open_run(w, "build", seen)
        assert rstep["purpose"] == "restart" and rrun["account"] == limited
        [launch1] = w.launches_for(rstep)
        assert launch1["preferred_accounts"] == [limited]
        assert launch1["resume_session"] is None
        w.record(
            "1 the CLI exits mid-turn with a command open: session_gone",
            seconds={"died": 0, **seen1, "verdict": 130},
            verdict_per_10s=died,
            stall=[row1["seq"], row1["cause"], row1["outcome"], row1["recommended"]],
            detail=row1["detail"],
            open_tool_at_verdict=row1["evidence"]["open_tool"],
            restart={
                "account": rrun["account"],
                "preferred_accounts": launch1["preferred_accounts"],
                "resumes_a_session": launch1["resume_session"] is not None,
            },
        )

        # 2. (3, 4, 6) M3c cools the restart's account (its weekly limit);
        # the restart goes quiet: silent at 20 min, labelled usage_limit
        until = w.clock.now + timedelta(hours=6)
        w.call(
            account_state.set_typed_cooldown,
            w.core,
            limited,
            until,
            "weekly",
            "weekly limit reached",
        )
        a.hang(rrun)
        w.mark()
        minute, verdict = w.tick_until("silent", limit_minutes=25)
        assert minute == 20 and verdict[0] == rrun["id"]
        rows = w.stall_rows()
        assert [
            (r["seq"], r["cause"], r["underlying"], r["outcome"]) for r in rows
        ] == [
            (1, "session_gone", None, "restarted"),
            (2, "usage_limit", "silent", "asked"),
        ]
        q = w.question()
        assert q is not None
        facts = _question(q)
        assert facts["stall"]["cause"] == "usage_limit"
        assert facts["stall"]["underlying"] == "silent"
        assert facts["unblock"]["action"] == "retry_other_account"
        assert facts["unblock"]["free_account"] == free
        assert free in facts["unblock"]["sentence"]
        assert facts["actions"][0] == "retry_step"
        assert facts["continue_excludes"] == [limited]
        assert w.tick(minutes=30) == []  # asked once
        pending = [x for x in w.questions_for(task_id) if x["status"] == "pending"]
        assert [x["id"] for x in pending] == [q["id"]]
        w.record(
            "2 the account cools down; the quiet restart is a usage_limit",
            verdict={"minute": minute, "heartbeat_cause": verdict[1]},
            stall=[rows[1]["seq"], rows[1]["cause"], rows[1]["underlying"]],
            limited_account=limited,
            question=facts,
            pending_questions=len(pending),
        )

        # 3. (5) Continue: the restart prefers no account, excludes the
        # limited one, lands on the free one in a fresh session
        r = w.answer(q["id"], {"action": "retry_step"})
        assert r.status_code == 200, r.text
        r2step, r2run = open_run(w, "build", seen)
        assert r2step["purpose"] == "restart"
        [launch2] = w.launches_for(r2step)
        assert launch2["preferred_accounts"] == []
        assert launch2["exclude_accounts"] == [limited]
        assert launch2["resume_session"] is None
        assert r2run["account"] == free
        [entry] = w.prompts_for(r2run)
        assert entry["how"] == "start" and entry["session_id"] is None
        w.record(
            "3 Continue: the restart prefers no account and avoids the limited one",
            restart={
                "purpose": r2step["purpose"],
                "lineage_kept": r2step["input"]["restart"]["lineage"] == bstep["id"],
                "preferred_accounts": launch2["preferred_accounts"],
                "exclude_accounts": launch2["exclude_accounts"],
                "account": r2run["account"],
                "fresh_session": entry["how"] == "start",
            },
        )

        # 4. (2) the restart's process dies under a live session: the probe
        # sees it at the first tick, session_gone 120 s later
        a.pid(r2run, PID)
        w.probe.dead.add(PID)
        a.hang(r2run)
        seen4: dict = {}
        dead = _gone(w, r2run, seen4)
        assert dead == [[10, 120, "none"], [130, 130, "session_gone"]], dead
        assert seen4 == {"first_seen_missing": 10.0, "open_tools": []}
        rows = w.stall_rows()
        assert [(r["seq"], r["cause"], r["outcome"]) for r in rows][-1] == (
            3,
            "session_gone",
            "asked",
        )
        assert rows[-1]["evidence"]["pid_alive"] is False
        q3 = w.question()
        assert q3 is not None and q3["id"] != q["id"]
        facts3 = _question(q3)
        assert facts3["unblock"]["action"] == "retry_step"
        w.record(
            "4 the restart's process dies under a live session: session_gone",
            verdict_per_10s=dead,
            seconds={"died": 0, **seen4, "verdict": 130},
            detail=rows[-1]["detail"],
            evidence={k: rows[-1]["evidence"][k] for k in ("pid_alive", "open_tools")},
            question=facts3,
            telegram=w.telegram_kinds(),
        )
        write_world_artifact(w, ARTIFACT, "gone")
    finally:
        w.stop()
