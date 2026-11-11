# switchboard/tests/e2e/test_run_recovery.py (Pair Task 11)
"""Limits, crashes, stalls and restart for every run: workflow step runs (a
test kind's since 031 Task 14; Deliver's before) and manual runs
(`core/run_recovery.py`, rulings S4 and S5).

Ways it can fail, written before the code:
1. a usage limit with another account free still asks, or moves the run but
   posts to Telegram, or records no quiet `run.account_moved` item, or the
   moved session is not told to continue where it left off;
2. a limit with no other account and a known reset asks the operator or
   posts to Telegram instead of waiting quietly (`capacity.waiting`);
3. the quiet wait records no reset time, so nobody resumes the run: it sits
   `running` with no session for ever, or the heartbeat judges it stalled
   (session gone, silent) while it waits and restarts or asks;
4. a limit with no reset time known waits for ever instead of asking (today's
   question);
5. a crash is resumed twice (a restart and a resume), or the 30-minute
   window is off by one: a second crash at exactly 30 min is a first one,
   or one 30 min and 1 s later still asks; a manual task never retries a
   crash again after its first one;
6. a never-started run restarts for ever: `heartbeat.session_start_seconds`
   is not capped below the window (1500 s), so each restart's crash falls
   outside it;
7. a manual run's stall is neither restarted nor asked: the first must
   resume quietly (`stall.first`), the second must be one interrupt
   (`stall.second`);
8. a daemon restart notifies anyone, or forgets a run waiting for a reset
   (resumes it at once on the limited account, or never).

Each test owns one world of `artifacts/run_recovery.e2e.json`."""

from datetime import timedelta

import pytest
from pydantic import ValidationError

from switchboard.config import HeartbeatSettings
from switchboard.core import account_state
from tests.e2e.m4_harness import kind_step, open_run, write_world_artifact
from tests.e2e.m4r_harness import M4RWorld

ARTIFACT = "run_recovery"
LIMIT = "You've hit your usage limit."  # no reset time in it
H = timedelta(hours=1)
CONTINUE = "continue where you left off"


# --- helpers ------------------------------------------------------------------


def limit_text(w: M4RWorld, after: timedelta) -> str:
    """A usage limit whose reset time is `after` from now (the CLI's
    `usage limit reached|<epoch>`)."""
    return f"Claude AI usage limit reached|{int((w.clock.now + after).timestamp())}"


def cool_down(w: M4RWorld, alias: str, after: timedelta) -> None:
    w.call(
        account_state.set_typed_cooldown,
        w.core,
        alias,
        w.clock.now + after,
        "session",
        "session limit reached",
    )


def manual_run(w: M4RWorld, title: str) -> dict:
    r = w.api("POST", "/api/tasks", json={"title": title, "repo": "app", "start": True})
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    run = w.wait(
        lambda: (got := w.api("GET", f"/api/tasks/{tid}").json()["runs"]) and got[0],
        "the manual run",
    )
    assert run["session_id"], "the fake reports a session at start"
    return run


def step_run(w: M4RWorld) -> dict:
    """031 Task 14: a workflow step run, the test kind's `review_pr` (a
    delivery's build run before)."""
    kind_step(w)
    _, run = open_run(w, "review_pr", set())
    return run


def fail(w: M4RWorld, run_id: str, kind: str, detail: str) -> None:
    w.call(w.manager.failed, run_id, kind, detail)
    w.settle()


def row(w: M4RWorld, run_id: str) -> dict:
    r = w.call(w.core.get_run, run_id)
    live = w.call(lambda: w.manager.runtimes[r.runtime].has_session(run_id))
    return {"status": r.status, "account": r.account, "live": live}


def pending(w: M4RWorld, run_id: str) -> dict | None:
    q = w.call(w.core.pending_question_for, run_id)
    return None if q is None else {"kind": q.kind, "error": q.body["error_kind"]}


def items(w: M4RWorld, *kinds: str) -> list[list[str]]:
    rows = w.rows("SELECT event_kind, decision FROM attention_items ORDER BY rowid")
    return [[r["event_kind"], r["decision"]] for r in rows if r["event_kind"] in kinds]


