"""M4R Task 15, scenario 6: recovery across a daemon restart (spec §15 row
6; R6, R22, F10).

World "restart": a build stalls once and its restart runs; the restart sits
quiet for 19 minutes, then the daemon restarts (`World.restart()`: a new
app, new runtimes, the same state dir). M4's recovery resumes the restart
run's session; the heartbeat resumes from its snapshot with every clock at
the boot, so the restart is judged `silent` 20 minutes after the boot, not
one minute after it, and that stall asks: the lineage count comes from the
database, not from memory the restart lost.

World "waiting": the operator switches both Claude accounts off while the
build runs; its stall's restart step waits for capacity; the daemon
restarts while it waits; once an account is back the restart starts
exactly once, in a fresh session, and its own stall asks.

Ways it can fail, written before the test:
1. a stall at boot: the quiet minutes before the restart count after it
   (`silent` at the first tick, or at minute 1);
2. the heartbeat starts from nothing (the git fingerprint lost, so the
   first probe after the boot is a "change") or from stale clocks;
3. the second stall restarts again after the daemon restart (the lineage
   count read from memory): two automatic restarts in one lineage;
4. the second stall asks two questions, or a run question;
5. a restart step that waits for capacity is lost at the boot (never
   starts), starts twice (the boot's queue pump and the engine's recovery
   both start it), starts while no account is free, or resumes a session;
6. its stall after the boot restarts again instead of asking.
"""

from datetime import datetime

from switchboard.core import account_state
from switchboard.core.runs import RunManager
from tests.e2e.m4_harness import open_run, to_build, write_world_artifact
from tests.e2e.m4r_harness import M4RWorld, spans

ARTIFACT = "m4r_recovery"


def _question(q: dict) -> dict:
    body = q["body"]
    return {
        "actions": body["actions"],
        "recommended": body["recommended"],
        "labels": body["labels"],
        "stall": {k: body["stall"][k] for k in ("seq", "lineage", "cause", "previous")},
    }


def _lineage_count(w: M4RWorld, lineage: str) -> int:
    rows = w.rows("SELECT COUNT(*) AS n FROM stalls WHERE lineage = ?", lineage)
    return int(rows[0]["n"])


