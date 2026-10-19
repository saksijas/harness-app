# switchboard/tests/e2e/test_config_error_once.py (Pair Task 18)
"""Config errors reach the operator once; a run that never got a session is
restarted (operator reports, 2026-10-19).

The jo-loans validator's `store-copy` hit EPERM writing the clone's
`.git/info/exclude` and came back again and again as a red blockers card,
with raw paths and a SHA. A build run sat `running` with no session for
about 20 h, holding an account slot.

Ways it can fail, written before the code:
1. a required check that cannot run as configured (EPERM/EACCES, a sandbox
   deny, exit 126/127, exit 64) goes back to the builder as a correction
   (the builder cannot fix the operator's validator) and spends a cycle;
2. the operator's text carries a home path or a SHA, or is not one plain
   sentence naming the repo and the check;
3. Retry re-runs the builder (the jo-loans loop: it kept reporting the old
   blocker) instead of the validate step;
4. a second delivery that hits the same config error raises a second
   question (a second push) instead of waiting quietly with an Unread;
5. the waiting delivery is never released: answering Retry on the open
   item (or closing it) leaves it waiting forever;
6. an ordinary test failure (exit 1, assertion output) is taken for a
   config error, so the builder is never asked to fix its code;
7. a run with no session is never judged (the heartbeat's `session_gone`
   needs a session to have existed), or is judged before
   `heartbeat.session_start_seconds`, or is restarted forever instead of
   once (the second time is one interrupt).

Each test owns one world of `artifacts/config_error_once.e2e.json`."""

import sys
from datetime import timedelta
from pathlib import Path

from switchboard import doctor
from switchboard.channels import render
from switchboard.workflow import validation
from tests.e2e.m4_harness import (
    CHANGE,
    Agents,
    World,
    open_run,
    pending_for,
    to_build,
    write_world_artifact,
)

ARTIFACT = "config_error_once"
EPERM = (
    "fatal: cannot write /Users/op/repos/jo-loans/.git/info/exclude at "
    "4c629d3e1f0a: Operation not permitted"
)
UNIT = {
    "name": "unit",
    "run": [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
}
CONFIG_WORDS = "can't run as configured"


def store_copy(broken: Path, line: str = EPERM, code: int = 1) -> dict:
    """A validator check that fails with `line` on stderr while `broken`
    exists (the operator's config), and passes once it is gone (fixed)."""
    src = (
        "import os, sys\n"
        f"if os.path.exists({str(broken)!r}):\n"
        f"    sys.stderr.write({line!r} + '\\n')\n"
        f"    sys.exit({code})\n"
    )
    return {"name": "store-copy", "run": [sys.executable, "-c", src]}


def world(tmp_path: Path, monkeypatch, check: dict | None = None) -> World:
    broken = tmp_path / "validator-broken"
    broken.write_text("x")
    cmds = [UNIT, check or store_copy(broken)]
    w = World(tmp_path, monkeypatch, validation=cmds)
    w.broken = broken  # type: ignore[attr-defined]
    w.start()
    return w


def deliver(w: World, a: Agents, seen: set[str], title: str) -> str:
    """A new delivery through plan, gate and one build; its workflow id
    (the world's current workflow from here on)."""
    w.wf_id = None
    _, brun = to_build(w, a, seen, title)
    a.build(brun, files=CHANGE, message=f"queue: {title}")
    a.finish(brun)
    return w._wf()


def on(w: World, wf_id: str) -> None:
    w.wf_id = wf_id


def config_texts(w: World) -> list[str]:
    """The body line of every Telegram message about a config error."""
    return [
        m["text"].split("\n\n")[1] for m in w.telegram.sent if CONFIG_WORDS in m["text"]
    ]


def items(w: World) -> list[dict]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT task_id, event_kind, key, decision, closed_at"
            " FROM attention_items ORDER BY rowid"
        ).fetchall()
    )
    return [dict(r) for r in rows if r["event_kind"].startswith("config_error")]


def task_of(w: World, wf_id: str) -> dict:
    on(w, wf_id)
    return w.api("GET", f"/api/tasks/{w.workflow()['task_id']}").json()


def config_question(w: World, wf_id: str) -> dict:
    on(w, wf_id)
    return w.wait(w.question, "the config_error question", 60)


