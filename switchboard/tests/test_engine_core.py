"""M4 Task 11a: the delivery engine core over a real Core + RunManager with
FakeRuntime workers. The agent steps and Core step runners are recorders
(Tasks 11b, 14 and 15 plug the real ones in); no git remote, no gh.

Failure modes pinned here (plan Task 11a, plan review I5/I10/I11/I12/I13 and
the Wave 1 carry-overs), written down before the tests:
(1) `advance` racing itself for one workflow performs an action twice; a
    `Conflict` from a transition escapes as an error instead of re-deciding;
(2) an exception inside an action leaves the workflow with no open step and
    no question (stuck silently);
(3) a failure question offers `retry_step` that cannot be carried out, or
    answering it with a note does not reopen the same step kind with the
    note (every raising site this task owns: an unexpected exception, a
    runner that is not built, a stopped step run, every start refusal, a
    failed step left without a question);
(4) `manual` leaves the task un-queueable (not a draft) or does it in two
    transactions; `cancel` leaves the task open;
(5) `close_task` during an attempted publication changes anything; a
    delivered workflow's `close_task(done)` loses `delivered`; a cancel or
    manual answer during an attempted publication is accepted;
(6) the engine touches SQLite from a worker thread;
(7) `run_idle` of a manual run moves a workflow;
(8) `recover()` awaits an `advance` (a runner that blocks forever holds the
    daemon's startup); a delivered workflow whose task is open is not closed,
    or its notice is posted twice / written twice;
(9) a review run's excluded accounts miss an account a build run used
    (including one it was moved away from);
(10) a `waiting_capacity` step's waiting reason does not name each account
    and when it frees;
(11) carry-over: a task closed while its workflow stays open is not
    finished by decide/recover; a recorded `workflow.close_failed` is never
    replayed; a `run_stopped` with reason "close" is read as the operator
    stopping the step (a failure question on a closed task);
(12) carry-over: a start refusal (RuntimeUnavailable, PersonaMismatch,
    RuntimeLocked) is only logged: no failure question;
(13) carry-over: a capacity wait does not reach the queue as `_Waiting`, so
    FIFO per runtime breaks;
(14) carry-over: an answer validated before a newer plan version landed is
    applied without re-validating in the transaction (a stale approve);
    a second answer is applied twice; the orchestrator answers;
(15) a plan entry naming an unknown step kind is accepted (irrevocably).
"""

import asyncio
import json
import threading
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from switchboard.config import AccountConfig
from switchboard.core import capacity, persona_store
from switchboard.core.personas import PersonaSpec
from switchboard.core.runs import (
    PublicationInProgress,
    RunManager,
    StepLaunch,
    _Waiting,
)
from switchboard.core.service import AlreadyAnswered, Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.api import api_router
from switchboard.workflow import engine as e
from switchboard.workflow import questions as wq
from switchboard.workflow import records as rec
from switchboard.workflow import transitions as tr
from tests.test_worktrees import make_repo

SHA = "a" * 40
H = {"Tailscale-User-Login": "me@example.com"}
NOTE = "use the staging db"


class Agent:
    """Recorder AgentSteps: starts a real step run through the engine (so
    RunManager's refusals and capacity waits are real), reads by closing the
    step to `next`."""

    MODES = e.STEP_MODE

    def __init__(self, engine, root: Path):
        self.engine, self.root = engine, root
        self.calls: list[tuple[str, str]] = []
        self.next: dict[str, str | None] = {}
        self.workspace = None  # a fixed workspace for every step, if set

    async def start(self, view, step):
        self.calls.append(("start", step.id))
        wf = view.workflow
        ws = self.workspace or self.root / step.id
        ws.mkdir(parents=True, exist_ok=True)
        exclude = (
            self.engine.builder_accounts(wf.id)
            if step.kind == "review"
            else frozenset()
        )
        launch = StepLaunch(
            step_id=step.id,
            persona_id=wf.personas[step.kind],
            mode=self.MODES[step.kind],
            workspace=ws,
            branch=None,
            prompt=f"do the {step.kind}",
            exclude_accounts=exclude,
        )
        await self.engine.start_step_run(view, step, launch)

    async def read(self, view, step):
        self.calls.append(("read", step.id))
        core = self.engine.core
        with core.tx():
            core._set_run_status_tx(view.run.id, "done", reason="output accepted")
            tr.close_and_next_tx(core, step.id, "succeeded", self.next.get(step.kind))

    async def raise_gate(self, view, step):
        self.calls.append(("gate", step.id))


class Idle:
    async def start(self, view, step):
        pass

    async def read(self, view, step):
        pass

    async def raise_gate(self, view, step):
        pass


