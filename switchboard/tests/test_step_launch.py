"""M4 Task 8: RunManager step launches, run completion and the workflow guard.

Failure modes pinned here (plan Task 8):
(1) a step start calls ensure_worktree / set_task_worktree (a review run in
    `task.c1.review` repoints the task's worktree);
(2) the runtime lock is per task instead of per workspace (a Codex review
    checkout locked by a Claude build), or a Codex run in the Claude build
    worktree is let through; manual tasks change behaviour;
(3) `exclude_accounts` covering every account substitutes another one or
    errors instead of queueing with `task.no_capacity`;
(4) a builder session is resumed on an account that does not hold it;
(5) a step run's failure question offers `requeue`, or a review run's
    `retry_other_account` lists a builder account (plan review I5);
(6) `pump_queue` spins on a guarded task whose guard has nothing to start;
(7) a workflow question answered through RunManager reaches
    Core.answer_question (run table only) instead of the guard;
(8) a close refused by the guard changes something;
(9) a manual start of a guarded task claims anything before refusing;
(10) snapshot_for_persona silently changes a persona's role, or widens a
     read-only mode.
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.config import AccountConfig
from switchboard.core import capacity, persona_store
from switchboard.core.persona_resolve import PersonaMismatch, snapshot_for_persona
from switchboard.core.personas import PersonaSpec
from switchboard.core.runs import (
    PublicationInProgress,
    RunManager,
    RuntimeLocked,
    StepLaunch,
    WorkflowOwned,
)
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.api import api_router
from tests.test_worktrees import make_repo

H = {"Tailscale-User-Login": "me@example.com"}


class Guard:
    def __init__(self, owned=()):
        self.owned, self.started, self.answers, self.closed = set(owned), [], [], []
        self.refuse_close = False

    def owns(self, task):
        return task.id in self.owned

    def queued_runtime(self, task):
        return "codex"

    async def start_waiting_step(self, task):
        self.started.append(task.id)
        return None

    def validate_answer(self, q, answer):
        pass

    async def answer(self, q, answer, *, by, via):
        self.answers.append((q.id, answer))
        return q

    def before_close(self, task):
        if self.refuse_close:
            raise PublicationInProgress("publication in progress; try again")

    async def after_close(self, task, status):
        self.closed.append((task.id, status))

    def excluded_accounts(self, run):
        return self.excluded

    excluded = frozenset()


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

    personas = SimpleNamespace(
        plan=mk(name="P", role="plan", runtime="claude", capability="read_only"),
        build=mk(name="B", role="build", runtime="claude", capability="build"),
        review=mk(name="R", role="review", runtime="codex", capability="read_only"),
    )
    guard = Guard()
    manager.workflow_guard = guard
    return SimpleNamespace(
        core=core,
        manager=manager,
        claude=claude,
        codex=codex,
        p=personas,
        guard=guard,
        tmp=tmp_path,
        config=config,
    )


def launch(h, persona, mode, ws: Path, **kw) -> StepLaunch:
    ws.mkdir(parents=True, exist_ok=True)
    return StepLaunch(
        step_id=kw.pop("step_id", "st_1"),
        persona_id=persona,
        mode=mode,
        workspace=ws,
        branch=kw.pop("branch", None),
        prompt=kw.pop("prompt", "do it"),
        **kw,
    )


def set_deliver(core, task_id):
    with core.tx():
        core.conn.execute(
            "UPDATE tasks SET workflow = 'deliver' WHERE id = ?", (task_id,)
        )


async def test_step_run_uses_its_workspace_persona_and_step(h):
    task = h.core.create_task("t", "app", mode="deliver")
    ws = h.tmp / "w" / "t.c1.review"
    run = await h.manager.start_step(task.id, launch(h, h.p.review, "review", ws))
    assert (run.step_id, run.runtime, run.worktree) == ("st_1", "codex", str(ws))
    spec, prompt = h.codex.started[0]
    assert (spec.capability, prompt) == ("read_only", "do it")
    assert spec.cwd == ws
    assert h.core.get_task(task.id).worktree is None  # never repointed
    assert not (h.config.settings.worktree_root / "app" / task.id).exists()


async def test_runtime_lock_is_per_workspace(h):
    task = h.core.create_task("t", "app", mode="deliver")
    ws_build = h.tmp / "w" / "t"
    r1 = await h.manager.start_step(task.id, launch(h, h.p.build, "code", ws_build))
    h.core.set_run_status(r1.id, "done")
    r2 = await h.manager.start_step(
        task.id,
        launch(h, h.p.review, "review", h.tmp / "w" / "t.c1.review", step_id="st_2"),
    )
    assert r2.runtime == "codex"
    h.core.set_run_status(r2.id, "done")
    with pytest.raises(RuntimeLocked):
        await h.manager.start_step(
            task.id, launch(h, h.p.review, "review", ws_build, step_id="st_3")
        )
    # Nothing was claimed by the refused start.
    assert h.core.held_reservation(task.id) is None


async def test_manual_tasks_keep_the_per_task_lock(harness):
    # No worktree argument: every run of the task counts, as before M4.
    task = harness.core.create_task("t", "app")
    run = await harness.manager.start_task(task.id)
    harness.core.set_run_status(run.id, "done")
    with pytest.raises(RuntimeLocked):
        harness.manager.check_runtime_lock(task.id, "codex")


async def test_manual_start_of_a_former_delivery_locks_only_its_worktree(h):
    # Plan review I13: the operator took a delivery over (workflow column
    # stays 'deliver', the guard no longer owns it). A Codex review checkout
    # does not lock the Claude build worktree.
    task = h.core.create_task("t", "app", mode="code")
    set_deliver(h.core, task.id)
    rv = await h.manager.start_step(
        task.id, launch(h, h.p.review, "review", h.tmp / "w" / "t.c1.review")
    )
    h.core.set_run_status(rv.id, "done")
    run = await h.manager.start_task(task.id)
    assert run.runtime == "claude" and run.step_id is None
    assert h.core.get_task(task.id).worktree == run.worktree
    h.core.set_run_status(run.id, "done")
    with pytest.raises(RuntimeLocked):
        h.manager.check_runtime_lock(task.id, "codex", worktree=run.worktree)


async def test_excluded_accounts_queue_without_substitution(h):
    task = h.core.create_task("t", "app", mode="deliver")
    out = await h.manager.start_step(
        task.id,
        launch(
            h,
            h.p.review,
            "review",
            h.tmp / "w" / "r",
            exclude_accounts=frozenset({"codex-a"}),
        ),
    )
    assert out is None and h.core.get_task(task.id).status == "queued"
    assert h.claude.started == [] and h.codex.started == []
    assert h.core.list_runs(task_id=task.id) == []
    assert h.core.held_reservation(task.id) is None
    kinds = [e["kind"] for e in h.core.events_for("task", task.id)]
    assert "task.no_capacity" in kinds


async def test_resume_only_on_the_same_account(h):
    task = h.core.create_task("t", "app", mode="deliver")
    ws = h.tmp / "w" / "t"
    r = await h.manager.start_step(
        task.id,
        launch(
            h,
            h.p.build,
            "code",
            ws,
            resume_session="sess-old",
            resume_account="claude-a",
            handoff_prompt="handoff",
            preferred_accounts=("claude-a",),
        ),
    )
    assert h.claude.resumed[0][0].session_id == "sess-old" and r.account == "claude-a"
    assert h.claude.resumed[0][1] == "do it" and h.claude.started == []
    h.core.set_run_status(r.id, "done")
    r2 = await h.manager.start_step(
        task.id,
        launch(
            h,
            h.p.build,
            "code",
            ws,
            step_id="st_2",
            resume_session="sess-old",
            resume_account="claude-a",
            handoff_prompt="handoff",
            exclude_accounts=frozenset({"claude-a"}),
        ),
    )
    assert r2.account == "claude-b" and h.claude.started[-1][1] == "handoff"
    assert h.claude.started[-1][0].session_id is None  # never --resume elsewhere
    assert len(h.claude.resumed) == 1


async def test_step_failure_offers_no_requeue(h):
    task = h.core.create_task("t", "app", mode="deliver")
    run = await h.manager.start_step(
        task.id, launch(h, h.p.build, "code", h.tmp / "w" / "t")
    )
    await h.manager.failed(run.id, "crash", "boom")
    q = h.core.pending_question_for(run.id)
    assert "requeue" not in q.body["actions"]
    assert q.body["actions"][:2] == ["retry", "stop"]


async def test_manual_failure_still_offers_requeue(harness):
    task = harness.core.create_task("t", "app")
    run = await harness.manager.start_task(task.id)
    await harness.manager.failed(run.id, "crash", "boom")
    q = harness.core.pending_question_for(run.id)
    assert q.body["actions"] == ["retry", "requeue", "stop"]


async def test_review_retry_never_moves_onto_a_builder_account(h):
    # Plan review I5: a Claude reviewer (override) on claude-b, the builder used
    # claude-a: a rate limit offers no account, so no retry_other_account.
    reviewer = persona_store.create_persona(
        h.core,
        PersonaSpec(name="CR", role="review", runtime="claude", capability="read_only"),
    ).id
    task = h.core.create_task("t", "app", mode="deliver")
    h.guard.excluded = frozenset({"claude-a"})
    run = await h.manager.start_step(
        task.id,
        launch(
            h,
            reviewer,
            "review",
            h.tmp / "w" / "t.c1.review",
            exclude_accounts=frozenset({"claude-a"}),
        ),
    )
    assert run.account == "claude-b"
    await h.manager.failed(run.id, "rate_limit", "429")
    q = h.core.pending_question_for(run.id)
    assert "retry_other_account" not in q.body["actions"]
    assert "claude-a" not in q.body.get("other_accounts", [])
    with pytest.raises(ValueError):
        h.manager.validate_answer(
            q, {"action": "retry_other_account", "account": "claude-a"}
        )


async def test_review_move_without_a_named_account_skips_builder_accounts(h):
    # I5 on the move itself: with claude-c free and claude-a the builder's,
    # a review run on claude-b may move only to claude-c.
    h.config.accounts.append(
        AccountConfig(alias="claude-c", provider="claude", config_dir=h.tmp / "cc")
    )
    capacity.sync_accounts(h.core, h.config.accounts)
    reviewer = persona_store.create_persona(
        h.core,
        PersonaSpec(name="CR", role="review", runtime="claude", capability="read_only"),
    ).id
    task = h.core.create_task("t", "app", mode="deliver")
    h.guard.excluded = frozenset({"claude-a"})
    run = await h.manager.start_step(
        task.id,
        launch(
            h,
            reviewer,
            "review",
            h.tmp / "w" / "t.c1.review",
            exclude_accounts=frozenset({"claude-a"}),
            preferred_accounts=("claude-b",),
        ),
    )
    assert run.account == "claude-b"
    await h.manager.failed(run.id, "auth", "logged out")
    q = h.core.pending_question_for(run.id)
    assert q.body["other_accounts"] == ["claude-c"]

    async def handoff(run, old, new):
        return "handoff"

    h.manager.move_session = handoff
    await h.manager.answer(q.id, {"action": "retry_other_account"}, via="api")
    events = [e["kind"] for e in h.core.events_for("run", run.id)]
    assert "run.account_switch_refused" not in events, events
    assert h.core.get_run(run.id).account == "claude-c"


async def test_guarded_tasks_are_refused_and_pumped_without_spinning(h):
    task = h.core.create_task("t", "app", mode="deliver", queued=True)
    h.guard.owned.add(task.id)
    with pytest.raises(WorkflowOwned):
        await h.manager.start_task(task.id)
    assert h.core.held_reservation(task.id) is None
    started = await asyncio.wait_for(h.manager.pump_queue(), 2)
    assert started == [] and h.guard.started == [task.id]
    assert h.core.get_task(task.id).status == "queued"  # not parked


async def test_pump_uses_the_guards_runtime_for_fifo(h):
    # The guarded task waits on codex (its review step): a later codex task is
    # held back only when the guard's start reports that runtime waiting.
    task = h.core.create_task("t", "app", mode="deliver", queued=True)
    h.guard.owned.add(task.id)
    assert h.manager._queue_runtime(h.core.get_task(task.id)) == "codex"


async def test_stop_notifies_and_close_calls_the_guard(h):
    seen = []

    async def listener(kind, data):
        seen.append((kind, data))

    h.manager.listeners.append(listener)
    task = h.core.create_task("t", "app", mode="deliver")
    set_deliver(h.core, task.id)
    run = await h.manager.start_step(
        task.id, launch(h, h.p.build, "code", h.tmp / "w" / "t")
    )
    await h.manager.stop(run.id)
    await h.manager.close_task(task.id, "cancelled")
    assert ("run_stopped", {"run_id": run.id}) in seen
    assert h.guard.closed == [(task.id, "cancelled")]


async def test_close_refused_by_the_guard_changes_nothing(h):
    task = h.core.create_task("t", "app", mode="deliver")
    set_deliver(h.core, task.id)
    ws = h.tmp / "w" / "t"
    run = await h.manager.start_step(task.id, launch(h, h.p.build, "code", ws))
    h.guard.refuse_close = True
    with pytest.raises(PublicationInProgress):
        await h.manager.close_task(task.id, "cancelled")
    assert h.core.get_run(run.id).status == "running"
    assert h.core.get_task(task.id).status == "active"
    assert ws.exists() and h.guard.closed == []


async def test_close_of_a_manual_task_never_calls_the_guard(h):
    task = h.core.create_task("t", "app")
    h.guard.refuse_close = True
    await h.manager.close_task(task.id, "done")
    assert h.guard.closed == []


async def test_close_session_never_raises(h):
    task = h.core.create_task("t", "app", mode="deliver")
    run = await h.manager.start_step(
        task.id, launch(h, h.p.build, "code", h.tmp / "w" / "t")
    )
    await h.manager.close_session(run.id)
    assert h.claude.closed == [run.id]
    await h.manager.close_session("r_nope")  # logged, not raised


async def test_workflow_question_answers_go_to_the_guard(h):
    task = h.core.create_task("t", "app", mode="deliver")
    with h.core.tx():
        h.core.conn.execute(
            "INSERT INTO workflows (id, task_id, kind, version, status,"
            " personas_json, cycle_cap, branch, base_ref, repo_slug, created_at,"
            " updated_at) VALUES ('wf_1', ?, 'deliver', 1, 'active', '{}', 5,"
            " 'sb/x', 'main', 'o/r', 'now', 'now')",
            (task.id,),
        )
        h.core.conn.execute(
            "INSERT INTO workflow_questions (id, workflow_id, step_id, kind,"
            " body_json, status, created_at) VALUES ('q_w', 'wf_1', NULL,"
            " 'approval', '{\"gate\": \"plan\"}', 'pending',"
            " '2026-10-04T00:00:00+00:00')"
        )
    q = await h.manager.answer("q_w", {"action": "approve"}, via="api")
    assert q.id == "q_w" and h.guard.answers == [("q_w", {"action": "approve"})]
    count = h.core.conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
    assert count == 0
    assert h.core.get_question("q_w").status == "pending"  # the guard's to answer
    h.manager.workflow_guard = None
    with pytest.raises(ValueError):
        await h.manager.answer("q_w", {"action": "approve"}, via="api")


def test_snapshot_for_persona_never_changes_roles(h):
    with pytest.raises(PersonaMismatch):
        snapshot_for_persona(h.core, h.p.build, "review")
    snap = snapshot_for_persona(h.core, h.p.plan, "plan")
    assert (snap.capability, snap.mode) == ("read_only", "plan")
    # A build persona in a read-only mode would be narrowed, but its role is
    # refused first; a build persona in code mode keeps build.
    assert snapshot_for_persona(h.core, h.p.build, "code").capability == "build"
    # A review persona snapshot carries the step's mode, not a task's.
    assert snapshot_for_persona(h.core, h.p.review, "review").mode == "review"


def test_api_refuses_queue_of_a_guarded_task_and_close_during_publication(h):
    app = FastAPI()
    app.include_router(api_router(h.manager), prefix="/api")
    client = TestClient(app)
    task = h.core.create_task("t", "app", mode="deliver")
    set_deliver(h.core, task.id)
    h.guard.owned.add(task.id)
    r = client.post(f"/api/tasks/{task.id}/queue", headers=H)
    assert r.status_code == 409 and "delivery workflow" in r.json()["detail"]
    assert h.core.get_task(task.id).status == "draft"
    h.guard.refuse_close = True
    r = client.post(
        f"/api/tasks/{task.id}/close", headers=H, json={"status": "cancelled"}
    )
    assert r.status_code == 409 and "publication" in r.json()["detail"]
    assert h.core.get_task(task.id).status == "draft"