def waiting_validate(w: World, wf_id: str) -> dict:
    on(w, wf_id)
    return w.wait(
        lambda: (s := w.step("validate")) is not None and s["state"] == "waiting" and s,
        "the validate step waiting on the config fix",
        60,
    )


def kinds(w: World) -> list[list[str]]:
    return [
        [i["event_kind"], i["decision"], "open" if i["closed_at"] is None else "closed"]
        for i in items(w)
    ]


# --- one item per config error ------------------------------------------------


def test_validator_eperm_is_one_config_error(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        a, seen = Agents(w), set()
        wf = deliver(w, a, seen, "Queue answers 409")
        q = config_question(w, wf)
        body = q["body"]
        assert body["error_kind"] == "config_error"
        assert body["actions"] == ["retry_validation", "manual", "cancel"]
        # Retry re-runs the validate step, never the builder (the jo-loans loop).
        assert body["plan"]["retry_validation"]["next"] == "validate"
        texts = config_texts(w)
        assert len(texts) == 1
        assert texts[-1].startswith(
            "The app check `store-copy` can't run as configured: "
        )
        assert texts[-1].endswith("Fix it in the validator, then Retry.")
        assert "/Users/" not in texts[-1] and "4c629d" not in texts[-1]
        assert render.ERROR_WORDS["config_error"] == CONFIG_WORDS
        # No cycle spent, no correction build.
        assert w.workflow()["cycles_used"] == 0
        assert w.step("build", purpose="correction") is None
        assert kinds(w) == [["config_error", "interrupt", "open"]]
        key = items(w)[0]["key"]
        assert key.startswith("config_error:app:store-copy:")
        assert "4c629d" not in key
        w.record(
            "1 EPERM in store-copy -> one config_error question",
            error_kind=body["error_kind"],
            cause=body["cause"],
            actions=body["actions"],
            text=texts[-1],
            items=kinds(w),
            reason=task_of(w, wf)["stage"]["reason"],
        )
        # doctor (read-only, immutable: after the daemon stopped and its
        # writes are in the database file) lists the open config error.
        w.stop()
        line = doctor.validation_config_check(w.config)
        assert line is not None and line.warn and line.name == "validation config"
        assert key in line.detail and texts[-1] in line.detail
        w.record("2 doctor -> validation config WARN", detail=line.detail)
        write_world_artifact(w, ARTIFACT, "eperm")
    finally:
        w.stop()


def test_same_config_error_on_a_second_delivery_does_not_interrupt(
    tmp_path, monkeypatch
):
    w = world(tmp_path, monkeypatch)
    try:
        a, seen = Agents(w), set()
        first = deliver(w, a, seen, "Queue answers 409")
        config_question(w, first)
        second = deliver(w, a, seen, "Queue answers 423")
        step = waiting_validate(w, second)
        w.settle()
        on(w, second)
        assert w.question() is None
        assert len(config_texts(w)) == 1
        assert task_of(w, second)["stage"]["reason"] == "waiting_config"
        assert step["input"]["config_key"] == items(w)[0]["key"]
        task_b = task_of(w, second)["id"]
        waiting = [i for i in items(w) if i["event_kind"] == "config_error.waiting"]
        assert [(i["task_id"], i["decision"]) for i in waiting] == [(task_b, "unread")]
        assert waiting[0]["key"].startswith(f"config_error:{task_b}:")
        assert kinds(w) == [
            ["config_error", "interrupt", "open"],
            ["config_error.waiting", "unread", "open"],
        ]
        w.record(
            "1 the same EPERM on a second delivery -> it waits, Unread",
            items=kinds(w),
            reason=task_of(w, second)["stage"]["reason"],
            pushes=len(config_texts(w)),
        )
        write_world_artifact(w, ARTIFACT, "second_delivery")
    finally:
        w.stop()


def test_retry_on_the_open_item_reruns_the_waiting_task(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        a, seen = Agents(w), set()
        first = deliver(w, a, seen, "Queue answers 409")
        q = config_question(w, first)
        second = deliver(w, a, seen, "Queue answers 423")
        waiting_validate(w, second)
        builds = _builds(w, first, second)
        w.broken.unlink()  # type: ignore[attr-defined]  # the operator's fix
        on(w, first)
        r = w.answer(q["id"], {"action": "retry_validation"})
        assert r.status_code == 200, r.text
        for wf in (first, second):
            # validate re-ran and passed: review is next. Both reviews want
            # the one Codex account, so one of them may wait for capacity.
            on(w, wf)
            w.wait(
                lambda: (
                    (r := w.step("review")) is not None
                    and r["state"] in ("running", "waiting_capacity")
                ),
                "the review step",
                60,
            )
        after = _builds(w, first, second)
        assert after == builds  # the builder never ran again
        for wf in (first, second):
            on(w, wf)
            assert w.workflow()["cycles_used"] == 0
            assert [s["state"] for s in _steps(w, wf) if s["kind"] == "validate"][
                -1
            ] == "succeeded"
        assert len(config_texts(w)) == 1
        w.record(
            "1 Retry on the open item -> validate re-runs for both, review next",
            builds=after,
            stages=[task_of(w, wf)["stage"]["current"] for wf in (first, second)],
            pushes=len(config_texts(w)),
        )
        write_world_artifact(w, ARTIFACT, "retry_releases")
    finally:
        w.stop()


def test_closing_the_open_item_releases_the_waiting_task(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        a, seen = Agents(w), set()
        first = deliver(w, a, seen, "Queue answers 409")
        q = config_question(w, first)
        second = deliver(w, a, seen, "Queue answers 423")
        waiting_validate(w, second)
        on(w, first)
        r = w.answer(q["id"], {"action": "cancel"})
        assert r.status_code == 200, r.text
        # Still broken: the released delivery asks once, itself.
        q2 = config_question(w, second)
        assert q2["body"]["error_kind"] == "config_error"
        assert len(config_texts(w)) == 2
        w.record(
            "1 cancel the open item -> the waiting delivery re-validates and asks",
            first=task_of(w, first)["stage"]["reason"],
            second=task_of(w, second)["stage"]["reason"],
            pushes=len(config_texts(w)),
        )
        write_world_artifact(w, ARTIFACT, "close_releases")
    finally:
        w.stop()


def _steps(w: World, wf_id: str) -> list[dict]:
    on(w, wf_id)
    return w.steps()


def _builds(w: World, *wf_ids: str) -> list[int]:
    return [len([s for s in _steps(w, wf) if s["kind"] == "build"]) for wf in wf_ids]


# --- not a config error / other config errors ---------------------------------


def test_ordinary_test_failure_is_not_a_config_error(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        _, brun = to_build(w, a, seen)
        failing = {"tests/test_cap.py": "def test_cap():\n    assert 1 == 2\n"}
        a.build(brun, files={**CHANGE, **failing}, message="queue: first")
        a.finish(brun)
        cstep, _ = open_run(w, "build", seen, 60)
        assert cstep["purpose"] == "correction"
        assert cstep["input"]["correction_set"]["source"] == "validation"
        assert w.question() is None and items(w) == []
        assert w.workflow()["cycles_used"] == 1
        w.record(
            "1 an assertion failure -> a correction build, as before",
            purpose=cstep["purpose"],
            cycles=w.workflow()["cycles_used"],
        )
        write_world_artifact(w, ARTIFACT, "test_failure")
    finally:
        w.stop()


PERMISSION_TEST = (
    "def test_save():\n"
    "    raise PermissionError(13, 'Permission denied', '/var/data/x.db')\n"
)


def test_permission_error_in_a_test_is_a_correction(tmp_path, monkeypatch):
    """Fix round 1: a test that fails with `PermissionError: … Permission
    denied` is the candidate's bug (a correction build), not a config
    error; the jo-loans EPERM line still is one."""
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        _, brun = to_build(w, a, seen)
        failing = {"tests/test_store.py": PERMISSION_TEST}
        a.build(brun, files={**CHANGE, **failing}, message="queue: store")
        a.finish(brun)
        cstep, _ = open_run(w, "build", seen, 60)
        assert cstep["purpose"] == "correction"
        assert cstep["input"]["correction_set"]["source"] == "validation"
        assert w.question() is None and items(w) == []
        # The classifier on the reviewer's lines, and the operator's line.
        cases = {
            "FAILED tests/test_store.py::test_save - PermissionError: [Errno 13]"
            " Permission denied: '/var/data/x.db'": None,
            'AssertionError: expected error "Operation not permitted"': None,
            "npm ERR! code EACCES\nTests: 1 failed, 3 passed": None,
            EPERM: "permission",
            "cp: /Users/op/x: Operation not permitted": "permission",
        }
        got = {
            line: validation.environment_failure(validation.CommandResult(1, line))
            for line in cases
        }
        assert got == cases
        w.record(
            "1 PermissionError in a test -> a correction build; EPERM -> config",
            purpose=cstep["purpose"],
            classified=sorted([str(v), k[:40]] for k, v in got.items()),
        )
        write_world_artifact(w, ARTIFACT, "permission_test")
    finally:
        w.stop()


def test_missing_tool_exit_127_is_a_config_error(tmp_path, monkeypatch):
    check = {"name": "store-copy", "run": ["sh", "-c", "pnpm-not-installed-xyz i"]}
    w = world(tmp_path, monkeypatch, check)
    try:
        a, seen = Agents(w), set()
        wf = deliver(w, a, seen, "Queue answers 409")
        q = config_question(w, wf)
        assert q["body"]["error_kind"] == "config_error"
        assert q["body"]["cause"] == "missing_tool"
        texts = config_texts(w)
        assert len(texts) == 1 and texts[0].startswith(
            "The app check `store-copy` can't run as configured: "
        )
        w.record(
            "1 exit 127 -> one config_error question",
            cause=q["body"]["cause"],
            text=texts[0],
        )
        write_world_artifact(w, ARTIFACT, "missing_tool")
    finally:
        w.stop()


# --- a run that never got a session --------------------------------------------


def _no_session(w: World, run_id: str) -> None:
    def go() -> None:
        with w.core.tx():
            w.core.conn.execute(
                "UPDATE runs SET session_id = NULL WHERE id = ?", (run_id,)
            )

    w.call(go)


def _step_runs(w: World, step_id: str) -> list[dict]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT id, status FROM runs WHERE step_id = ? ORDER BY created_at, rowid",
            (step_id,),
        ).fetchall()
    )
    return [dict(r) for r in rows]


def _interrupts(w: World) -> list[str]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT event_kind FROM attention_items WHERE decision = 'interrupt'"
            " AND event_kind != 'deliver.plan_approval' ORDER BY rowid"
        ).fetchall()
    )
    return [r["event_kind"] for r in rows]