class Recorder:
    def __init__(self, fn=None):
        self.calls: list[str] = []
        self.fn = fn

    async def run(self, view, step):
        self.calls.append(step.id)
        if self.fn is not None:
            await self.fn(view, step, len(self.calls))


@pytest.fixture
def h(tmp_path, config):
    make_repo(config.repos[0].path)
    config.accounts.append(
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "xa")
    )
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    claude, codex = FakeRuntime(), FakeRuntime()
    manager = RunManager(core, config, {"claude": claude, "codex": codex})
    claude.callbacks = codex.callbacks = manager

    def mk(**kw):
        return persona_store.create_persona(core, PersonaSpec(**kw)).id

    personas = {
        "plan": mk(name="P", role="plan", runtime="claude", capability="read_only"),
        "build": mk(name="B", role="build", runtime="claude", capability="build"),
        "review": mk(name="R", role="review", runtime="codex", capability="read_only"),
    }
    notices: list[str] = []
    engine = e.DeliveryEngine(
        core,
        manager,
        config,
        github=None,
        check_runner=None,
        notify_operator=notices.append,
    )
    manager.workflow_guard = engine
    manager.listeners.append(engine.listener)
    seen: list[tuple[str, dict]] = []

    async def record(kind, data):
        seen.append((kind, data))

    manager.listeners.append(record)
    agent = Agent(engine, tmp_path / "ws")
    engine.agent_steps = agent
    return SimpleNamespace(
        core=core,
        manager=manager,
        engine=engine,
        claude=claude,
        codex=codex,
        personas=personas,
        mk=mk,
        agent=agent,
        notices=notices,
        seen=seen,
        config=config,
        tmp=tmp_path,
    )


def make_wf(h, *, personas=None, title="deliver it"):
    task = h.core.create_task(title, "app", mode="code", workflow="deliver")
    wf = tr.create_workflow(
        h.core,
        task_id=task.id,
        personas=personas or h.personas,
        cycle_cap=5,
        branch=f"sb/{task.id}",
        base_ref="main",
        repo_slug="o/r",
    )
    first = tr.admit(
        h.core, wf, by="operator", via="api", start_sha=SHA, message_id=None
    )
    return task, wf, first


def to_freeze(h, first):
    return tr.close_and_next(h.core, first, "succeeded", "freeze")


def pending(h, wf):
    return rec.pending_question(h.core, wf)


async def answer(h, q, body, **kw):
    return await h.manager.answer(q.id, body, via="api", **kw)


# --- (1) one advance at a time; Conflict re-decides -------------------------


async def test_concurrent_advance_runs_once(h):
    _task, wf, first = make_wf(h)
    to_freeze(h, first)
    gate = asyncio.Event()

    async def block_then_close(view, step, n):
        await gate.wait()
        tr.close_and_next(h.core, step.id, "succeeded", None)

    runner = Recorder(block_then_close)
    h.engine.runners["freeze"] = runner
    a = asyncio.create_task(h.engine.advance(wf))
    b = asyncio.create_task(h.engine.advance(wf))
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(runner.calls) == 1
    gate.set()
    await asyncio.gather(a, b)
    assert len(runner.calls) == 1
    assert h.engine.waiting_reason(wf) == "no open step"
    assert pending(h, wf) is None


async def test_conflict_re_decides_instead_of_failing(h):
    _task, wf, first = make_wf(h)
    to_freeze(h, first)

    async def racy(view, step, n):
        if n == 1:
            raise tr.Conflict("someone moved it")
        tr.close_and_next(h.core, step.id, "succeeded", None)

    runner = Recorder(racy)
    h.engine.runners["freeze"] = runner
    await h.engine.advance(wf)
    assert len(runner.calls) == 2
    assert pending(h, wf) is None
    assert rec.get_workflow(h.core, wf).status == "active"


async def test_a_runner_that_changes_nothing_is_not_repeated(h):
    _task, wf, first = make_wf(h)
    to_freeze(h, first)
    runner = Recorder()
    h.engine.runners["freeze"] = runner
    await h.engine.advance(wf)
    assert len(runner.calls) == 1
    assert h.engine.waiting_reason(wf) == "in progress"


# --- (2) + (3) failure questions and their retry_step -----------------------


