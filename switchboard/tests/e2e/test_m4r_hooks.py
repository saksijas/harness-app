"""M4R Task 16, scenario 8: operator hooks through a whole delivery (spec
§15 row 8; R16-R19, F16-F18).

One Linear delivery on the real daemon with every lifecycle point hooked
(repos.yaml workspace hooks, run through `DirectCheckRunner` with the build
worktree as the writable root; switchboard.yaml event hooks, run by the
event pool as the daemon user):

- `after_create` (fatal by default) fails: the build never starts, one
  `hook_failed` question; fixed, `retry_step` runs it again and it passes;
- `before_run` runs before each build run: the first one and the restart
  the heartbeat's `silent` stall makes;
- `after_run` (non-fatal by default) fails after each build run, the
  stalled one included: recorded, the delivery goes on;
- validation `required: false` failing stays advisory (M4, unchanged);
- `before_publish` (fatal by default) fails: nothing is pushed (the bare
  remote's refs are unchanged), one `hook_failed` question with
  `retry_validation` first; fixed, the delivery is delivered;
- `before_remove` runs before the worktree is released;
- an event hook on `stalled` and `delivered` gets the exact JSON payload:
  Switchboard's facts only, the task named `Linear issue ENG-1` (never the
  issue's title); it fails both times, which is recorded and stops nothing;
- a `fatal: true` event hook on `delivered` is a config error.

The server argv of `check-worker hook` is pinned in `test_deploy.py`
(Task 7); here the hook commands run through the E2E sandbox stand-in.

A second world is a deliberate regression: `before_publish` loses its fatal
default, so the failing hook no longer gates the push; the scenario's own
publish check must catch it.

Ways it can fail, written before the test:
1. a fatal setup hook that fails still lets the build start, or asks a
   question Telegram renders with the hook's output (builder-influenced);
2. a fixed setup hook is not run again on retry, or runs again for every
   later run of the same worktree;
3. `before_run` skipped for the restart a stall makes;
4. a failing non-fatal hook asks or stops the delivery; a failing fatal
   one at publish still pushes, journals a push, or asks nothing;
5. an event payload carrying agent text, the Linear title or the hook's
   output; an event hook's failure that stops the delivery; a payload sent
   twice;
6. a workspace hook running somewhere else than the build worktree (or,
   for `before_publish`, the candidate's check checkout);
7. `fatal: true` accepted on an event that has no open step to fail.
"""

import json
import sys

import pytest
import yaml
from pydantic import ValidationError

from switchboard import config as config_mod
from switchboard.config import load_config
from tests.e2e.m4_harness import (
    CHANGE,
    open_run,
    to_build,
    write_world_artifact,
)
from tests.e2e.m4r_harness import HOOK_OUTPUT, M4R16World, M4RLinearWorld