def _crashes(w: World, task_id: str) -> list[str]:
    return [
        e["kind"]
        for e in w.call(w.core.events_for, "task", task_id)
        if e["kind"] in ("crash.first", "crash.second")
    ]


def test_never_started_restarts_once_then_one_interrupt(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        bstep, r = to_build(w, a, seen)
        task_id = w.workflow()["task_id"]
        _no_session(w, r["id"])
        w.clock.advance(timedelta(seconds=299))
        w.call(w.manager.check_stalls)
        w.settle()
        assert w.call(w.core.get_run, r["id"]).status == "running"  # not yet
        w.clock.advance(timedelta(seconds=2))
        w.call(w.manager.check_stalls)
        runs = w.wait(
            lambda: (
                (got := _step_runs(w, bstep["id"]))[1:]
                and got[-1]["status"] == "running"
                and got
            ),
            "the restarted run",
        )
        w.settle()
        old, new = runs
        assert old["status"] == "stopped"
        assert w.question() is None and pending_for(w, new["id"]) is None
        assert _crashes(w, task_id) == ["crash.first"]
        assert _interrupts(w) == []
        # The restarted run never gets a session either: the second crash of
        # the (task, step) is one interrupt, never a third run.
        _no_session(w, new["id"])
        w.clock.advance(timedelta(seconds=301))
        w.call(w.manager.check_stalls)
        q = w.wait(lambda: pending_for(w, new["id"]), "the failure question")
        w.settle()
        assert q.kind == "failure" and q.body["error_kind"] == "crash"
        assert q.body["detail"] == "never_started"
        assert len(_step_runs(w, bstep["id"])) == 2
        assert _interrupts(w) == ["crash.second"]
        w.record(
            "1 no session for 301 s -> restarted once; again -> one interrupt",
            runs=[x["status"] for x in _step_runs(w, bstep["id"])],
            crashes=_crashes(w, task_id),
            interrupts=_interrupts(w),
        )
        write_world_artifact(w, ARTIFACT, "never_started")
    finally:
        w.stop()