async def test_unexpected_exception_fails_the_step_with_a_question(h):
    _task, wf, first = make_wf(h)
    freeze = to_freeze(h, first)

    async def boom(view, step, n):
        raise RuntimeError("boom")

    h.engine.runners["freeze"] = Recorder(boom)
    await h.engine.advance(wf)
    await h.engine.settle()
    assert rec.get_step(h.core, freeze).state == "failed"
    q = pending(h, wf)
    assert q.kind == "failure" and q.step_id == freeze
    assert q.body["error_kind"] == "internal" and "boom" in q.body["detail"]
    assert q.body["actions"] == ["retry_step", "manual", "cancel"]
    assert q.body["plan"]["retry_step"] == {
        "next": "freeze",
        "purpose": "retry",
        "input": {"retry_of": freeze, "purpose_of_retry": "initial"},
    }
    assert rec.get_workflow(h.core, wf).status == "waiting_operator"
    assert ("workflow_question", {"question_id": q.id}) in h.seen


async def _site_internal(h):
    _task, wf, first = make_wf(h)
    step = to_freeze(h, first)

    async def boom(view, s, n):
        raise RuntimeError("boom")

    h.engine.runners["freeze"] = Recorder(boom)
    await h.engine.advance(wf)
    return wf, step, "freeze", "internal"


async def _site_not_built(h, monkeypatch):
    monkeypatch.setitem(e.STEP_RUNNERS, "freeze", "switchboard.workflow.nope:X")
    _task, wf, first = make_wf(h)
    step = to_freeze(h, first)
    await h.engine.advance(wf)
    q = pending(h, wf)
    assert "not built in this daemon" in q.body["detail"]
    return wf, step, "freeze", "not_built"


async def _site_run_stopped(h):
    _task, wf, first = make_wf(h)
    await h.engine.advance(wf)
    run = rec.run_for_step(h.core, first)
    assert run is not None and run.status == "running"
    await h.manager.stop(run.id)  # the operator's stop button
    await h.engine.settle()
    return wf, first, "plan", "run_stopped"


async def _site_persona_mismatch(h):
    task, wf, first = make_wf(h, personas={**h.personas, "plan": "p_gone"})
    await h.engine.advance(wf)
    q = pending(h, wf)
    assert "unknown persona p_gone" in q.body["detail"]
    assert h.core.held_reservation(task.id) is None
    return wf, first, "plan", "start_failed"


async def _site_runtime_unavailable(h):
    codex_plan = h.mk(name="CP", role="plan", runtime="codex", capability="read_only")
    _task, wf, first = make_wf(h, personas={**h.personas, "plan": codex_plan})
    h.manager.runtimes.pop("codex")
    await h.engine.advance(wf)
    q = pending(h, wf)
    assert "runtime 'codex' is not available" in q.body["detail"]
    return wf, first, "plan", "start_failed"


async def _site_failed_without_question(h):
    _task, wf, first = make_wf(h)
    step = to_freeze(h, first)
    # A crash between closing the step `failed` and raising its question.
    tr.cas_step(h.core, step, ("pending",), "failed", error="disk full")
    await h.engine.advance(wf)
    q = pending(h, wf)
    assert q.body["detail"] == "disk full"
    return wf, step, "freeze", "step_failed"


SITES = {
    "internal": _site_internal,
    "not_built": _site_not_built,
    "run_stopped": _site_run_stopped,
    "persona_mismatch": _site_persona_mismatch,
    "runtime_unavailable": _site_runtime_unavailable,
    "failed_without_question": _site_failed_without_question,
}


@pytest.mark.parametrize("site", sorted(SITES))
async def test_retry_step_default_plan_and_note(h, site, monkeypatch):
    fn = SITES[site]
    args = (h, monkeypatch) if site == "not_built" else (h,)
    wf, step_id, kind, error_kind = await fn(*args)
    await h.engine.settle()
    q = pending(h, wf)
    assert q is not None and q.kind == "failure"
    assert q.body["error_kind"] == error_kind
    assert "retry_step" in q.body["actions"] and "retry_step" in q.body["plan"]
    # The stuck runner / refusal is fixed before the operator retries.
    h.engine.runners["freeze"] = Recorder()
    h.engine.agent_steps = Idle()
    await answer(h, q, {"action": "retry_step", "note": NOTE})
    await h.engine.settle()
    steps = rec.steps_of(h.core, wf)
    old = next(s for s in steps if s.id == step_id)
    new = steps[steps.index(old) + 1]
    assert (new.kind, new.purpose) == (kind, "retry")
    assert new.input == {
        **old.input,
        "retry_of": step_id,
        "purpose_of_retry": old.purpose,
        "operator_note": NOTE,
    }
    assert h.core.get_question(q.id).status == "answered"