def test_m4r_recovery_after_a_daemon_restart(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = w.agents, set()
        bstep, brun = to_build(w, a, seen)
        task_id = w.workflow()["task_id"]
        lineage = bstep["id"]

        # 1. stall 1 and its restart
        a.say(brun, "Reading the queue module.")
        a.hang(brun)
        w.mark()
        minute1, _ = w.tick_until("silent", limit_minutes=25)
        rstep, rrun = open_run(w, "build", seen)
        assert rstep["purpose"] == "restart"
        assert [(r["seq"], r["outcome"]) for r in w.stall_rows()] == [(1, "restarted")]
        # the restart sits quiet 19 minutes: one short of silent
        a.say(rrun, "Picking up from the checkpoint.")
        a.hang(rrun)
        w.mark()
        assert w.tick(minutes=19) == []
        before = w.heartbeat(rrun)
        assert before is not None and before["git_fingerprint"]
        session = w.run_of(rstep)["session_id"]
        prompts_before = len(w.prompts_for(rrun))

        # 2. (1, 2) the daemon restarts: the run resumed, the heartbeat from
        # its snapshot with every clock at the boot
        w.restart()
        boot = w.clock.now
        state = w.call(w.manager.heartbeat.state, rrun["id"])
        assert state.entered_at == boot
        assert state.git_fingerprint == before["git_fingerprint"]
        resumed = w.prompts_for(rrun)[prompts_before:]
        assert [(p["how"], p["session_id"]) for p in resumed] == [("resume", session)]
        assert resumed[0]["prompt"] == RunManager.RESTART_PROMPT
        w.mark()
        marks = w.watch(25, minutes=1)
        assert spans(marks) == [[1, 19, "none"], [20, 20, "silent"]], marks

        # 3. (3, 4) the second stall asks: the count from the database
        rows = w.stall_rows()
        assert [(r["seq"], r["cause"], r["outcome"]) for r in rows] == [
            (1, "silent", "restarted"),
            (2, "silent", "asked"),
        ]
        assert w.step("build", "running", "restart") is None  # no second restart
        q = w.question()
        assert q is not None
        facts = _question(q)
        assert facts["stall"]["previous"] == [{"seq": 1, "cause": "silent"}]
        assert w.tick(minutes=30) == []
        pending = [x for x in w.questions_for(task_id) if x["status"] == "pending"]
        assert [x["id"] for x in pending] == [q["id"]]
        assert [x for x in w.questions_for(task_id) if x["scope"] == "run"] == []
        w.record(
            "a daemon restart between two stalls: no stall at boot, the second asks",
            first_stall={"minute": minute1, "restart_step": rstep["purpose"]},
            quiet_minutes_before_the_restart=19,
            boot={
                "resumed_by_recovery": [p["how"] for p in resumed],
                "session_kept": resumed[0]["session_id"] == session,
                "heartbeat_clocks_at_boot": state.entered_at == boot,
                "git_fingerprint_restored": True,
            },
            verdict_per_minute_after_boot=spans(marks),
            lineage_count_when_asked=1,
            lineage_count_after=_lineage_count(w, lineage),
            stalls=[[r["seq"], r["cause"], r["outcome"], r["lineage"]] for r in rows],
            question=facts,
            pending_questions=len(pending),
            restart_steps=[
                [s["seq"], s["purpose"], s["state"]]
                for s in w.steps()
                if s["kind"] == "build"
            ],
        )
        write_world_artifact(w, ARTIFACT, "restart")
    finally:
        w.stop()


def test_m4r_recovery_restart_step_waiting_for_capacity(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = w.agents, set()
        bstep, brun = to_build(w, a, seen)
        task_id = w.workflow()["task_id"]
        lineage = bstep["id"]
        # the operator switches both Claude accounts off (a re-login, say)
        # while the build runs: not a usage limit, the stall restarts
        for alias in ("claude-a", "claude-b"):
            w.call(account_state.set_disabled, w.core, alias, True, "re-login")
        a.hang(brun)
        w.mark()
        minute1, _ = w.tick_until("silent", limit_minutes=25)
        [row1] = w.stall_rows()
        assert (row1["cause"], row1["outcome"]) == ("silent", "restarted")

        # 1. (5) the restart step waits for an account
        rstep = w.wait(
            lambda: w.step("build", "waiting_capacity", "restart"),
            "the restart waiting for capacity",
        )
        assert w.run_of(rstep) is None
        assert w.tick(minutes=5) == []
        detail = w.api("GET", f"/api/tasks/{task_id}").json()
        assert detail["status"] == "queued"
        reason = detail["delivery"]["waiting_reason"]
        assert "claude-a" in reason and "claude-b" in reason
        attempts_before = len(w.launches_for(rstep))
        assert attempts_before == 1

        # 2. (5) the daemon restarts while it waits: still waiting, no run
        w.restart()
        assert w.tick(minutes=2) == []
        assert w.step("build", "waiting_capacity", "restart") is not None
        assert w.runs_of_step(rstep["id"]) == []
        assert w.fake("claude").started == []

        # 3. (5) an account is back: the restart starts once, fresh
        w.call(account_state.set_disabled, w.core, "claude-a", False)
        assert w.tick(minutes=1) == []
        runs = w.runs_of_step(rstep["id"])
        assert [r["status"] for r in runs] == ["running"]
        rrun = w.run_of(rstep)
        [entry] = w.prompts_for(rrun)
        assert (entry["how"], entry["session_id"]) == ("start", None)
        started = next(s for s in w.steps() if s["id"] == rstep["id"])
        assert started["input"]["template"] == "restart-v1"
        attempts = w.launches_for(rstep)
        assert all(x["resume_session"] is None for x in attempts)
        assert w.tick(minutes=5) == []
        assert len(w.runs_of_step(rstep["id"])) == 1
        assert len(w.fake("claude").started) == 1
        w.record(
            "a restart step waits for capacity across a daemon restart",
            first_stall={"minute": minute1, "cause": row1["cause"]},
            waiting={
                "step": [rstep["purpose"], "waiting_capacity"],
                "task": detail["status"],
                "reason": reason,
                "start_attempts_before_the_restart": attempts_before,
            },
            after_boot={"step_waiting": True, "runs": 0, "sessions_started": 0},
            after_an_account_is_back={
                "runs": [[r["status"], r["account"]] for r in runs],
                "sessions_started": len(w.fake("claude").started),
                "fresh_session": entry["how"] == "start"
                and entry["session_id"] is None,
                "start_attempts": [
                    [x["preferred_accounts"], x["resume_session"]] for x in attempts
                ],
            },
        )

        # 4. (6) its stall asks: the lineage survived the restart
        a.hang(rrun)
        w.mark()
        w.tick_until("silent", limit_minutes=25)
        started_at = datetime.fromisoformat(
            w.call(w.core.get_run, rrun["id"]).created_at
        )
        since_start = (w.clock.now - started_at).total_seconds() / 60
        assert since_start == 20  # silent since it started: 20 min, not less
        rows = w.stall_rows()
        assert [(r["seq"], r["outcome"]) for r in rows] == [
            (1, "restarted"),
            (2, "asked"),
        ]
        q = w.question()
        assert q is not None
        w.record(
            "the started restart stalls: it asks",
            verdict={"minutes_since_the_run_started": since_start},
            lineage_count_after=_lineage_count(w, lineage),
            stalls=[[r["seq"], r["cause"], r["outcome"], r["lineage"]] for r in rows],
            question=_question(q),
        )
        write_world_artifact(w, ARTIFACT, "waiting")
    finally:
        w.stop()