def crash_kinds(w: M4RWorld, task_id: str) -> list[str]:
    return [
        e["kind"]
        for e in w.call(w.core.events_for, "task", task_id)
        if e["kind"] in ("crash.first", "crash.second")
    ]


def drop_session(w: M4RWorld, run_id: str) -> None:
    def go() -> None:
        with w.core.tx():
            w.core.conn.execute(
                "UPDATE runs SET session_id = NULL WHERE id = ?", (run_id,)
            )

    w.call(go)


def newest_run(w: M4RWorld, task_id: str) -> dict:
    return w.api("GET", f"/api/tasks/{task_id}").json()["runs"][0]


SESSION = "11111111-2222-4333-8444-555555555555"


def real_session(w: M4RWorld, run: dict) -> None:
    """The run has a Claude session with a transcript on its account, as a
    real one does mid-build (so a move copies it)."""
    home = next(a.config_dir for a in w.config.accounts if a.alias == run["account"])
    project = home / "projects" / "-wt-app"
    project.mkdir(parents=True, exist_ok=True)
    (project / f"{SESSION}.jsonl").write_text('{"type":"user","message":"hi"}\n')
    w.call(w.manager.session_started, run["id"], SESSION)


def sent(w: M4RWorld) -> int:
    return len(w.telegram.sent)


def pushed(w: M4RWorld, base: int) -> int:
    """Fix round 1 (positive control): an interrupt in this world reaches
    Telegram, so the quiet assertions above are not vacuous."""
    w.wait(lambda: sent(w) > base, "an interrupt on Telegram")
    return sent(w) - base


def control(w: M4RWorld, run_id: str, base: int) -> None:
    """A logged-out account is a failure question (an interrupt): it must
    reach Telegram in the same world the quiet paths stayed off it."""
    fail(w, run_id, "auth", "Invalid API key · Please run /login")
    assert pending(w, run_id) is not None
    w.record(
        "control: a failure question in this world is pushed", pushed=pushed(w, base)
    )


# --- limits -------------------------------------------------------------------