async def test_runtime_lock_is_a_question_without_retry(h):
    codex_plan = h.mk(name="CP", role="plan", runtime="codex", capability="read_only")
    shared = h.tmp / "ws" / "shared"
    h.agent.workspace = shared
    # A codex run already used this workspace (a planted earlier step).
    _t0, wf0, first0 = make_wf(h, personas={**h.personas, "plan": codex_plan})
    await h.engine.advance(wf0)
    run0 = rec.run_for_step(h.core, first0)
    h.core.set_run_status(run0.id, "done")
    # The next plan step of the same task, now with a claude persona, in the
    # same workspace: the per-workspace lock refuses it.
    tr.close_and_next(h.core, first0, "succeeded", None)
    with h.core.tx():
        tr.insert_step_tx(h.core, wf0, "plan", purpose="revision")
        h.core.conn.execute(
            "UPDATE workflows SET personas_json = ? WHERE id = ?",
            (json.dumps(h.personas), wf0),
        )
    await h.engine.advance(wf0)
    q = pending(h, wf0)
    assert q.body["error_kind"] == "runtime_locked"
    assert q.body["actions"] == ["manual", "cancel"] and q.body["plan"] == {}


# --- (4) manual and cancel ---------------------------------------------------


async def _failure(h, wf, first):
    view = rec.load_view(h.core, wf)
    await h.engine.fail_step(
        view,
        view.open_step,
        error_kind="x",
        detail="d",
        actions=["retry_step", "manual", "cancel"],
    )
    return pending(h, wf)


async def test_manual_makes_the_task_a_queueable_draft(h):
    task, wf, first = make_wf(h)
    q = await _failure(h, wf, first)
    await answer(h, q, {"action": "manual"})
    assert rec.get_workflow(h.core, wf).status == "manual"
    assert h.core.get_task(task.id).status == "draft"
    assert not h.engine.owns(h.core.get_task(task.id))
    # One transaction: the answer, the workflow's `manual` and the task's
    # `draft` are written together (no event between them).
    kinds = [
        ev["kind"]
        for ev in h.core.conn.execute(
            "SELECT kind FROM events WHERE id > (SELECT MAX(id) FROM events"
            " WHERE kind = 'question.answered') ORDER BY id"
        )
    ]
    assert kinds[:3] == ["workflow.status", "workflow.status", "task.status"]
    app = FastAPI()
    app.include_router(api_router(h.manager), prefix="/api")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sb"
    ) as client:
        r = await client.post(f"/api/tasks/{task.id}/queue", headers=H)
    assert r.status_code == 200, r.text
    await h.manager.pump_queue()
    assert len(h.claude.started) == 1
    assert h.claude.started[0][0].run_id
    run = h.core.list_runs(task_id=task.id)[0]
    assert run.step_id is None


async def test_cancel_closes_the_task_cancelled(h):
    task, wf, first = make_wf(h)
    await h.engine.advance(wf)  # plan run starts
    run = rec.run_for_step(h.core, first)
    q = await _failure(h, wf, first)
    await answer(h, q, {"action": "cancel"})
    await h.engine.settle()
    assert rec.get_workflow(h.core, wf).status == "cancelled"
    assert h.core.get_task(task.id).status == "cancelled"
    assert h.core.get_run(run.id).status == "stopped"


async def test_gate_cancel_closes_the_gate_step(h):
    task, wf, first = make_wf(h)
    gate = tr.close_and_next(h.core, first, "succeeded", "plan_gate")
    with h.core.tx():
        tr.cas_step_tx(h.core, gate, ("pending",), "running")
        wq.raise_tx(
            h.core,
            wf_id=wf,
            step_id=gate,
            kind="approval",
            body={"gate": "plan", "actions": list(wq.GATE_ACTIONS)},
        )
    await answer(h, pending(h, wf), {"action": "cancel"})
    assert rec.get_step(h.core, gate).state == "cancelled"
    assert h.core.get_task(task.id).status == "cancelled"


# --- (5) close and publication -----------------------------------------------


def _attempted_op(h, wf, step):
    now = h.core.now()
    with h.core.tx():
        h.core.conn.execute(
            "INSERT INTO candidates (id, workflow_id, step_id, seq, branch, head_sha,"
            " tree_sha, base_sha, target_ref, target_sha, changed_json, files_changed,"
            " status, created_at, updated_at) VALUES ('c_1', ?, ?, 1, 'sb/x', ?, ?, ?,"
            " 'main', ?, '[]', 0, 'frozen', ?, ?)",
            (wf, step, SHA, SHA, SHA, SHA, now, now),
        )
        h.core.conn.execute(
            "INSERT INTO publication_ops (id, workflow_id, candidate_id, kind, op_key,"
            " state, request_json, created_at, updated_at) VALUES"
            " ('op_1', ?, 'c_1', 'push', 'k1', 'attempted', '{}', ?, ?)",
            (wf, now, now),
        )


