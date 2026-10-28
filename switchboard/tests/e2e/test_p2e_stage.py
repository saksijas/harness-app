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

031 Task 14: Deliver went with B, so a delivery's mid-way states (the plan
gate, a correction round, failed checks, review changes, a stall, a capacity
wait, a cancel) are its history rows as an older daemon left them, written
raw (`_history`): the stage is read from those rows, as before. The draft is
a composed draft (mode deliver now composes); the PR worlds are an older
daemon's delivery whose PR is still watched; the manual and stack worlds are unchanged.
"""


from switchboard.core.store import new_id
from switchboard.workflow import questions, transitions
from tests.e2e.m4_harness import World, write_world_artifact
from tests.e2e.m4b_harness import StackWorld
from tests.e2e.p2_harness import P2World
from tests.e2e.test_p2_poller import CHECK_FAIL
from tests.workflow_fixtures import history_task

ARTIFACT = "p2e_stage"
FAILED_CHECKS = {"required": [CHECK_FAIL], "all": [CHECK_FAIL]}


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


def _compose_on(w: World) -> None:
    """031 Task 14: mode deliver composes (the harness pins compose off)."""
    path = w.cfg / "switchboard.yaml"
    path.write_text(path.read_text().replace(
        "compose:\n  enabled: false", "compose:\n  enabled: true", 1
    ))  # fmt: skip


def _history(
    w: World,
    title: str,
    steps: list[tuple],
    *,
    cap: int = 5,
    cycles: int = 0,
    question: tuple[str, dict] | None = None,
    task_status: str = "active",
) -> dict:
    """031 Task 14: a delivery as an older daemon left it mid-way, its rows
    written raw (nothing drives a Deliver workflow now). `steps`: (kind,
    state, opts) in order; opts may carry `purpose`, `input`, `candidate`
    (a freeze's: the candidate the later steps name), `validation`
    ("passed" | "failed"), `verdict` ("approved" |
    "corrections_required") and `run` (an open step's run). `question`: a
    pending workflow question (kind, body) on the last step. {task, runs}."""

    def write() -> dict:
        core = w.core
        tid = history_task(core, title=title)  # mode deliver, as it was
        wf = transitions.create_workflow(
            core, task_id=tid, personas={}, cycle_cap=cap, branch=f"sb/{tid}",
            base_ref="main", repo_slug="octo/app",
        )  # fmt: skip
        first = transitions.admit(
            core, wf, by="operator", via="api", start_sha="c" * 40, message_id=None
        )
        runs: dict[str, str] = {}
        with core.tx():
            core.conn.execute(
                "UPDATE tasks SET status = ? WHERE id = ?", (task_status, tid)
            )
            core.conn.execute(
                "UPDATE workflows SET cycles_used = ? WHERE id = ?", (cycles, wf)
            )
            cand: str | None = None
            last: str | None = None
            for n, (kind, state, opts) in enumerate(steps):
                if n == 0 and kind == "plan":
                    sid = first
                else:
                    sid = transitions.insert_step_tx(
                        core, wf, kind, purpose=opts.get("purpose", "initial"),
                        input=opts.get("input"), candidate_id=cand,
                    )  # fmt: skip
                if opts.get("candidate"):
                    cand = new_id("cd")
                    core.conn.execute(
                        "INSERT INTO candidates (id, workflow_id, step_id, seq,"
                        " branch, head_sha, tree_sha, base_sha, target_ref,"
                        " target_sha, changed_json, files_changed, status,"
                        " created_at, updated_at) VALUES (?, ?, ?, (SELECT"
                        " COUNT(*) + 1 FROM candidates WHERE workflow_id = ?), ?,"
                        " ?, ?, ?, 'refs/switchboard/target/main', ?, '[]', 1,"
                        " 'frozen', ?, ?)",
                        (cand, wf, sid, wf, f"sb/{tid}", new_id("a")[2:].ljust(40, "a"),
                         "b" * 40, "c" * 40, "c" * 40, core.now(), core.now()),
                    )  # fmt: skip
                if kind in ("validate", "review") and cand is not None:
                    core.conn.execute(
                        "UPDATE workflow_steps SET candidate_id = ? WHERE id = ?",
                        (cand, sid),
                    )
                if (v := opts.get("validation")) is not None:
                    core.conn.execute(
                        "INSERT INTO validations (id, candidate_id, attempt, status,"
                        " config_digest, evidence_digest, started_at, finished_at)"
                        " VALUES (?, ?, 1, ?, ?, ?, ?, ?)",
                        (new_id("va"), cand, v, "sha256:" + "c" * 64,
                         "sha256:" + "d" * 64, core.now(), core.now()),
                    )  # fmt: skip
                if (vd := opts.get("verdict")) is not None:
                    oid = new_id("so")
                    core.conn.execute(
                        "INSERT INTO step_outputs (id, step_id, kind, schema, author,"
                        " status, body_json, sha256, created_at) VALUES (?, ?,"
                        " 'verdict', 'switchboard.verdict/1', 'review', 'accepted',"
                        " '{}', ?, ?)",
                        (oid, sid, "f" * 64, core.now()),
                    )  # fmt: skip
                    core.conn.execute(
                        "INSERT INTO verdicts (id, candidate_id, step_id, output_id,"
                        " runtime, account, persona_id, verdict, reviewed_sha,"
                        " base_sha, evidence_digest, status, packets_json,"
                        " notes_json, summary_plain, created_at) VALUES (?, ?, ?, ?,"
                        " 'codex', 'codex-a', NULL, ?, ?, ?, ?, 'accepted', '[]',"
                        " '[]', 'r', ?)",
                        (new_id("vd"), cand, sid, oid, vd, "a" * 40, "c" * 40,
                         "sha256:" + "d" * 64, core.now()),
                    )  # fmt: skip
                if state != "pending":
                    via = "running" if state in ("succeeded", "failed") else state
                    if via != "pending":
                        transitions.cas_step_tx(core, sid, ("pending",), via)
                    if state in ("succeeded", "failed"):
                        transitions.cas_step_tx(core, sid, ("running",), state)
                last = sid
        for kind in [k for k, _, o in steps if o.get("run")]:
            run = core.create_run(
                tid, "claude", kind, "claude-a", str(w.tmp), f"sb/{tid}",
                step_id=last,
            )  # fmt: skip
            with core.tx():
                transitions.link_run_tx(core, str(last), run.id)
            runs[kind] = run.id
        qid = None
        if question is not None:
            with core.tx():
                qid = questions.raise_tx(
                    core, wf_id=wf, step_id=last, kind=question[0], body=question[1]
                )
        return {"task": tid, "runs": runs, "question": qid}

    got = w.call(write)
    w.settle()
    return got


CORRECTION_REVIEW = {"correction_set": {"source": "review", "packets": []}}
CORRECTION_CHECKS = {"correction_set": {"source": "validation", "packets": []}}
DONE = {}


# --- 1. draft -------------------------------------------------------------------------


def test_draft(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    _compose_on(w)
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
        assert got["stage"]["round"] == 0
        _record(w, "draft", tid, got)
    finally:
        w.stop()


# --- 2. waiting at the plan gate ------------------------------------------------------


def test_plan_gate(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        h = _history(
            w, "Plan gate",
            [("plan", "succeeded", DONE), ("plan_gate", "running", DONE)],
            question=("approval", {"gate": "plan", "actions": ["approve"]}),
        )  # fmt: skip
        tid = h["task"]
        got = _read(w, tid)
        _check(got, "plan", _states(plan="current"), "plan_gate", "approve_plan")
        assert got["next_action"]["href"] == f"/tasks/{tid}/plan"
        assert got["next_action"]["label"] == "Review plan"
        _record(w, "plan_gate", tid, got)
    finally:
        w.stop()


# --- 3. building in round 2 of 3 ------------------------------------------------------


def _reviewed(verdict: str) -> list[tuple]:
    return [
        ("build", "succeeded", DONE),
        ("freeze", "succeeded", {"candidate": True}),
        ("validate", "succeeded", {"validation": "passed"}),
        ("review", "succeeded", {"verdict": verdict}),
    ]


def test_build_round_2(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        h = _history(
            w, "Round 2",
            [("plan", "succeeded", DONE), ("plan_gate", "succeeded", DONE),
             *_reviewed("corrections_required"),
             ("build", "succeeded", {"purpose": "correction",
                                     "input": CORRECTION_REVIEW}),
             ("freeze", "succeeded", {"candidate": True}),
             ("validate", "succeeded", {"validation": "passed"}),
             ("review", "succeeded", {"verdict": "corrections_required"}),
             ("build", "running", {"purpose": "correction",
                                   "input": CORRECTION_REVIEW, "run": True})],
            cap=3, cycles=2,
        )  # fmt: skip
        tid = h["task"]
        got = _read(w, tid)
        _check(got, "build",
               _states(plan="done", build="current", check="done", review="failed"),
               "fixing_review", "open_run")  # fmt: skip
        assert (got["stage"]["round"], got["stage"]["round_cap"]) == (2, 3)
        assert got["next_action"]["href"] == f"/runs/{h['runs']['build']}"
        _record(w, "build_round_2", tid, got)
    finally:
        w.stop()


# --- 4. checks failed -----------------------------------------------------------------


def test_checks_failed(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        h = _history(
            w, "Checks failed",
            [("plan", "succeeded", DONE), ("plan_gate", "succeeded", DONE),
             ("build", "succeeded", DONE),
             ("freeze", "succeeded", {"candidate": True}),
             ("validate", "succeeded", {"validation": "failed"}),
             ("build", "running", {"purpose": "correction",
                                   "input": CORRECTION_CHECKS, "run": True})],
            cap=3, cycles=1,
        )  # fmt: skip
        tid = h["task"]
        got = _read(w, tid)
        _check(got, "build", _states(plan="done", build="current", check="failed"),
               "fixing_checks", "open_run")  # fmt: skip
        assert (got["stage"]["round"], got["stage"]["round_cap"]) == (1, 3)
        _record(w, "checks_failed", tid, got)
    finally:
        w.stop()


# --- 5. review asked for changes ------------------------------------------------------


def test_review_changes(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        h = _history(
            w, "Review changes",
            [("plan", "succeeded", DONE), ("plan_gate", "succeeded", DONE),
             *_reviewed("corrections_required"),
             ("build", "running", {"purpose": "correction",
                                   "input": CORRECTION_REVIEW, "run": True})],
            cap=3, cycles=1,
        )  # fmt: skip
        tid = h["task"]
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
        # 031 Task 14: an older daemon's delivery whose PR is still watched
        # (a composed task's PR has no receipt the stage reads: gap G13)
        f = w.deliver_history("Queue answers 409")
        tid = f["task"]
        w.pr_read(1, headRefOid=f["head"], headRefName=f"sb/{tid}")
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
        # 031 Task 14: an older daemon's delivery whose PR is still watched
        # (a composed task's PR has no receipt the stage reads: gap G13)
        f = w.deliver_history("Queue answers 409")
        tid = f["task"]
        w.pr_read(1, headRefOid=f["head"], headRefName=f"sb/{tid}")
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
        h = _history(w, "Cancelled", [("plan", "running", DONE)])
        tid = h["task"]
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
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        h = _history(
            w, "Stuck",
            [("plan", "succeeded", DONE), ("plan_gate", "succeeded", DONE),
             ("build", "failed", DONE)],
            question=("failure", {"error_kind": "stalled",
                                  "actions": ["restart", "take_over", "cancel"]}),
        )  # fmt: skip
        tid = h["task"]
        got = _read(w, tid)
        _check(got, "build", _states(plan="done", build="failed"), "stalled", "retry")
        assert got["next_action"]["href"] == f"/questions/{h['question']}"
        _record(w, "stuck", tid, got)
    finally:
        w.stop()


# --- 10. capacity-blocked -------------------------------------------------------------


def test_capacity_blocked(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        h = _history(
            w, "Capacity", [("plan", "waiting_capacity", DONE)], task_status="queued"
        )
        tid = h["task"]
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
