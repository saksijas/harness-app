"""P2e Task 3: a task's pipeline stage and its one next action
(`TaskOut.stage`, `TaskOut.next_action`), one world per task state of the
Phase 2e plan's Review Focus 2, plus a manual task and a stack review.

Each world drives the real daemon to the state and reads the task twice
(`GET /api/tasks/{id}` and its row in `GET /api/tasks`); both must agree.
The artifact `p2e_stage.e2e.json` is also the table the dashboard's resolver
is checked against (`web/lib/status.test.ts` reads it).

Ways this could lie, written down before the code:
1. the stage is read from the workflow's status only, so a correction build
   after failed checks looks like a first build (no failed Check, no round);
2. a correction's round counts the initial build, or its cap is not the
   delivery's cycle cap;
3. the plan gate and a failure question both read "answer", so the
   dashboard cannot tell "approve the plan" from "retry";
4. a stall reads like any other failure (no `stalled` reason);
5. a capacity wait reads as working (the step is open) instead of waiting;
6. the PR stage ignores the watch: failing checks, a merge or a close all
   read "PR open";
7. a cancelled delivery still shows its open stage as current;
8. the list and the detail compute different stages (two code paths);
9. a manual task gets the five delivery stages instead of its one.
"""

from datetime import timedelta

from switchboard.core import account_state
from tests.e2e.m4_harness import (
    CHANGE,
    QUEUE_PY,
    Agents,
    World,
    open_run,
    packet,
    to_build,
    write_world_artifact,
)
from tests.e2e.m4b_harness import StackWorld
from tests.e2e.m4r_harness import M4RWorld
from tests.e2e.p2_harness import P2World
from tests.e2e.test_p2_fixup import deliver_original
from tests.e2e.test_p2_poller import CHECK_FAIL

ARTIFACT = "p2e_stage"
FAILING_TEST = "def test_unlocked_is_202():\n    assert 1 == 2\n"
PASSING_TEST = "def test_unlocked_is_202():\n    assert 202 == 202\n"
P1 = packet("p1", "core/queue.py", (1, 2), "An unlocked task must answer 202.")
P2 = packet("p2", "core/queue.py", (5, 6), "The 202 name is not used.")
FAILED_CHECKS = {"required": [CHECK_FAIL], "all": [CHECK_FAIL]}
CAP3 = {"max_correction_cycles": 3}


def _read(w: World, tid: str) -> dict:
    """The task's status, stage and next action, from its detail; the same
    three from its row in the task list (fail mode 8)."""
    detail = w.api("GET", f"/api/tasks/{tid}").json()
    row = next(t for t in w.api("GET", "/api/tasks").json() if t["id"] == tid)
    keys = ("status", "mode", "stage", "next_action")
    got = {k: detail[k] for k in keys}
    assert {k: row[k] for k in keys} == got, "the list and the detail differ"
    return got


def _check(got: dict, current, states: dict, reason: str, action: str) -> None:
    stage = got["stage"]
    assert stage["current"] == current, stage
    assert stage["states"] == states, stage
    assert stage["reason"] == reason, stage
    assert got["next_action"]["kind"] == action, got["next_action"]


def _states(**over: str) -> dict:
    base = dict.fromkeys(("plan", "build", "check", "review", "pr"), "waiting")
    return {**base, **over}


def _record(w: World, world: str, tid: str, got: dict) -> None:
    w.record(world, task=tid, **got)
    write_world_artifact(w, ARTIFACT, world)


def _first_review(w: World, a: Agents, seen: set[str], files: dict) -> tuple:
    """Plan, gate approved, a build with `files`, its checks, up to the
    running review: (task id, review step, review run)."""
    _, brun = to_build(w, a, seen)
    a.build(brun, files=files, message="queue: 409 for a locked task")
    a.finish(brun)
    rstep, rrun = open_run(w, "review", seen)
    return w.workflow()["task_id"], rstep, rrun


# --- 1. draft -------------------------------------------------------------------------