async def test_close_during_attempted_publication_is_refused(h):
    task, wf, first = make_wf(h)
    _attempted_op(h, wf, first)
    before = h.core.last_event_id()
    with pytest.raises(PublicationInProgress):
        await h.manager.close_task(task.id, "cancelled")
    assert h.core.get_task(task.id).status != "cancelled"
    assert rec.get_workflow(h.core, wf).status == "active"
    assert h.core.last_event_id() == before


async def test_cancel_or_manual_answer_during_publication_is_refused(h):
    _task, wf, first = make_wf(h)
    q = await _failure(h, wf, first)
    _attempted_op(h, wf, first)
    for action in ("cancel", "manual"):
        with pytest.raises(ValueError, match="publication in progress"):
            await answer(h, q, {"action": action})
    assert h.core.get_question(q.id).status == "pending"


async def test_delivered_workflow_close_done_keeps_delivered(h):
    task, wf, first = make_wf(h)
    tr.close_and_next(h.core, first, "succeeded", None)
    tr.set_status(h.core, wf, "delivered")
    await h.manager.close_task(task.id, "done")
    assert rec.get_workflow(h.core, wf).status == "delivered"
    assert h.core.get_task(task.id).status == "done"


# --- (6) SQLite stays on the loop thread -------------------------------------


class LoopOnlyConn:
    def __init__(self, conn):
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_owner", threading.get_ident())
        object.__setattr__(self, "violations", [])

    def __getattr__(self, name):
        if threading.get_ident() != self._owner:
            self.violations.append(name)
        return getattr(self._conn, name)


async def test_engine_never_touches_sqlite_from_a_thread(h, monkeypatch):
    guarded = LoopOnlyConn(h.core.conn)
    h.core.conn = guarded  # type: ignore[assignment]
    task, wf, first = make_wf(h)
    h.agent.next["plan"] = "plan_gate"
    await h.engine.advance(wf)
    run = rec.run_for_step(h.core, first)
    await h.manager.turn_finished(run.id, "done")
    await h.engine.settle()
    q = await _failure(h, wf, first) if pending(h, wf) is None else pending(h, wf)
    with h.core.tx():
        tr.add_workspace_tx(
            h.core, task_id=task.id, kind="plan", path=str(h.tmp / "gone")
        )
    await h.manager.close_task(task.id, "cancelled")
    await h.engine.settle()
    assert q is not None
    assert rec.live_workspaces(h.core, task.id) == []
    assert guarded.violations == []


# --- (7) manual runs ---------------------------------------------------------


async def test_run_idle_of_a_manual_run_is_ignored(h):
    task = h.core.create_task("manual", "app")
    run = await h.manager.start_task(task.id)
    calls = []
    h.engine.advance = lambda wf_id: calls.append(wf_id)  # type: ignore[assignment]
    await h.manager.turn_finished(run.id, "done")
    await h.engine.listener("run_stopped", {"run_id": run.id})
    assert calls == []


# --- (8) recovery ------------------------------------------------------------


async def test_recover_kicks_and_never_waits(h):
    forever = asyncio.Event()
    entered: list[str] = []

    async def hang(view, step, n):
        entered.append(view.workflow.id)
        await forever.wait()

    h.engine.runners["freeze"] = Recorder(hang)
    wfs = []
    for i in range(2):
        _, wf, first = make_wf(h, title=f"t{i}")
        to_freeze(h, first)
        wfs.append(wf)
    # A waiting_operator workflow is not kicked (it waits on its question).
    _, other, other_first = make_wf(h, title="waits")
    await _failure(h, other, other_first)
    h.engine.recover()  # a plain call: returns at once
    for _ in range(10):
        await asyncio.sleep(0)
    assert sorted(entered) == sorted(wfs)
    await h.engine.stop()
    assert all(t.done() for t in list(h.engine._tasks)) or not h.engine._tasks
    assert h.engine.kick(wfs[0]) is None  # stopped: no new work


async def test_recover_finishes_a_delivered_workflow_once(h):
    task, wf, first = make_wf(h)
    tr.close_and_next(h.core, first, "succeeded", None)
    with h.core.tx():
        tr.set_status_tx(h.core, wf, "delivered")
        mid = h.core._record_message_tx("core_to_user", "telegram", "PR opened: x")
        h.core._event("workflow", wf, "workflow.delivered", notice_message_id=mid)
    assert h.core.get_task(task.id).status not in ("done", "cancelled")
    h.engine.recover()
    await h.engine.settle()
    assert h.core.get_task(task.id).status == "done"
    assert h.notices == [mid]
    h.engine.recover()  # a second pass: the task is closed, nothing again
    await h.engine.settle()
    await h.engine.finish_delivered(wf)
    assert h.notices == [mid]
    rows = h.core.conn.execute(
        "SELECT COUNT(*) FROM messages WHERE direction = 'core_to_user'"
    ).fetchone()[0]
    assert rows == 1