def test_limit_moves_the_run_quietly(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        r = step_run(w)
        real_session(w, r)
        before, base = r["account"], sent(w)
        fail(w, r["id"], "rate_limit", LIMIT)
        after = row(w, r["id"])
        assert after["status"] == "running" and after["live"]
        assert after["account"] != before
        assert pending(w, r["id"]) is None and w.question() is None
        assert items(w, "run.account_moved") == [["run.account_moved", "unread"]]
        assert w.telegram.sent[base:] == []
        last = w.prompts_for(r)[-1]
        assert last["prompt"].startswith(CONTINUE), last["prompt"][:120]
        w.record(
            "1 a step run's usage limit moves it to the free account, quietly",
            moved={"from": before, "to": after["account"]},
            run=after,
            items=items(w, "run.account_moved"),
            telegram=len(w.telegram.sent[base:]),
            resumed_with=last["prompt"][: len(CONTINUE)],
        )
        control(w, r["id"], sent(w))
        write_world_artifact(w, ARTIFACT, "limit_moves")
    finally:
        w.stop()


def test_no_other_account_waits_quietly_then_resumes(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.orchestrator_first = False  # orchestrator first: the operator's card
    w.start()
    try:
        cool_down(w, "claude-b", 3 * H)
        r = manual_run(w, "Keep the password")
        assert r["account"] == "claude-a"
        base, prompts = sent(w), len(w.prompts_for(r))
        fail(w, r["id"], "rate_limit", limit_text(w, H))
        waiting = row(w, r["id"])
        assert waiting == {"status": "running", "account": "claude-a", "live": False}
        assert pending(w, r["id"]) is None
        assert items(w, "capacity.waiting") == [["capacity.waiting", "unread"]]
        [wait] = w.run_events(r, "run.limit_wait")
        assert wait["until"]
        # the heartbeat sees no session for an hour: it never acts on the wait
        w.tick(minutes=59)
        assert row(w, r["id"])["live"] is False and w.stall_rows() == []
        assert pending(w, r["id"]) is None
        w.tick(minutes=2)
        resumed = row(w, r["id"])
        assert resumed == {"status": "running", "account": "claude-a", "live": True}
        new = w.prompts_for(r)[prompts:]
        assert [p["how"] for p in new] == ["resume"]
        assert new[0]["prompt"].startswith(CONTINUE)
        assert w.telegram.sent[base:] == []
        w.record(
            "1 no other account, a known reset: the run waits quietly",
            waiting=waiting,
            items=items(w, "capacity.waiting"),
            questions=[],
        )
        w.record(
            "2 at the reset the run resumes its session, quietly",
            run=resumed,
            how=[p["how"] for p in new],
            telegram=0,
            stalls=len(w.stall_rows()),
        )
        control(w, r["id"], sent(w))
        write_world_artifact(w, ARTIFACT, "limit_waits")
    finally:
        w.stop()


def test_unknown_reset_still_asks(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        cool_down(w, "claude-b", 3 * H)
        r = manual_run(w, "Keep the password")
        fail(w, r["id"], "rate_limit", LIMIT)
        q = pending(w, r["id"])
        assert q == {"kind": "failure", "error": "rate_limit"}
        assert w.run_events(r, "run.limit_wait") == []
        w.record("1 a limit with no reset time asks, as before", question=q)
        write_world_artifact(w, ARTIFACT, "unknown_reset")
    finally:
        w.stop()


# --- crashes ------------------------------------------------------------------


def test_second_crash_within_30_min_interrupts(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        r = step_run(w)
        tid = w.workflow()["task_id"]
        fail(w, r["id"], "crash", "ClosedResourceError()")
        assert row(w, r["id"])["status"] == "running" and pending(w, r["id"]) is None
        w.clock.advance(timedelta(minutes=10))
        fail(w, r["id"], "crash", "ClosedResourceError()")
        assert pending(w, r["id"]) == {"kind": "failure", "error": "crash"}
        resumes = [p["how"] for p in w.prompts_for(r)[1:]]
        assert resumes == ["resume"]  # resumed once, never twice
        w.record(
            "1 a step run's second crash 10 min later: one question",
            crashes=crash_kinds(w, tid),
            resumes=resumes,
            items=items(w, "crash.first", "crash.second"),
        )
        write_world_artifact(w, ARTIFACT, "crash_10_min")
    finally:
        w.stop()


# usage-limit recovery Task 2
def test_crash_over_the_limit_waits_for_the_reset(tmp_path, monkeypatch):
    """A crash on an account still over its usage limit (the SDK's read
    after the limit closed the session) waits for the reset instead of
    retrying into the limit: one `run.limit_wait`, no `crash.first`."""
    w = M4RWorld(tmp_path, monkeypatch)
    w.orchestrator_first = False  # orchestrator first: the operator's card
    w.start()
    try:
        cool_down(w, "claude-b", 3 * H)
        r = manual_run(w, "Crashes over the limit")
        assert r["account"] == "claude-a"
        cool_down(w, "claude-a", H)
        base, prompts = sent(w), len(w.prompts_for(r))
        fail(w, r["id"], "crash", "ClosedResourceError()")
        waiting = row(w, r["id"])
        assert waiting == {"status": "running", "account": "claude-a", "live": False}
        assert pending(w, r["id"]) is None
        [wait] = w.run_events(r, "run.limit_wait")
        assert wait["cause"] == "crash_over_limit" and wait["until"]
        assert crash_kinds(w, r["task_id"]) == []
        assert len(w.prompts_for(r)) == prompts, "resumed into the limit"
        w.tick(minutes=59)
        assert row(w, r["id"])["live"] is False and pending(w, r["id"]) is None
        w.tick(minutes=2)
        resumed = row(w, r["id"])
        assert resumed == {"status": "running", "account": "claude-a", "live": True}
        new = w.prompts_for(r)[prompts:]
        assert [p["how"] for p in new] == ["resume"]
        assert new[0]["prompt"].startswith(CONTINUE)
        assert crash_kinds(w, r["task_id"]) == []
        assert w.telegram.sent[base:] == []
        w.record(
            "1 a crash while the account is over its limit waits for the reset",
            waiting=waiting,
            cause=wait["cause"],
            crashes=crash_kinds(w, r["task_id"]),
            items=items(w, "capacity.waiting"),
        )
        w.record(
            "2 at the reset the run resumes its session once",
            run=resumed,
            how=[p["how"] for p in new],
            ended=[e["how"] for e in w.run_events(r, "run.limit_wait_ended")],
        )
        write_world_artifact(w, ARTIFACT, "crash_over_limit")
    finally:
        w.stop()


# end usage-limit recovery Task 2


def test_crash_window_edges_for_manual_runs(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        out = {}
        for title, gap, asks in (
            ("At thirty", timedelta(minutes=30), True),
            ("Past thirty", timedelta(minutes=30, seconds=1), False),
        ):
            r = manual_run(w, title)
            fail(w, r["id"], "crash", "ClosedResourceError()")
            assert row(w, r["id"])["status"] == "running"
            w.clock.advance(gap)
            fail(w, r["id"], "crash", "ClosedResourceError()")
            q = pending(w, r["id"])
            assert (q is not None) is asks, (title, q)
            if not asks:
                assert row(w, r["id"])["status"] == "running"
            out[title] = {"crashes": crash_kinds(w, r["task_id"]), "question": q}
        w.record("1 30:00 later is the second crash; 30:01 later a first", **out)
        write_world_artifact(w, ARTIFACT, "crash_window")
    finally:
        w.stop()


def test_never_started_at_the_cap_restarts_once_then_asks(tmp_path, monkeypatch):
    for bad in (1501, 86400):
        with pytest.raises(ValidationError):
            HeartbeatSettings(session_start_seconds=bad)
    assert HeartbeatSettings(session_start_seconds=1500).session_start_seconds == 1500
    w = M4RWorld(
        tmp_path,
        monkeypatch,
        heartbeat={
            "session_start_seconds": 1500,
            "silent_minutes": 120,
            "no_progress_minutes": 240,
        },
    )
    w.start()
    try:
        first = manual_run(w, "Never starts")
        tid = first["task_id"]
        drop_session(w, first["id"])
        w.tick(minutes=26)
        second = newest_run(w, tid)
        assert second["id"] != first["id"]
        assert row(w, first["id"])["status"] == "stopped"
        drop_session(w, second["id"])
        w.tick(minutes=26)
        assert newest_run(w, tid)["id"] == second["id"], "restarted a second time"
        assert pending(w, second["id"]) == {"kind": "failure", "error": "crash"}
        w.record(
            "1 never_started at session_start_seconds 1500: one restart, one question",
            crashes=crash_kinds(w, tid),
            runs=[row(w, first["id"])["status"], row(w, second["id"])["status"]],
        )
        write_world_artifact(w, ARTIFACT, "never_started_cap")
    finally:
        w.stop()


# --- stalls -------------------------------------------------------------------


def test_manual_run_first_stall_resumes_quietly_second_interrupts(
    tmp_path, monkeypatch
):
    w = M4RWorld(tmp_path, monkeypatch)
    w.orchestrator_first = False  # orchestrator first: the operator's card
    w.start()
    try:
        r = manual_run(w, "Hangs twice")
        base = sent(w)
        w.agents.hang(r)
        w.tick_until("silent", limit_minutes=25)
        assert row(w, r["id"])["status"] == "running" and pending(w, r["id"]) is None
        assert items(w, "stall.first") == [["stall.first", "unread"]]
        assert w.telegram.sent[base:] == []
        w.agents.session_started(r, "sess-2")
        w.agents.hang(r)
        w.tick_until("silent", limit_minutes=25)
        assert pending(w, r["id"]) == {"kind": "failure", "error": "stalled"}
        assert items(w, "stall.first", "stall.second") == [
            ["stall.first", "unread"],
            ["stall.second", "interrupt"],
        ]
        w.record(
            "1 a manual run's first stall resumes quietly; the second asks once",
            items=items(w, "stall.first", "stall.second"),
            stalls=[[s["seq"], s["outcome"]] for s in w.stall_rows()],
        )
        # control: the second stall's interrupt is pushed in this world
        w.record("control: the second stall is pushed", pushed=pushed(w, base))
        write_world_artifact(w, ARTIFACT, "manual_stalls")
    finally:
        w.stop()


# --- restart ------------------------------------------------------------------


def test_restart_reattaches_and_sends_nothing(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.orchestrator_first = False  # orchestrator first: the operator's card
    w.start()
    try:
        r = manual_run(w, "Survives a restart")
        base = sent(w)
        w.restart()
        w.settle()
        assert row(w, r["id"]) == {
            "status": "running",
            "account": r["account"],
            "live": True,
        }
        assert w.prompts_for(r)[-1]["how"] == "resume"
        assert w.telegram.sent[base:] == []
        w.record(
            "1 a restart reattaches the live run, says nothing", run=row(w, r["id"])
        )
        control(w, r["id"], sent(w))
        write_world_artifact(w, ARTIFACT, "restart_reattaches")
    finally:
        w.stop()


def test_restart_rearms_a_quiet_wait(tmp_path, monkeypatch):
    """A workflow step run waits for its account's reset across a restart."""
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        r = step_run(w)
        other = "claude-b" if r["account"] == "claude-a" else "claude-a"
        cool_down(w, other, 3 * H)
        fail(w, r["id"], "rate_limit", limit_text(w, 30 * timedelta(minutes=1)))
        assert row(w, r["id"])["live"] is False and w.question() is None
        base, prompts = sent(w), len(w.prompts_for(r))
        w.restart()
        w.settle()
        # not resumed at once on the limited account, not failed, not asked
        assert row(w, r["id"]) == {
            "status": "running",
            "account": r["account"],
            "live": False,
        }
        assert len(w.prompts_for(r)) == prompts and pending(w, r["id"]) is None
        w.tick(minutes=31)
        assert row(w, r["id"]) == {
            "status": "running",
            "account": r["account"],
            "live": True,
        }
        new = w.prompts_for(r)[prompts:]
        assert [p["how"] for p in new] == ["resume"]
        assert new[0]["prompt"].startswith(CONTINUE)
        assert w.step("review_pr", "running")["run_id"] == r["id"]
        assert w.telegram.sent[base:] == [] and w.stall_rows() == []
        w.record(
            "1 a step run's quiet wait survives a restart and resumes at the reset",
            run=row(w, r["id"]),
            how=[p["how"] for p in new],
            items=items(w, "capacity.waiting"),
        )
        control(w, r["id"], sent(w))
        write_world_artifact(w, ARTIFACT, "restart_rearms")
    finally:
        w.stop()


def test_a_wait_moves_when_another_account_frees_first(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.orchestrator_first = False  # orchestrator first: the operator's card
    w.start()
    try:
        cool_down(w, "claude-b", 30 * timedelta(minutes=1))
        r = manual_run(w, "Keep the password")
        real_session(w, r)
        base = sent(w)
        fail(w, r["id"], "rate_limit", limit_text(w, 2 * H))
        assert row(w, r["id"])["live"] is False
        w.tick(minutes=31)
        moved = row(w, r["id"])
        assert moved == {"status": "running", "account": "claude-b", "live": True}
        assert w.prompts_for(r)[-1]["prompt"].startswith(CONTINUE)
        assert [e["how"] for e in w.run_events(r, "run.limit_wait_ended")] == ["moved"]
        assert w.telegram.sent[base:] == [] and pending(w, r["id"]) is None
        w.record(
            "1 waiting for a 2 h reset; claude-b frees at 30 min: moved there",
            run=moved,
            items=items(w, "capacity.waiting", "run.account_moved"),
        )
        control(w, r["id"], sent(w))
        write_world_artifact(w, ARTIFACT, "wait_then_move")
    finally:
        w.stop()


# --- fix round 1 --------------------------------------------------------------


def test_never_started_restart_queued_past_the_window_still_asks(tmp_path, monkeypatch):
    """The restart waits 40 min in the queue (every Claude account cools):
    the restarted run's never_started comes ~50 min after the first, outside
    the 30-minute window, and must still be the second crash."""
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        first = manual_run(w, "Never starts")
        tid = first["task_id"]
        drop_session(w, first["id"])
        for alias in ("claude-a", "claude-b"):
            cool_down(w, alias, 40 * timedelta(minutes=1))
        w.tick(minutes=6)  # never_started at 5 min: restarted, queued
        assert row(w, first["id"])["status"] == "stopped"
        assert w.call(w.core.get_task, tid).status == "queued"
        assert crash_kinds(w, tid) == ["crash.first"]
        w.tick(minutes=36)  # the accounts reset: the restart starts
        second = newest_run(w, tid)
        assert second["id"] != first["id"]
        drop_session(w, second["id"])
        w.tick(minutes=6)
        assert newest_run(w, tid)["id"] == second["id"], "restarted a second time"
        assert pending(w, second["id"]) == {"kind": "failure", "error": "crash"}
        assert crash_kinds(w, tid) == ["crash.first", "crash.second"]
        w.record(
            "1 never_started, the restart queued 40 min, never_started again:"
            " one question",
            crashes=crash_kinds(w, tid),
        )
        write_world_artifact(w, ARTIFACT, "never_started_queued")
    finally:
        w.stop()


def test_waiting_runs_lend_their_global_slots(tmp_path, monkeypatch):
    """max_concurrent_runs 2, both taken by Claude runs waiting for a reset:
    a Codex task still starts (the account slots stay held)."""
    w = M4RWorld(tmp_path, monkeypatch)
    w.edit_settings(max_concurrent_runs=2)
    w.start()
    try:
        runs = [manual_run(w, "First"), manual_run(w, "Second")]
        assert sorted(r["account"] for r in runs) == ["claude-a", "claude-b"]
        for r in runs:
            fail(w, r["id"], "rate_limit", limit_text(w, 2 * H))
            assert row(w, r["id"])["live"] is False and pending(w, r["id"]) is None
        cx = w.api(
            "POST",
            "/api/tasks",
            json={"title": "Codex work", "repo": "app", "runtime": "codex",
                  "start": True},
        )  # fmt: skip
        assert cx.status_code == 201, cx.text
        got = w.wait(
            lambda: (
                (rs := w.api("GET", f"/api/tasks/{cx.json()['id']}").json()["runs"])
                and rs[0]
            ),
            "the Codex run",
        )
        assert got["account"] == "codex-a" and got["status"] == "running"
        # the waiting runs' cards say so, with the reset time
        cards = [w.api("GET", f"/api/tasks/{r['task_id']}/card").json() for r in runs]
        assert all(c["waiting_until"] for c in cards)
        assert all(c["state"] == "working" for c in cards)
        assert (
            w.api("GET", f"/api/tasks/{cx.json()['id']}/card").json()["waiting_until"]
            is None
        )
        w.record(
            "1 two Claude runs wait for a reset; a Codex task still starts",
            codex={"account": got["account"], "status": got["status"]},
            waiting_until=[c["waiting_until"] for c in cards],
        )
        write_world_artifact(w, ARTIFACT, "waits_lend_slots")
    finally:
        w.stop()


# --- fix round 2 --------------------------------------------------------------


def live_sessions(w: M4RWorld) -> int:
    def go() -> int:
        return sum(
            1
            for r in w.core.list_runs(statuses=("starting", "running"))
            if w.manager.runtimes[r.runtime].has_session(r.id)
        )

    return w.call(go)


def test_resumed_waits_never_exceed_the_cap(tmp_path, monkeypatch):
    """max_concurrent_runs 2: two Claude runs wait (their slots lent), a
    Codex run takes one; at the reset only one wait resumes (2 live), the
    other resumes once the Codex run stops. The heartbeat is slowed so the
    Codex run stays live for the hour."""
    w = M4RWorld(
        tmp_path,
        monkeypatch,
        heartbeat={"silent_minutes": 240, "no_progress_minutes": 240},
    )
    w.edit_settings(max_concurrent_runs=2)
    w.start()
    try:
        runs = [manual_run(w, "First"), manual_run(w, "Second")]
        for r in runs:
            fail(w, r["id"], "rate_limit", limit_text(w, H))
        assert w.call(w.manager._lent_waits) == 2
        cx = w.api(
            "POST",
            "/api/tasks",
            json={"title": "Codex work", "repo": "app", "runtime": "codex",
                  "start": True},
        )  # fmt: skip
        assert cx.status_code == 201, cx.text
        codex = w.wait(
            lambda: (
                (rs := w.api("GET", f"/api/tasks/{cx.json()['id']}").json()["runs"])
                and rs[0]
            ),
            "the Codex run",
        )
        assert live_sessions(w) == 1
        peak = 0
        for _ in range(62):  # past the reset, one minute at a time
            w.tick(minutes=1)
            peak = max(peak, live_sessions(w))
        assert peak == 2, "more live sessions than max_concurrent_runs"
        live = [row(w, r["id"])["live"] for r in runs]
        assert sorted(live) == [False, True]
        assert w.call(w.manager._lent_waits) == 1
        w.call(w.manager.stop, codex["id"])
        w.tick(minutes=1)
        assert [row(w, r["id"])["live"] for r in runs] == [True, True]
        assert live_sessions(w) == 2 and w.call(w.manager._lent_waits) == 0
        w.record(
            "1 cap 2, two waits and a Codex run: one wait resumes at the reset,"
            " the other when the Codex run stops",
            peak=peak,
            after_reset=sorted(live),
            after_stop=[True, True],
        )
        write_world_artifact(w, ARTIFACT, "resume_respects_cap")
    finally:
        w.stop()


def test_a_stopped_wait_lends_no_slot(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        cool_down(w, "claude-b", 3 * H)
        r = manual_run(w, "Stopped while waiting")
        fail(w, r["id"], "rate_limit", limit_text(w, H))
        assert w.call(w.manager._lent_waits) == 1
        w.call(w.manager.stop, r["id"])
        assert w.call(w.manager._lent_waits) == 0  # before any tick
        w.tick(minutes=1)
        ended = [e["how"] for e in w.run_events(r, "run.limit_wait_ended")]
        assert ended == ["changed"]
        w.record("1 a stopped wait lends no slot", ended=ended)
        write_world_artifact(w, ARTIFACT, "stopped_wait")
    finally:
        w.stop()


# --- gate (carry 10): Scout and the backlog use the shared slot rule ---------
# Ways it can fail: Scout or the spare-quota backlog counts a run waiting for
# a reset as holding its slot (they never start while a wait lends one), or
# they ignore the cap altogether (they start while every slot is live).


def _wait_and_fill(w: M4RWorld) -> dict:
    """max_concurrent_runs 1: a Claude run on claude-a waits for a reset 2 h
    away (its slot lent) and a Codex run takes that slot. claude-b's short
    cooldown makes the run wait instead of moving, then ends with no tick
    (a tick would move the wait onto it)."""
    cool_down(w, "claude-b", timedelta(minutes=30))
    r = manual_run(w, "Waits for its reset")
    assert r["account"] == "claude-a"
    fail(w, r["id"], "rate_limit", limit_text(w, 2 * H))
    assert row(w, r["id"]) == {
        "status": "running",
        "account": "claude-a",
        "live": False,
    }
    assert w.call(w.manager._lent_waits) == 1
    cx = w.api(
        "POST",
        "/api/tasks",
        json={"title": "Codex work", "repo": "app", "runtime": "codex", "start": True},
    )
    assert cx.status_code == 201, cx.text
    codex = w.wait(
        lambda: (
            (rs := w.api("GET", f"/api/tasks/{cx.json()['id']}").json()["runs"])
            and rs[0]
        ),
        "the Codex run",
    )
    assert codex["status"] == "running"
    w.clock.advance(timedelta(minutes=31))  # claude-b is free again
    return codex


def _claude_tasks(w: M4RWorld, before: set[str]) -> list[dict]:
    return [
        r
        for r in w.rows(
            "SELECT t.id, r.account FROM tasks t JOIN runs r ON r.task_id = t.id"
        )
        if r["id"] not in before
    ]


def test_scout_takes_a_slot_a_wait_lends(tmp_path, monkeypatch):
    from switchboard.improve import scout
    from tests.e2e.p5a_harness import ImproveWorld
    from tests.e2e.test_p1_backlog import weekly

    w = ImproveWorld(tmp_path, monkeypatch)
    w.edit_settings(max_concurrent_runs=1)
    w.start()
    try:
        codex = _wait_and_fill(w)
        weekly(w, "claude-b", 10, 12 * H)
        before = {t["id"] for t in w.rows("SELECT id FROM tasks")}

        def go() -> str | None:
            return w.call(
                scout.run_scout, w.core, w.engine, w.config.settings, now=w.clock()
            )

        assert go() is None, "Scout started with every slot live"
        assert _claude_tasks(w, before) == []
        w.call(w.manager.stop, codex["id"])
        task_id = go()
        assert task_id, "Scout did not take the slot the wait lends"
        started = _claude_tasks(w, before)
        assert [r["account"] for r in started] == ["claude-b"]
        w.record(
            "gate a wait lends its slot to Scout; a live slot does not",
            full=None,
            lent=[r["account"] for r in started],
        )
        write_world_artifact(w, ARTIFACT, "scout_lent_slot")
    finally:
        w.stop()


def test_backlog_takes_a_slot_a_wait_lends(tmp_path, monkeypatch):
    from switchboard.jobs import spare_quota
    from tests.e2e.test_p1_backlog import add, weekly

    w = M4RWorld(tmp_path, monkeypatch)
    w.edit_settings(max_concurrent_runs=1)
    w.start()
    try:
        codex = _wait_and_fill(w)
        add(w, "Write the missing docstrings")
        weekly(w, "claude-b", 60, 23 * H)
        before = {t["id"] for t in w.rows("SELECT id FROM tasks")}

        def go() -> None:
            w.call(
                spare_quota.run, w.core, w.clock(), manager=w.manager, config=w.config
            )

        go()
        assert _claude_tasks(w, before) == [], (
            "the backlog started with every slot live"
        )
        w.call(w.manager.stop, codex["id"])
        go()
        started = _claude_tasks(w, before)
        assert [r["account"] for r in started] == ["claude-b"], (
            "the backlog did not take the slot the wait lends"
        )
        w.record(
            "gate a wait lends its slot to the backlog; a live slot does not",
            full=[],
            lent=[r["account"] for r in started],
        )
        write_world_artifact(w, ARTIFACT, "backlog_lent_slot")
    finally:
        w.stop()


# --- final review I1: a crash restart keeps the task's account pin -----------
# Ways it can fail: the restart of a pinned task's run (crash with no
# session) calls `start_task` without the pin, so `_start` picks any account
# (the least used, here the operator's main one) and spends quota the
# operator kept back; or the restart is refused and asks instead.


def test_crash_restart_keeps_the_backlog_pin(tmp_path, monkeypatch):
    from switchboard.jobs import backlog, spare_quota
    from tests.e2e.test_p1_backlog import add, weekly

    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        add(w, "Write the missing docstrings")
        weekly(w, "claude-a", 5, 6 * 24 * H)  # main account: least used
        weekly(w, "claude-b", 60, 23 * H)  # spare quota near its reset
        w.call(spare_quota.run, w.core, w.clock(), manager=w.manager, config=w.config)
        tid = w.rows("SELECT task_id FROM backlog")[0]["task_id"]
        assert tid and w.call(backlog.pinned_account, w.core, tid) == "claude-b"
        first = newest_run(w, tid)
        assert first["account"] == "claude-b"
        drop_session(w, first["id"])
        fail(w, first["id"], "crash", "ClosedResourceError()")
        second = newest_run(w, tid)
        assert second["id"] != first["id"], "the crash did not restart the task"
        assert row(w, first["id"])["status"] == "stopped"
        assert pending(w, first["id"]) is None
        assert second["account"] == "claude-b", (
            f"the restart left the pin: ran on {second['account']}"
        )
        w.record(
            "I1 a pinned backlog task's crash restart stays on its account",
            pinned="claude-b",
            runs=[first["account"], second["account"]],
            crashes=crash_kinds(w, tid),
        )
        write_world_artifact(w, ARTIFACT, "crash_keeps_pin")
    finally:
        w.stop()