def test_draft(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        r = w.api("POST", "/api/tasks", json={
            "title": "Draft delivery", "repo": "app", "mode": "deliver",
            "body": "Make POST /queue answer 409.", "start": False,
        })  # fmt: skip
        assert r.status_code == 201, r.text
        tid = r.json()["id"]
        got = _read(w, tid)
        assert got["status"] == "draft"
        _check(got, "plan", _states(), "draft", "none")
        assert got["stage"]["round"] == 0 and got["stage"]["round_cap"] == 5
        _record(w, "draft", tid, got)
    finally:
        w.stop()


# --- 2. waiting at the plan gate ------------------------------------------------------


def test_plan_gate(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        tid = w.admit("Plan gate", "Make POST /queue answer 409.")
        _, prun = open_run(w, "plan", set())
        a.plan(prun)
        a.finish(prun)
        w.wait(w.question, "the plan gate")
        got = _read(w, tid)
        _check(got, "plan", _states(plan="current"), "plan_gate", "approve_plan")
        assert got["next_action"]["href"] == f"/tasks/{tid}/plan"
        assert got["next_action"]["label"] == "Review plan"
        _record(w, "plan_gate", tid, got)
    finally:
        w.stop()


# --- 3. building in round 2 of 3 ------------------------------------------------------


def test_build_round_2(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, delivery=CAP3)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, _, rrun = _first_review(w, a, seen, CHANGE)
        a.review(rrun, verdict="corrections_required", packets=[P1])
        a.finish(rrun)
        cstep, crun = open_run(w, "build", seen)
        refs = [p["ref"] for p in cstep["input"]["correction_set"]["packets"]]
        fixed = {"core/queue.py": QUEUE_PY + "\n\nUNLOCKED = 202\n"}
        addressed = [{"packet_id": r, "status": "fixed", "note": "done"} for r in refs]
        a.build(crun, files=fixed, message="fix 1", addressed=addressed)
        a.finish(crun)
        _, r2run = open_run(w, "review", seen)
        a.review(r2run, verdict="corrections_required", packets=[P2],
                 resolved=[{"packet_id": r, "status": "resolved", "note": ""}
                           for r in refs])  # fmt: skip
        a.finish(r2run)
        _, c2run = open_run(w, "build", seen)
        got = _read(w, tid)
        _check(got, "build",
               _states(plan="done", build="current", check="done", review="failed"),
               "fixing_review", "open_run")  # fmt: skip
        assert (got["stage"]["round"], got["stage"]["round_cap"]) == (2, 3)
        assert got["next_action"]["href"] == f"/runs/{c2run['id']}"
        _record(w, "build_round_2", tid, got)
    finally:
        w.stop()


# --- 4. checks failed -----------------------------------------------------------------


def test_checks_failed(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, delivery=CAP3)
    w.start()
    try:
        a, seen = Agents(w), set()
        _, brun = to_build(w, a, seen)
        tid = w.workflow()["task_id"]
        a.build(brun, files={**CHANGE, "tests/test_unlocked.py": FAILING_TEST},
                message="queue: 409 for a locked task")  # fmt: skip
        a.finish(brun)
        cstep, _ = open_run(w, "build", seen)
        assert cstep["purpose"] == "correction"
        got = _read(w, tid)
        _check(got, "build", _states(plan="done", build="current", check="failed"),
               "fixing_checks", "open_run")  # fmt: skip
        assert (got["stage"]["round"], got["stage"]["round_cap"]) == (1, 3)
        _record(w, "checks_failed", tid, got)
    finally:
        w.stop()


# --- 5. review asked for changes ------------------------------------------------------


def test_review_changes(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, delivery=CAP3)
    w.start()
    try:
        a, seen = Agents(w), set()
        tid, _, rrun = _first_review(w, a, seen, CHANGE)
        a.review(rrun, verdict="corrections_required", packets=[P1])
        a.finish(rrun)
        open_run(w, "build", seen)
        got = _read(w, tid)
        _check(got, "build",
               _states(plan="done", build="current", check="done", review="failed"),
               "fixing_review", "open_run")  # fmt: skip
        assert got["stage"]["round"] == 1
        _record(w, "review_changes", tid, got)
    finally:
        w.stop()


# --- 6, 7. a PR with failing checks; merged -------------------------------------------


def test_pr_failing_checks(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        f = deliver_original(w, Agents(w))
        tid = f["task"]
        w.pr_read(1, headRefOid=f["head"], headRefName=f["branch"])
        w.poll()
        got = _read(w, tid)
        done4 = dict.fromkeys(("plan", "build", "check", "review"), "done")
        _check(got, "pr", {**done4, "pr": "current"}, "watching", "open_pr")
        w.pr_read(1, checks=FAILED_CHECKS)
        w.advance(5)
        w.poll()
        got = _read(w, tid)
        _check(got, "pr", {**done4, "pr": "failed"}, "checks_failing", "open_pr")
        assert got["next_action"]["href"] == "https://github.com/octo/app/pull/1"
        _record(w, "pr_failing_checks", tid, got)
    finally:
        w.stop()


def test_merged(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        f = deliver_original(w, Agents(w))
        tid = f["task"]
        w.pr_read(1, headRefOid=f["head"], headRefName=f["branch"])
        w.poll()
        w.pr_read(1, state="MERGED", mergedAt="2026-10-05T10:00:00Z")
        w.advance(5)
        w.poll()
        got = _read(w, tid)
        done = dict.fromkeys(("plan", "build", "check", "review", "pr"), "done")
        _check(got, "pr", done, "merged", "open_pr")
        _record(w, "merged", tid, got)
    finally:
        w.stop()


# --- 8. cancelled ---------------------------------------------------------------------


def test_cancelled(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        tid = w.admit("Cancelled", "Make POST /queue answer 409.")
        open_run(w, "plan", set())
        r = w.api("POST", f"/api/tasks/{tid}/close", json={"status": "cancelled"})
        assert r.status_code == 200, r.text
        w.settle()
        got = _read(w, tid)
        skipped = dict.fromkeys(("plan", "build", "check", "review", "pr"), "skipped")
        _check(got, "plan", skipped, "cancelled", "none")
        _record(w, "cancelled", tid, got)
    finally:
        w.stop()


# --- 9. stuck (a build that stalled twice) --------------------------------------------


def test_stuck(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = w.agents, set()
        _, brun = to_build(w, a, seen)
        tid = w.workflow()["task_id"]
        a.hang(brun)
        w.mark()
        w.tick_until("silent", limit_minutes=25)
        _, rrun = open_run(w, "build", seen)
        a.hang(rrun)
        w.mark()
        w.tick_until("silent", limit_minutes=25)
        q = w.wait(w.question, "the stall question")
        assert q["body"]["error_kind"] == "stalled"
        got = _read(w, tid)
        _check(got, "build", _states(plan="done", build="failed"), "stalled", "retry")
        assert got["next_action"]["href"] == f"/questions/{q['id']}"
        _record(w, "stuck", tid, got)
    finally:
        w.stop()


# --- 10. capacity-blocked -------------------------------------------------------------


def test_capacity_blocked(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        until = w.clock.now + timedelta(hours=3)
        for alias in ("claude-a", "claude-b"):
            w.call(account_state.set_typed_cooldown, w.core, alias, until,
                   "weekly", "weekly limit reached")  # fmt: skip
        tid = w.admit("Capacity", "Make POST /queue answer 409.")
        w.wait(lambda: w.step("plan", "waiting_capacity"), "the plan waiting", 30)
        got = _read(w, tid)
        _check(got, "plan", _states(plan="current"), "capacity", "none")
        _record(w, "capacity_blocked", tid, got)
    finally:
        w.stop()


# --- a manual task, and a stack review ------------------------------------------------


def test_manual_running(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        r = w.api("POST", "/api/tasks", json={
            "title": "Manual", "repo": "app", "mode": "code", "start": True,
        })  # fmt: skip
        assert r.status_code == 201, r.text
        tid = r.json()["id"]
        run = w.wait(
            lambda: next(iter(w.api("GET", f"/api/tasks/{tid}").json()["runs"]), None),
            "the manual run",
        )
        got = _read(w, tid)
        assert got["stage"]["kind"] == "manual"
        assert (got["stage"]["round"], got["stage"]["round_cap"]) == (None, None)
        _check(got, None, {"build": "current"}, "running", "open_run")
        assert got["next_action"]["href"] == f"/runs/{run['id']}"
        _record(w, "manual_running", tid, got)
    finally:
        w.stop()


def test_stack_reviewing(tmp_path, monkeypatch):
    w = StackWorld(tmp_path, monkeypatch)
    w.start()
    try:
        got_review = w.create((11, 12))
        _, run = w.open_stack_run("review_pr", 11)
        got = _read(w, got_review.task_id)
        assert got["stage"]["kind"] == "stack"
        _check(got, "pr:11",
               {"pr:11": "current", "pr:12": "waiting", "stack": "waiting"},
               "reviewing", "open_run")  # fmt: skip
        assert got["next_action"]["href"] == f"/runs/{run['id']}"
        _record(w, "stack_reviewing", got_review.task_id, got)
    finally:
        w.stop()