async def test_recover_closes_the_task_of_a_cancelled_workflow(h):
    task, wf, first = make_wf(h)
    with h.core.tx():
        tr.cas_step_tx(h.core, first, ("pending",), "cancelled")
        tr.set_status_tx(h.core, wf, "cancelled")
    h.engine.recover()
    await h.engine.settle()
    assert h.core.get_task(task.id).status == "cancelled"


# --- (9) + (10) independence and the capacity reason -------------------------


async def test_excluded_accounts_and_waiting_reason(h):
    claude_review = h.mk(
        name="CR", role="review", runtime="claude", capability="read_only"
    )
    personas = {**h.personas, "review": claude_review}
    task, wf, first = make_wf(h, personas=personas)
    # A build run on claude-a, moved there from claude-b by the operator.
    build = tr.close_and_next(h.core, first, "succeeded", "build")
    await h.engine.advance(wf)
    brun = rec.run_for_step(h.core, build)
    assert brun.account == "claude-a"
    h.core.record_event(
        "run", brun.id, "run.account_switched", **{"from": "claude-b"}, to="claude-a"
    )
    with h.core.tx():
        h.core._set_run_status_tx(brun.id, "done")
        tr.close_and_next_tx(h.core, build, "succeeded", "review")
    assert h.engine.builder_accounts(wf) == {"claude-a", "claude-b"}
    await h.engine.advance(wf)
    review = rec.open_step(h.core, wf)
    assert review.kind == "review" and review.state == "waiting_capacity"
    assert h.core.get_task(task.id).status == "queued"
    reason = h.engine.waiting_reason(wf)
    assert reason.startswith("Review waiting for a claude account")
    assert "claude-a: built this delivery (independence)" in reason
    assert "claude-b: built this delivery (independence)" in reason
    # A review run is excluded from every build account (plan review I5).
    run = h.core.create_run(
        task.id, "claude", "review", "claude-c", "/w", "", step_id=review.id
    )
    assert h.engine.excluded_accounts(run) == {"claude-a", "claude-b"}
    plan_run = rec.run_for_step(h.core, first)
    assert plan_run is None or h.engine.excluded_accounts(plan_run) == frozenset()


async def test_capacity_wait_returns_waiting_and_keeps_fifo(h):
    until = h.core.clock() + timedelta(hours=3)
    for alias in ("claude-a", "claude-b"):
        capacity.set_cooldown(h.core, alias, until)
    task, wf, first = make_wf(h)
    await h.engine.advance(wf)
    assert rec.get_step(h.core, first).state == "waiting_capacity"
    assert h.core.get_task(task.id).status == "queued"
    reason = h.engine.waiting_reason(wf)
    stamp = f"{until:%Y-%m-%d %H:%M}Z"
    assert "claude-a: rate cooldown until " + stamp in reason
    assert "claude-b: rate cooldown until " + stamp in reason
    assert h.engine.queued_runtime(h.core.get_task(task.id)) == "claude"
    # A manual claude task queued behind it.
    manual = h.core.create_task("manual", "app", queued=True)
    # Task 11a review M8: a spy proves the queue went through the guard.
    through_guard: list[str] = []
    real_start_waiting = h.engine.start_waiting_step

    async def spy(t):
        through_guard.append(t.id)
        return await real_start_waiting(t)

    h.engine.start_waiting_step = spy
    started = await h.manager.pump_queue()
    assert started == []
    assert through_guard == [task.id]  # the guard is what the queue used
    out = await h.engine.start_waiting_step(h.core.get_task(task.id))
    assert out == _Waiting("claude", "account")
    assert rec.get_step(h.core, first).state == "waiting_capacity"
    # Capacity frees: the delivery (first in the queue) starts first.
    with h.core.tx():
        h.core.conn.execute("UPDATE accounts SET cooldown_until = NULL")
    started = await h.manager.pump_queue()
    assert [r.task_id for r in started] == [task.id, manual.id]
    step = rec.get_step(h.core, first)
    assert step.state == "running" and step.run_id == started[0].id
    assert started[0].step_id == first


# --- (11) closed tasks (carry-over) ------------------------------------------