ARTIFACT = "m4r_hooks"
LINEAR_TITLE = "Queue 409 for locked tasks LINEAR-TITLE-CANARY"
LINEAR_BODY = "The issue text: LINEAR-BODY-CANARY"
AGENT_SAYS = "AGENT-TEXT-CANARY: running the suite"
UNIT = {
    "name": "unit",
    "run": [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
}
LINT = {"name": "lint", "run": ["false"], "required": False}
HOOKS = [
    {"name": "setup", "phase": "after_create"},
    {"name": "prep", "phase": "before_run"},
    {"name": "report", "phase": "after_run"},
    {"name": "check", "phase": "before_publish"},
    {"name": "cleanup", "phase": "before_remove"},
]
PAYLOAD_KEYS = {
    "event", "task_id", "title", "repo", "workflow_id", "step", "cause", "link", "at",
}  # fmt: skip


# --- checks shared with the regression world -------------------------------------


def hook_failed_facts(w: M4R16World, q: dict) -> dict:
    """A `hook_failed` question: what it says, and that its detail (what
    Telegram shows) never carries the hook's output."""
    body = q["body"]
    assert q["kind"] == "failure" and body["error_kind"] == "hook_failed"
    assert body["labels"] == "hook_failed"
    assert HOOK_OUTPUT not in body["detail"] and HOOK_OUTPUT not in w.first_line(q)
    assert HOOK_OUTPUT in body["output_tail"]  # for the dashboard only
    # M4R final fix P (P4): an open task keeps the repo's old hooks until the
    # daemon restarts, so the detail says how to fix a hook.
    assert body["detail"].endswith(
        " To fix it: edit repos.yaml, restart the daemon, then Retry."
    )
    # end M4R final fix P
    return {
        "hook": body["hook"],
        "phase": body["phase"],
        "outcome": body["outcome"],
        "exit_code": body["exit_code"],
        "fatal": body["fatal"],
        "actions": body["actions"],
        "detail": body["detail"],
    }


def assert_publish_gated(w: M4R16World, refs_before: list[list[str]]) -> dict:
    """A failing fatal before_publish: the step asks `hook_failed` with
    retry_validation first, nothing reached the remote, no push op."""

    def settled() -> tuple[dict | None] | None:
        q = w.question()
        if q is not None and q["body"].get("error_kind"):
            return (q,)
        return (None,) if w.workflow()["status"] != "active" else None

    (q,) = w.wait(settled, "the publish step's end", 60)
    assert w.remote_refs() == refs_before, "the remote moved: the push happened"
    assert q is not None, f"no question; the delivery is {w.workflow()['status']}"
    assert q["body"].get("phase") == "before_publish", q["body"].get("error_kind")
    facts = hook_failed_facts(w, q)
    assert facts["actions"][0] == "retry_validation"
    assert w.snapshot()["ops"] == [] and w.prs() == []
    return {"question": q, "facts": facts}


def per_phase(rows: list[dict]) -> dict[str, list[list]]:
    """hook_runs rows grouped by phase, in order: [hook, fatal, outcome,
    exit code]."""
    out: dict[str, list[list]] = {}
    for r in rows:
        out.setdefault(r["phase"], []).append(
            [r["hook"], bool(r["fatal"]), r["outcome"], r["exit_code"]]
        )
    return out


def starts(w: M4R16World) -> int:
    fake = w.fake("claude")
    return len(fake.started) + len(fake.resumed)


# --- world: lifecycle -------------------------------------------------------------


def test_m4r_hooks_lifecycle(tmp_path, monkeypatch):
    w = M4RLinearWorld(tmp_path, monkeypatch, validation=[UNIT, LINT])
    w.workspace_hooks(HOOKS)
    w.event_hooks([{"name": "notify", "on": ["stalled", "delivered"]}])
    for name in ("setup", "report", "check", "notify"):
        w.fail_hook(name)
    w.start()
    try:
        a, seen = w.agents, set()
        w.mark()
        w.issue(LINEAR_TITLE, description=LINEAR_BODY)
        w.poll()
        tid = w.workflow()["task_id"]
        _, prun = open_run(w, "plan", seen)
        a.plan(prun)
        a.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        assert w.answer(gate["id"], {"action": "approve"}).status_code == 200

        # 1. (1) setup fails: no build run, one hook_failed question
        q1 = w.wait(
            lambda: (x := w.question()) and x["body"].get("error_kind") and x,
            "the after_create question",
            60,
        )
        f1 = hook_failed_facts(w, q1)
        assert (f1["hook"], f1["phase"]) == ("setup", "after_create")
        assert f1["actions"] == ["retry_step", "manual", "cancel"]
        assert starts(w) == 1  # the planner only
        failed = w.step("build", "failed")
        assert failed is not None and failed["run_id"] is None
        # M4R final fix P (P3): the keyboard Telegram was sent.
        keyboard1 = w.keyboard(q1)
        assert keyboard1 == [
            ["Retry this step"],
            ["Take over manually"],
            ["Cancel delivery"],
        ]
        # end M4R final fix P
        w.record(
            "1 after_create fails: the build never starts",
            question=f1,
            telegram_keyboard=keyboard1,  # M4R final fix P
            agent_sessions=starts(w),
            build_step=[failed["purpose"], failed["state"], failed["run_id"]],
            hooks_called=[[c["name"], c["phase"]] for c in w.hook_calls()],
        )

        # 2. (2) fixed: retry_step runs setup again, then prep, then the run
        w.fail_hook("setup", on=False)
        assert w.answer(q1["id"], {"action": "retry_step"}).status_code == 200
        bstep, brun = open_run(w, "build", seen, 60)
        assert bstep["purpose"] == "retry" and starts(w) == 2
        calls = w.hook_calls()
        assert [[c["name"], c["phase"]] for c in calls] == [
            ["setup", "after_create"],
            ["setup", "after_create"],
            ["prep", "before_run"],
        ]
        assert {c["cwd"] for c in calls} == {brun["worktree"]}
        assert {(c["task"], c["repo"]) for c in calls} == {(tid, "app")}

        # 3. (3) the build goes silent: stalled; the stalled run's after_run
        # fails (recorded), before_run runs again before the restart
        a.say(brun, AGENT_SAYS)
        a.hang(brun)
        stalled_at, verdict = w.tick_until("silent", limit_minutes=25)
        rstep, rrun = open_run(w, "build", seen, 60)
        assert rstep["purpose"] == "restart" and rrun["worktree"] == brun["worktree"]
        w.wait_event_rows("stalled", 1)
        w.record(
            "2 retried: setup passes; a silent stall restarts the build",
            hooks_called=[[c["name"], c["phase"], c["cwd"]] for c in w.hook_calls()],
            stall=[verdict[1], stalled_at],
            restart=[rstep["purpose"], rrun["worktree"]],
        )

        # 4. (4) the restart builds; after_run fails again (recorded); the
        # advisory lint fails; review approves; before_publish fails: no push
        a.build(rrun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(rrun)
        _, rvrun = open_run(w, "review", seen, 60)
        a.review(rvrun, verdict="approved")
        refs_before = w.remote_refs()
        a.finish(rvrun)
        gated = assert_publish_gated(w, refs_before)
        f2 = gated["facts"]
        assert (f2["hook"], f2["outcome"]) == ("check", "failed")
        assert f2["actions"] == ["retry_validation", "retry_step", "manual", "cancel"]
        snap = w.snapshot()
        receipts = [[r[0], r[1]] for r in snap["receipts"]]
        assert receipts == [["unit", "passed"], ["lint", "failed"]]
        w.record(
            "3 before_publish fails: nothing pushed, asked once",
            question=f2,
            remote_refs_before=refs_before,
            remote_refs_after=w.remote_refs(),
            receipts=snap["receipts"],
            validations=snap["validations"],
            ops=snap["ops"],
        )

        # 5. fixed: delivered; the delivered event hook fails, recorded only;
        # before_remove runs before the worktree goes
        w.fail_hook("check", on=False)
        q2 = gated["question"]
        assert w.answer(q2["id"], {"action": "retry_step"}).status_code == 200
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        w.wait_event_rows("delivered", 1)
        w.wait(
            lambda: any(r["phase"] == "before_remove" for r in w.hook_rows()),
            "the before_remove hook",
            60,
        )
        branch = w.workflow()["branch"]
        assert [ref for ref, _ in w.remote_refs()] == [
            "refs/heads/main",
            f"refs/heads/{branch}",
        ]
        rows = w.hook_rows()
        phases = per_phase(rows)
        assert phases["after_create"] == [
            ["setup", True, "failed", 3],
            ["setup", True, "ok", 0],
        ]
        assert [x[0] for x in phases["before_run"]] == ["prep", "prep"]
        assert phases["after_run"] == [
            ["report", False, "failed", 3],
            ["report", False, "failed", 3],
        ]
        assert phases["before_publish"] == [
            ["check", True, "failed", 3],
            ["check", True, "ok", 0],
        ]
        assert phases["before_remove"] == [["cleanup", False, "ok", 0]]
        assert phases["event:stalled"] == [["notify", False, "failed", 1]]
        assert phases["event:delivered"] == [["notify", False, "failed", 1]]
        publish_cwds = [
            c["cwd"] for c in w.hook_calls() if c["phase"] == "before_publish"
        ]
        assert all(c.endswith(".c1.check") for c in publish_cwds)

        # (5) the payloads, exactly: Switchboard's facts, the Linear task
        # named by its identifier, nothing the agent or Linear wrote
        payloads = w.payloads()
        assert all(set(p) == PAYLOAD_KEYS for p in payloads)
        common = {
            "task_id": tid,
            "title": "Linear issue ENG-1",
            "repo": "app",
            "workflow_id": w.workflow()["id"],
            "link": f"https://box.ts.net/app/tasks/{tid}",
        }
        assert [{k: v for k, v in p.items() if k != "at"} for p in payloads] == [
            {**common, "event": "stalled", "step": "build", "cause": "silent"},
            {**common, "event": "delivered", "step": "publish", "cause": None},
        ]
        text = json.dumps(payloads)
        for canary in ("LINEAR-TITLE-CANARY", "LINEAR-BODY-CANARY", AGENT_SAYS):
            assert canary not in text
        assert all(HOOK_OUTPUT not in m["text"] for m in w.telegram.sent)
        # In the order they were asked (rowid: two questions can share a
        # created_at on the scripted clock), the delivery's and its runs'.
        assert not any(x["scope"] == "run" for x in w.questions_for(tid))
        questions = [
            [
                x["kind"],
                x["status"],
                (body := json.loads(x["body_json"])).get("gate")
                or body.get("error_kind"),
                body.get("phase"),
            ]
            for x in w.rows(
                "SELECT kind, status, body_json FROM workflow_questions"
                " WHERE workflow_id = ? ORDER BY rowid",
                w.workflow()["id"],
            )
        ]
        w.record(
            "4 delivered: every phase's hook runs, the event payloads",
            hook_runs_per_phase=phases,
            hooks_called=[[c["name"], c["phase"], c["cwd"]] for c in w.hook_calls()],
            payloads=[
                {
                    **{k: v for k, v in p.items() if k != "at"},
                    "at_minute": w.at_minute(p["at"]),
                }
                for p in payloads
            ],
            questions=questions,
            workflow=w.workflow()["status"],
            remote_refs=[ref for ref, _ in w.remote_refs()],
            worktree_removed=not (w.tmp / "worktrees" / "app" / tid).exists(),
        )
    finally:
        w.stop()

    # 6. (7) a fatal event hook on `delivered`: the config does not load
    settings = w.cfg / "switchboard.yaml"
    doc = yaml.safe_load(settings.read_text())
    doc["hooks"]["events"].append(
        {
            "name": "pager",
            "on": ["delivered"],
            "command": "/usr/local/bin/x",
            "fatal": True,
        }
    )
    settings.write_text(yaml.safe_dump(doc))
    with pytest.raises(ValidationError) as bad:
        load_config(w.cfg)
    errors = [[list(e["loc"]), e["msg"]] for e in bad.value.errors()]
    assert errors == [
        [["hooks", "events", 1], f"Value error, {config_mod.EVENT_HOOK_NOT_FATAL}"]
    ]
    w.record("5 a fatal event hook on delivered is a config error", errors=errors)
    write_world_artifact(w, ARTIFACT, "lifecycle")


# --- world: regression ------------------------------------------------------------


def test_m4r_hooks_catch_a_before_publish_that_stops_gating(tmp_path, monkeypatch):
    """A deliberate regression: `before_publish` loses its fatal default, so
    a failing check hook no longer stops the push. The lifecycle world's
    publish check must fail on it."""
    monkeypatch.setitem(config_mod.DEFAULT_FATAL, "before_publish", False)
    w = M4R16World(tmp_path, monkeypatch)
    w.workspace_hooks([{"name": "check", "phase": "before_publish"}])
    w.fail_hook("check")
    w.start()
    try:
        a, seen = w.agents, set()
        _, brun = to_build(w, a, seen)
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(brun)
        _, rvrun = open_run(w, "review", seen, 60)
        a.review(rvrun, verdict="approved")
        refs_before = w.remote_refs()
        a.finish(rvrun)
        with pytest.raises(AssertionError) as caught:
            assert_publish_gated(w, refs_before)
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.record(
            "before_publish loses its fatal default: the publish check fails",
            regression="DEFAULT_FATAL['before_publish'] = False",
            caught=str(caught.value).splitlines()[0],
            hook_runs=per_phase(w.hook_rows()),
            remote_refs_before=[ref for ref, _ in refs_before],
            remote_refs_after=[ref for ref, _ in w.remote_refs()],
            workflow=w.workflow()["status"],
        )
        write_world_artifact(w, ARTIFACT, "regression")
    finally:
        w.stop()