async def test_close_stops_do_not_raise_a_failure_question(h):
    task, wf, first = make_wf(h)
    await h.engine.advance(wf)
    run = rec.run_for_step(h.core, first)
    with h.core.tx():
        tr.add_workspace_tx(h.core, task_id=task.id, kind="plan", path=str(h.tmp / "p"))
    await h.manager.close_task(task.id, "cancelled")
    await h.engine.settle()
    assert h.core.get_run(run.id).status == "stopped"
    assert rec.get_workflow(h.core, wf).status == "cancelled"
    assert rec.get_step(h.core, first).state == "cancelled"
    assert (
        h.core.conn.execute(
            "SELECT COUNT(*) FROM workflow_questions WHERE workflow_id = ?", (wf,)
        ).fetchone()[0]
        == 0
    )
    assert rec.live_workspaces(h.core, task.id) == []


async def test_a_closed_task_finishes_its_workflow_on_advance_and_recover(h):
    task, wf, first = make_wf(h)
    q = await _failure(h, wf, first)
    h.core.set_task_status(task.id, "done")  # a close whose after_close never ran
    h.engine.recover()
    await h.engine.settle()
    assert rec.get_workflow(h.core, wf).status == "cancelled"
    assert h.core.get_question(q.id).status == "cancelled"


async def test_recover_replays_a_recorded_close_failure(h, monkeypatch):
    task, wf, _first = make_wf(h)
    with h.core.tx():
        tr.add_workspace_tx(
            h.core, task_id=task.id, kind="review", path=str(h.tmp / "r")
        )
    real = h.engine._release_workspaces
    fails = [True]

    async def flaky(task, status):
        if fails.pop() if fails else False:
            raise OSError("git worktree remove failed")
        await real(task, status)

    monkeypatch.setattr(h.engine, "_release_workspaces", flaky)
    await h.manager.close_task(task.id, "cancelled")
    kinds = [ev["kind"] for ev in h.core.events_for("task", task.id)]
    assert "workflow.close_failed" in kinds
    assert len(rec.live_workspaces(h.core, task.id)) == 1
    assert rec.get_workflow(h.core, wf).status == "cancelled"
    h.engine.recover()
    await h.engine.settle()
    assert rec.live_workspaces(h.core, task.id) == []
    kinds = [ev["kind"] for ev in h.core.events_for("task", task.id)]
    assert kinds[-1] == "workflow.close_replayed"
    h.engine.recover()  # replayed once only
    await h.engine.settle()
    kinds = [ev["kind"] for ev in h.core.events_for("task", task.id)]
    assert kinds.count("workflow.close_replayed") == 1


# --- (14) answers ------------------------------------------------------------


def _gate_with_two_versions(h):
    task, wf, first = make_wf(h)
    outs = []
    with h.core.tx():
        for v in (1, 2):
            outs.append(
                tr.record_output_tx(
                    h.core,
                    wf_id=wf,
                    step_id=first,
                    run_id=None,
                    kind="plan",
                    schema="switchboard.plan/1",
                    author="agent",
                    status="accepted",
                    body={"summary_plain": f"v{v}"},
                    text=f"# v{v}",
                    sha256=str(v) * 64,
                    problems=[],
                    version=v,
                )
            )
        tr.close_and_next_tx(h.core, first, "succeeded", "plan_gate")
        gate = rec.open_step(h.core, wf)
        tr.cas_step_tx(h.core, gate.id, ("pending",), "running")
        wq.raise_tx(
            h.core,
            wf_id=wf,
            step_id=gate.id,
            kind="approval",
            body={
                "gate": "plan",
                "plan_output_id": outs[0],
                "actions": list(wq.GATE_ACTIONS),
            },
        )
    return task, wf, gate.id, outs


async def test_a_stale_approve_is_refused_inside_the_transaction(h):
    _task, wf, gate, (v1, v2) = _gate_with_two_versions(h)
    q = pending(h, wf)
    before = h.core.last_event_id()
    # Validated earlier (v1 was latest then); v2 landed since: the engine
    # re-validates in its transaction.
    with pytest.raises(wq.StaleAnswer):
        await h.engine.answer(
            q, {"action": "approve", "plan_output_id": v1}, by="user", via="api"
        )
    assert h.core.last_event_id() == before
    assert h.core.get_question(q.id).status == "pending"
    with pytest.raises(ValueError, match="only the operator"):
        await h.engine.answer(q, {"action": "approve"}, by="orchestrator", via="tool")
    await answer(h, q, {"action": "approve", "plan_output_id": v2})
    assert rec.get_workflow(h.core, wf).approved_plan_id == v2
    build = rec.open_step(h.core, wf)
    assert (build.kind, build.input) == ("build", {"plan_output_id": v2})
    assert rec.get_step(h.core, gate).state == "succeeded"
    with pytest.raises(AlreadyAnswered):
        await answer(h, q, {"action": "approve"})
    await h.engine.settle()
    assert ("start", build.id) in h.agent.calls


async def test_request_changes_reopens_the_planner_with_feedback(h):
    _task, wf, _gate, (_v1, v2) = _gate_with_two_versions(h)
    await answer(
        h, pending(h, wf), {"action": "request_changes", "feedback": " add tests "}
    )
    plan = rec.open_step(h.core, wf)
    assert (plan.kind, plan.purpose) == ("plan", "revision")
    assert plan.input == {"feedback": "add tests", "previous_plan_id": v2}


# --- (15) generic plan entries -----------------------------------------------


def _question(h, wf, step, actions, plan):
    with h.core.tx():
        tr.cas_step_tx(h.core, step, ("pending",), "failed")
        return wq.raise_tx(
            h.core,
            wf_id=wf,
            step_id=step,
            kind="failure",
            body={"error_kind": "cap", "detail": "d", "actions": actions, "plan": plan},
        )


async def test_generic_plan_entry_bumps_and_opens_the_next_step(h):
    _task, wf, first = make_wf(h)
    _question(
        h,
        wf,
        first,
        ["one_more_cycle", "manual", "cancel"],
        {
            "one_more_cycle": {
                "next": "build",
                "purpose": "correction",
                "input": {"packets": ["vd_1/p1"]},
                "cycle": True,
                "extend_cap": True,
                "rebuild": True,
            }
        },
    )
    await answer(h, pending(h, wf), {"action": "one_more_cycle"})
    w = rec.get_workflow(h.core, wf)
    assert (w.cycles_used, w.cycle_cap, w.rebuilds_used) == (1, 6, 1)
    build = rec.open_step(h.core, wf)
    assert (build.kind, build.purpose, build.input) == (
        "build",
        "correction",
        {"packets": ["vd_1/p1"]},
    )


async def test_a_plan_entry_with_an_unknown_kind_is_refused_before_answering(h):
    _task, wf, first = make_wf(h)
    _question(
        h, wf, first, ["retry_step", "cancel"], {"retry_step": {"next": "deploy"}}
    )
    q = pending(h, wf)
    with pytest.raises(ValueError, match="unknown step kind"):
        await answer(h, q, {"action": "retry_step"})
    assert h.core.get_question(q.id).status == "pending"


async def test_return_to_builder_entry_runs_task_14s_helper_in_the_transaction(
    h, monkeypatch
):
    _task, wf, first = make_wf(h)
    _question(
        h,
        wf,
        first,
        ["deny", "manual", "cancel"],
        {
            "deny": {
                "return_to_builder": {
                    "source": "agent_config",
                    "source_id": "q_x",
                    "packets": [1],
                }
            }
        },
    )
    q = pending(h, wf)
    # Not built (a daemon without the helper's module): refused, nothing
    # changes. M4 Task 14: core_steps exists now, so the missing module is
    # named explicitly (same assertion as before).
    monkeypatch.setattr(
        e, "RETURN_TO_BUILDER", "switchboard.workflow.nope:return_to_builder_tx"
    )
    with pytest.raises(ValueError, match="not built"):
        await answer(h, q, {"action": "deny"})
    assert h.core.get_question(q.id).status == "pending"
    seen = []

    def rtb(engine, view, step, *, packets, source, source_id, outcome):
        assert engine.core.conn.in_transaction
        seen.append((step.id, packets, source, source_id, outcome))
        tr.insert_step_tx(engine.core, view.workflow.id, "build", purpose="correction")

    import types

    fake = types.ModuleType("switchboard.workflow.fake_core_steps")
    fake.return_to_builder_tx = rtb  # type: ignore[attr-defined]
    monkeypatch.setitem(__import__("sys").modules, fake.__name__, fake)
    monkeypatch.setattr(e, "RETURN_TO_BUILDER", f"{fake.__name__}:return_to_builder_tx")
    await answer(h, q, {"action": "deny"})
    assert seen == [(first, [1], "agent_config", "q_x", "deny")]
    assert rec.open_step(h.core, wf).purpose == "correction"


async def test_draft_workflow_owns_its_task(h):
    task = h.core.create_task("draft", "app", mode="code", workflow="deliver")
    tr.create_workflow(
        h.core,
        task_id=task.id,
        personas=h.personas,
        cycle_cap=5,
        branch=f"sb/{task.id}",
        base_ref="main",
        repo_slug="o/r",
    )
    assert h.engine.owns(task)
    from switchboard.core.runs import WorkflowOwned

    with pytest.raises(WorkflowOwned):
        await h.manager.start_task(task.id)
