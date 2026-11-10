"""M4b Task 10: the stack-review recipe on M4's engine (`StackKind`), its
review steps (`StackSteps`), the agent-config gate, finish, freshness and
recovery, over `stack_world` (M4's world: real Core, RunManager,
DeliveryEngine, a real repo behind a bare "GitHub" remote holding a three-PR
stack with refs/pull heads, the fake gh in read-only mode, FakeRuntime).

Failure modes, written down before the code (plan Task 10, the drift audit
and the controller rulings S7, notices, Telegram gate, launch_for/read):
(1) `decide` takes the wrong row of its table: a review that is not
    finished finishes, a finished one waits, a gate starts a run, a stopped
    run is not a failure, a malformed step input raises out of `advance`;
(2) a review step runs at the wrong SHA, in the task's own worktree, with a
    persona of the other slot, in a writable mode, or a checkout is shared
    between PRs; the combined reviewer gets no combined file list;
(3) an accepted verdict is recorded without its findings or next step (or
    the other way round): a crash inside the findings write leaves a half
    write instead of nothing;
(4) a bad verdict is accepted, or its failure question offers "take over
    manually"; a retry makes a new checkout;
(5) the gate starts a reviewer before the operator allows, raises twice,
    or its cancel leaves the task open; (S7) a review step that skipped the
    gate (hand inserted, retried) starts a reviewer anyway;
(6) finish: freshness reads "current" when GitHub moved or failed, the
    task stays open, a checkout survives, a branch or snapshot ref is
    touched, the notice is not a recorded message row (or sent twice, or
    carries PR-author text);
(7) recovery: a completed review whose task is still open stays open; a
    notice Telegram already stamped is sent again;
(8) `refresh`: a gh call inside the cache window or for a running review,
    a forced check closer than 10 s, stale flipping back to current;
(9) a stack step waiting for capacity names no runtime (queued_runtime);
(10) a Codex persona for `pr` is swapped for Claude, or its prompt offers
    `ask_orchestrator` (ruling S4);
(11) Telegram: the stack gate goes out without Allow/Cancel buttons, its
    head or failures read "delivery", or its text carries PR titles;
(12) anything is written to GitHub (`forbidden` gh calls, a push).
"""

import json
import subprocess
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from switchboard.channels import render
from switchboard.core import capacity
from switchboard.workflow import records
from switchboard.workflow.engine import (
    Finish,
    RaiseFailure,
    RaiseGate,
    ReadOutput,
    StartAgentStep,
    StepRunEnded,
    Wait,
)
from switchboard.workflow.prompting import ROUTINE_OFF
from switchboard.workflow.records import OPEN_STATES
from switchboard.workflow.stack import freshness
from switchboard.workflow.stack import kind as stack_kind
from switchboard.workflow.stack import records as srec
from switchboard.workflow.stack import transitions as stx
from tests import workflow_fixtures

world = workflow_fixtures.world
stack_world = workflow_fixtures.stack_world


def rev_parse(path: Path, rev: str = "HEAD") -> str:
    return subprocess.run(
        ["git", "-C", str(path), "rev-parse", rev],
        capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip


def bare_refs(sw) -> str:
    return subprocess.run(
        ["git", "--git-dir", str(sw.w.bare), "for-each-ref"],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip


def local_refs(sw, prefix: str) -> str:
    return subprocess.run(
        ["git", "-C", str(sw.w.repo.path), "for-each-ref", prefix],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip


async def allow_gate(sw, a) -> str:
    """Advance to the gate, allow it; returns the first review_pr step id."""
    await sw.w.advance(a.wf_id)
    q = sw.w.question(a.wf_id)
    assert q is not None and q.body["gate"] == "stack_config"
    await sw.w.answer(q.id, {"action": "allow"})
    s = sw.w.open_step(a.wf_id)
    assert s is not None and s.kind == "review_pr"
    return s.id


def pr_packet(sw, number: int, **over) -> dict:
    return {
        "id": "p1",
        "scope": "pr",
        "pr_number": number,
        "prs": [],
        "commit": sw.head(number),
        "severity": "Critical",
        "file": "lock.py",
        "line_start": 1,
        "line_end": 2,
        "evidence": "LOCK is never released",
        "acceptance_criterion": "LOCK is released",
        "required_correction": "release it",
        "required_tests": ["unlock test"],
        "summary_plain": "The lock leaks.",
        **over,
    }


def stack_packet(**over) -> dict:
    return {
        "id": "p1",
        "scope": "stack",
        "pr_number": None,
        "prs": [11, 13],
        "commit": None,
        "severity": "Important",
        "file": "api.py",
        "line_start": 1,
        "line_end": 2,
        "evidence": "c.py never calls api()",
        "acceptance_criterion": "c uses api",
        "required_correction": "call api()",
        "required_tests": ["c calls api"],
        "summary_plain": "Layers do not meet.",
        **over,
    }


async def run_all(sw, a, *, first: str | None = None, packets=None) -> list[str]:
    """Review every step in turn (approved unless `packets[step_kind+pos]`)."""
    packets = packets or {}
    ids = []
    step_id = first
    if step_id is None:
        await sw.w.advance(a.wf_id)
        step_id = sw.w.open_step(a.wf_id).id
    while step_id is not None:
        s = sw.w.step(step_id)
        key = f"pr{s.input['pr_number']}" if s.kind == "review_pr" else "stack"
        await sw.review(step_id, packets=packets.get(key))
        ids.append(step_id)
        nxt = sw.w.open_step(a.wf_id)
        step_id = nxt.id if nxt is not None else None
    return ids


# --- (1) decide, as a pure table ------------------------------------------------


def view_of(sw, a):
    return sw.w.view(a.wf_id)


def with_steps(view, *steps, run=None, wf_status="active", question=None):
    wf = replace(view.workflow, status=wf_status)
    open_ = next((s for s in steps if s.state in OPEN_STATES), None)
    return replace(
        view,
        workflow=wf,
        steps=tuple(steps),
        open_step=open_,
        last_step=steps[-1] if steps else None,
        run=run,
        question=question,
    )


def step_like(view, kind, state, **inp):
    base = view.steps[0]
    return replace(base, kind=kind, state=state, input={**base.input, **inp})


async def test_decide_table(stack_world):
    sw = stack_world
    a = sw.admit(first_step="review_pr")
    v = view_of(sw, a)
    kind = sw.kind
    s = v.steps[0]
    assert kind.decide(v) == StartAgentStep(s.id)
    assert kind.decide(with_steps(v, s, wf_status="draft")) == Wait("not admitted")
    assert kind.decide(with_steps(v, s, wf_status="completed")) == Wait("completed")
    assert kind.decide(with_steps(v, s, question=object())) == Wait(
        "waiting for the operator"
    )
    assert kind.decide(with_steps(v, s, wf_status="waiting_operator")) == Wait(
        "waiting for the operator"
    )
    # no open step
    failed = replace(s, state="failed")
    assert kind.decide(with_steps(v, failed)) == RaiseFailure(s.id)
    done = lambda **i: step_like(v, "review_pr", "succeeded", **i)  # noqa: E731
    assert kind.decide(with_steps(v, done(position=3, count=3))) == Wait("no open step")
    combined = step_like(v, "review_combined", "succeeded", count=3)
    assert kind.decide(with_steps(v, combined)) == Finish("completed")
    assert kind.decide(with_steps(v, done(position=1, count=1))) == Finish("completed")
    assert kind.decide(with_steps(v, done(position=2, count=3))) == Wait("no open step")
    bad = step_like(v, "review_pr", "succeeded", position="x", count=3)
    assert kind.decide(with_steps(v, bad)).__class__ is Wait  # never raises
    assert kind.decide(with_steps(v)) == Wait("no open step")
    # the open step
    gate = step_like(v, "stack_gate", "pending")
    assert kind.decide(with_steps(v, gate)) == RaiseGate(gate.id)
    wc = replace(s, state="waiting_capacity")
    assert kind.decide(with_steps(v, wc)) == Wait("capacity")
    running = replace(s, state="running")
    assert kind.decide(with_steps(v, running)) == StartAgentStep(s.id)
    fake_run = workflow_fixtures.Run(
        id="r_1", task_id=a.task_id, runtime="claude", role="review_stack",
        account="claude-a", worktree=None, branch=None, session_id=None,
        status="running", last_activity_at="", created_at="",
    )  # fmt: skip
    for status, want in (
        ("idle", ReadOutput(s.id)),
        ("done", ReadOutput(s.id)),
        ("stopped", StepRunEnded(s.id, "stopped")),
        ("failed", Wait("the run's failure question")),
        ("running", Wait("reviewer working")),
        ("starting", Wait("reviewer working")),
        ("waiting", Wait("reviewer working")),
    ):
        r = replace(fake_run, status=status)
        assert kind.decide(with_steps(v, running, run=r)) == want, status
    other = step_like(v, "plan", "pending")
    assert isinstance(kind.decide(with_steps(v, other)), Wait)


# --- (2) the full recipe ----------------------------------------------------------


async def test_full_recipe_runs_each_review_in_its_own_checkout(stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit()
    first = await allow_gate(sw, a)
    await w.advance(a.wf_id)
    seen = []
    step_id = first
    while step_id is not None:
        s = w.step(step_id)
        run = w.run_of(step_id)
        assert run is not None and run.role == "review_stack"
        assert json.loads(run.persona_json)["capability"] == "read_only"
        ws = records.get_workspace(w.core, s.workspace_id)
        if s.kind == "review_pr":
            n = s.input["pr_number"]
            assert ws.kind == "review_pr" and ws.path.endswith(f"{a.task_id}.pr{n}")
            assert rev_parse(Path(ws.path)) == sw.head(n)
        else:
            assert ws.kind == "review_stack" and ws.path.endswith(f"{a.task_id}.stack")
            assert rev_parse(Path(ws.path)) == sw.head(13)
            prompt = w.agent.prompt(step_id)
            for f in ("api.py", "lock.py", "c.py", ".claude/settings.json"):
                assert f in prompt  # the combined file list, base..top
        assert run.worktree is not None and Path(run.worktree) == Path(ws.path)
        prompt = w.agent.prompt(step_id)
        assert ROUTINE_OFF in prompt and "ask_orchestrator" not in prompt
        seen.append((s.kind, s.input.get("pr_number")))
        await sw.review(step_id)
        nxt = w.open_step(a.wf_id)
        step_id = nxt.id if nxt is not None else None
    assert seen == [
        ("review_pr", 11), ("review_pr", 12), ("review_pr", 13),
        ("review_combined", None),
    ]  # fmt: skip
    assert w.core.get_task(a.task_id).worktree is None
    assert records.get_workflow(w.core, a.wf_id).status == "completed"
    assert sw.gh_calls() and not w.gh_state().get("forbidden")


async def test_a_single_pr_finishes_after_its_review(stack_world):
    sw = stack_world
    a = sw.admit(prs=(11,))
    ids = await run_all(sw, a)
    assert [sw.w.step(i).kind for i in ids] == ["review_pr"]
    assert records.get_workflow(sw.core, a.wf_id).status == "completed"


# --- (3) acceptance is one transaction ----------------------------------------------


async def test_a_crash_inside_the_findings_write_leaves_nothing(
    stack_world, monkeypatch
):
    sw = stack_world
    w = sw.w
    a = sw.admit(prs=(11, 12), first_step="review_pr")
    await w.advance(a.wf_id)
    s1 = a.first_step_id
    w.agent.write_verdict(
        s1, sw.verdict(s1, packets=[pr_packet(sw, 11, file="api.py")])
    )
    run = w.run_of(s1)
    real = stx.record_findings_tx

    def boom(*args, **kw):
        real(*args, **kw)
        raise RuntimeError("crash")

    # 035 (roadmap 019): `turn_finished` sends `run_idle`, whose kick would
    # `advance` and read the same verdict while `boom` is in place (the
    # engine then fails the step: 9 failures in 15 runs under load). Hold it.
    with w.hold_kicks() as held:
        await w.manager.turn_finished(run.id, "done")
        assert held == [a.wf_id]
        monkeypatch.setattr(stx, "record_findings_tx", boom)
        kind = sw.kind
        with pytest.raises(RuntimeError, match="crash"):
            await kind.steps.read(w.view(a.wf_id), w.step(s1))
        count = w.core.conn.execute
        assert count("SELECT COUNT(*) FROM stack_findings").fetchone()[0] == 0
        assert (
            count(
                "SELECT COUNT(*) FROM step_outputs WHERE step_id = ? AND status ="
                " 'accepted'",
                (s1,),
            ).fetchone()[0]
            == 0
        )
        assert w.step(s1).state in OPEN_STATES and len(w.steps(a.wf_id)) == 1
        monkeypatch.setattr(stx, "record_findings_tx", real)
    await w.settle()  # the held kick re-reads the same file
    await w.advance(a.wf_id)  # re-reads the same file
    assert w.step(s1).state == "succeeded"
    found = srec.findings_of(w.core, a.snapshot_id)
    assert [(f.pr_number, f.file, f.reviewed_sha) for f in found] == [
        (11, "api.py", sw.head(11))
    ]
    assert w.open_step(a.wf_id).kind == "review_pr"


# --- (4) bad verdicts --------------------------------------------------------------


async def test_a_bad_verdict_gets_follow_ups_then_retry_or_cancel(stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit(prs=(11, 12), first_step="review_pr")
    await w.advance(a.wf_id)
    s1 = a.first_step_id
    ws1 = w.step(s1).workspace_id
    bad = sw.verdict(s1, pr_number=12)  # another PR's binding
    retries = w.config.settings.delivery.output_retries
    for _ in range(retries):
        await sw.review(s1, bad)
        assert w.question(a.wf_id) is None
        assert "pr_number" in w.agent.prompt(s1)  # the follow-up names it
    await sw.review(s1, bad)
    q = w.question(a.wf_id)
    assert q is not None and q.kind == "failure"
    assert q.body["actions"] == ["retry_step", "cancel"]
    assert set(q.body["plan"]) == {"retry_step"}
    await w.answer(q.id, {"action": "retry_step"})
    s = w.open_step(a.wf_id)
    assert s.kind == "review_pr" and s.input["position"] == 1 and s.id != s1
    assert s.workspace_id == ws1  # the same checkout
    await sw.review(s.id)
    assert w.open_step(a.wf_id).input["position"] == 2


async def test_a_finding_at_the_wrong_place_is_rejected(stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit(prs=(11, 12), first_step="review_pr")
    await w.advance(a.wf_id)
    s1 = a.first_step_id
    # lock.py does not exist at #11's head (it is #12's file)
    await sw.review(s1, packets=[pr_packet(sw, 11)])
    out = w.core.conn.execute(
        "SELECT status, problems_json FROM step_outputs WHERE step_id = ?", (s1,)
    ).fetchall()
    assert [r[0] for r in out] == ["rejected"]
    assert "lock.py" in out[0][1] and "does not exist" in out[0][1]


# --- (5) the gate --------------------------------------------------------------------


async def test_the_gate_asks_once_and_allow_opens_the_first_review(stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit()
    gate = w.step(a.first_step_id)
    assert gate.kind == "stack_gate"
    await w.advance(a.wf_id)
    q = w.question(a.wf_id)
    assert q is not None and q.kind == "approval"
    assert q.body["gate"] == "stack_config"
    assert q.body["actions"] == ["allow", "cancel"]
    assert q.body["paths"] == ["#13 .claude/settings.json"]
    assert q.body["repo_slug"] == "octo/app" and q.body["prs"] == [11, 12, 13]
    assert "PR 1" not in json.dumps(q.body)  # no PR title anywhere
    assert w.run_of(gate.id) is None
    assert ("workflow_question", {"question_id": q.id}) in w.notified
    await w.advance(a.wf_id)
    n = w.core.conn.execute("SELECT COUNT(*) FROM workflow_questions").fetchone()[0]
    assert n == 1
    await w.answer(q.id, {"action": "allow"})
    s = w.open_step(a.wf_id)
    assert s.kind == "review_pr" and s.input["position"] == 1
    assert s.input["binding"]["pr_number"] == 11
    assert w.run_of(s.id) is not None  # the answer kicked the start


async def test_cancel_at_the_gate_cancels_and_closes(stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit()
    await w.advance(a.wf_id)
    q = w.question(a.wf_id)
    await w.answer(q.id, {"action": "cancel"})
    assert records.get_workflow(w.core, a.wf_id).status == "cancelled"
    assert w.core.get_task(a.task_id).status == "cancelled"
    assert w.core.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


async def test_s7_a_review_that_skipped_the_gate_never_starts(stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit(first_step="review_pr")  # agent config, but no gate
    await w.advance(a.wf_id)
    s = w.step(a.first_step_id)
    assert s.state == "failed" and w.run_of(s.id) is None
    q = w.question(a.wf_id)
    assert q.body["error_kind"] == "agent_config_not_allowed"
    assert q.body["actions"] == ["cancel"]
    assert ".claude" not in q.body["detail"]  # Switchboard words only
    assert "PR #13" in q.body["detail"]


async def test_s7_an_allowed_gate_lets_retries_start(stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit()
    s1 = await allow_gate(sw, a)
    run = w.run_of(s1)
    await w.manager.stop(run.id)
    await w.settle()
    q = w.question(a.wf_id)
    assert q.body["error_kind"] == "run_stopped"
    assert q.body["actions"] == ["retry_step", "cancel"]
    await w.answer(q.id, {"action": "retry_step"})
    s = w.open_step(a.wf_id)
    assert w.run_of(s.id) is not None and s.state == "running"


# --- (6) finish ---------------------------------------------------------------


async def test_finish_current_closes_releases_and_notifies_once(stack_world):
    sw = stack_world
    w = sw.w
    before_bare = bare_refs(sw)
    a = sw.admit()
    snap_refs = local_refs(sw, "refs/switchboard/stack/")
    first = await allow_gate(sw, a)
    await w.advance(a.wf_id)
    await run_all(
        sw, a, first=first,
        packets={"pr12": [pr_packet(sw, 12)], "stack": [stack_packet()]},
    )  # fmt: skip
    wf = records.get_workflow(w.core, a.wf_id)
    assert wf.status == "completed"
    assert w.core.get_task(a.task_id).status == "done"
    snap = srec.get_snapshot(w.core, a.snapshot_id)
    assert snap.freshness == "current" and snap.changes == ()
    live = records.live_workspaces(w.core, a.task_id)
    assert live == []
    rows = w.core.conn.execute(
        "SELECT path, released_at FROM workspaces WHERE task_id = ?", (a.task_id,)
    ).fetchall()
    assert len(rows) == 4 and all(r[1] for r in rows)
    assert not any(Path(r[0]).exists() for r in rows)
    assert bare_refs(sw) == before_bare
    assert local_refs(sw, "refs/switchboard/stack/") == snap_refs
    assert len(w.notices) == 1
    msg = w.core.get_message(w.notices[0])
    assert msg.direction == "core_to_user" and msg.channel == "telegram"
    assert msg.text.startswith("Stack review ready: octo/app #11, #12, #13")
    assert "1 critical, 1 important, 1 cross-stack" in msg.text
    assert f"/app/stack-reviews/{a.review_id}" in msg.text
    assert "PR 1" not in msg.text and "Body of" not in msg.text
    assert not w.gh_state().get("forbidden")
    await w.advance(a.wf_id)
    assert len(w.notices) == 1


async def test_finish_stale_when_a_head_moved_during_the_review(stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit(prs=(11, 12), first_step="review_pr")
    await w.advance(a.wf_id)
    was = sw.head(12)
    now = sw.move(12)
    await run_all(sw, a, first=a.first_step_id)
    snap = srec.get_snapshot(w.core, a.snapshot_id)
    assert snap.freshness == "stale"
    assert {"pr": 12, "field": "head", "was": was, "now": now} in snap.changes
    assert records.get_workflow(w.core, a.wf_id).status == "completed"
    text = w.core.get_message(w.notices[-1]).text
    assert "#12" in text and "stale" in text


async def test_finish_unknown_when_github_fails(stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit(prs=(11,))
    await w.advance(a.wf_id)
    w.set_gh(fail={"view": "error"})
    await run_all(sw, a, first=a.first_step_id)
    snap = srec.get_snapshot(w.core, a.snapshot_id)
    assert snap.freshness == "unknown"
    assert "ghp_" not in json.dumps(snap.changes)  # no gh stderr kept
    assert records.get_workflow(w.core, a.wf_id).status == "completed"
    assert w.core.get_task(a.task_id).status == "done"


# --- (7) recovery -------------------------------------------------------------------


async def test_recovery_closes_and_notifies_a_completed_review_once(
    stack_world, monkeypatch
):
    sw = stack_world
    w = sw.w
    a = sw.admit(prs=(11,))
    kind = sw.kind

    async def crash(wf_id):  # the daemon died after the finish transaction
        return None

    monkeypatch.setattr(kind, "_close_and_notify", crash)
    await run_all(sw, a)
    assert records.get_workflow(w.core, a.wf_id).status == "completed"
    assert w.core.get_task(a.task_id).status != "done" and w.notices == []
    monkeypatch.undo()
    w.engine.recover()
    await w.settle()
    assert w.core.get_task(a.task_id).status == "done"
    assert records.live_workspaces(w.core, a.task_id) == []
    assert len(w.notices) == 1
    # Telegram stamps it; a later daemon start does not send it again.
    w.core.set_message_external_id(w.notices[0], "tg-1")
    kind._posted.clear()
    w.engine.recover()
    await w.settle()
    assert len(w.notices) == 1


async def test_recovery_resends_an_unstamped_notice(stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit(prs=(11,))
    await run_all(sw, a)
    assert len(w.notices) == 1
    sw.kind._posted.clear()  # a new daemon process
    w.engine.recover()
    await w.settle()
    assert w.notices == [w.notices[0]] * 2


# --- (8) refresh ----------------------------------------------------------------------


async def test_refresh_caches_spaces_and_keeps_stale(stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit(prs=(11, 12), first_step="review_pr")
    await w.advance(a.wf_id)
    calls = lambda: len(sw.gh_calls("pr", "view"))  # noqa: E731
    n0 = calls()
    await freshness.refresh(w.engine, a.snapshot_id)  # running: never checked
    assert calls() == n0
    await run_all(sw, a, first=a.first_step_id)
    n1 = calls()
    await freshness.refresh(w.engine, a.snapshot_id)
    assert calls() == n1  # within 60 s of the finish check
    w.clock.tick(61)
    await freshness.refresh(w.engine, a.snapshot_id)
    assert calls() == n1 + 2  # one per PR
    w.clock.tick(5)
    await freshness.refresh(w.engine, a.snapshot_id, force=True)
    assert calls() == n1 + 2  # a forced check within 10 s does nothing
    w.clock.tick(6)
    moved_from = sw.head(11)
    sw.move(11)
    snap = await freshness.refresh(w.engine, a.snapshot_id, force=True)
    assert snap.freshness == "stale" and calls() == n1 + 4
    # moved back: still stale
    from tests import stack_fixtures

    sw.stack.branch("stack-a", moved_from)
    sw.stack.push()
    stack_fixtures.git("push", "-q", "-f", str(w.bare),
                       f"{moved_from}:refs/pull/11/head", cwd=w.src)  # fmt: skip
    w.clock.tick(61)
    snap = await freshness.refresh(w.engine, a.snapshot_id)
    assert snap.freshness == "stale"
    assert any(c["pr"] == 11 for c in snap.changes)


# --- (9) / (10) personas and capacity ------------------------------------------


async def test_queued_runtime_is_the_stack_personas(stack_world):
    sw = stack_world
    w = sw.w
    codex = w.persona(
        "Codex Stack", role="review_stack", runtime="codex", capability="read_only"
    )
    capacity.set_cooldown(w.core, "codex-a", w.clock.now + timedelta(hours=1))
    a = sw.admit(prs=(11, 12), first_step="review_pr",
                 personas={"pr": sw.reviewer, "stack": codex})  # fmt: skip
    await w.advance(a.wf_id)
    await sw.review(a.first_step_id)
    await sw.review(w.open_step(a.wf_id).id)
    s = w.open_step(a.wf_id)
    assert s.kind == "review_combined" and s.state == "waiting_capacity"
    task = w.core.get_task(a.task_id)
    assert w.engine.queued_runtime(task) == "codex"
    assert "Whole-stack review waiting for a codex account" in w.engine.waiting_reason(
        a.wf_id
    )


async def test_a_codex_pr_persona_reviews_on_codex(stack_world):
    sw = stack_world
    w = sw.w
    codex = w.persona(
        "Codex Stack", role="review_stack", runtime="codex", capability="read_only"
    )
    a = sw.admit(prs=(11, 12), first_step="review_pr",
                 personas={"pr": codex, "stack": sw.reviewer})  # fmt: skip
    await w.advance(a.wf_id)
    r1 = w.run_of(a.first_step_id)
    assert r1.runtime == "codex"
    prompt = w.agent.prompt(a.first_step_id)
    assert ROUTINE_OFF in prompt and "ask_orchestrator" not in prompt
    await sw.review(a.first_step_id)
    s2 = w.open_step(a.wf_id)
    assert w.run_of(s2.id).runtime == "codex"
    await sw.review(s2.id)
    assert w.run_of(w.open_step(a.wf_id).id).runtime == "claude"


# --- (11) Telegram ------------------------------------------------------------------


async def test_telegram_renders_the_stack_gate_with_buttons(stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit()
    await w.advance(a.wf_id)
    q = w.question(a.wf_id)
    task = w.core.get_task(a.task_id)
    out = render.render_workflow_question(q, task, "https://sb.test")
    assert out.text.startswith("🧭 Stack review of 3 PRs on octo/app")
    assert "delivery" not in out.text.split("\n\n")[0]
    assert "#13 .claude/settings.json" in out.text
    labels = [b["text"] for row in out.buttons for b in row]
    # M4b final fix 6 (deliberate): a stack review's cancel reads as one.
    assert labels == ["Allow these changes", "Cancel review"]
    answer, label = render.callback_to_answer(q, "0")
    assert answer == {"action": "allow"} and label == "Allow these changes"
    assert render.callback_to_answer(q, "1")[0] == {"action": "cancel"}


async def test_telegram_renders_a_stack_failure_as_a_stack_review(stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit(first_step="review_pr")
    await w.advance(a.wf_id)  # S7 failure
    q = w.question(a.wf_id)
    task = w.core.get_task(a.task_id)
    out = render.render_workflow_question(q, task, "https://sb.test")
    assert "Stack review stopped (agent_config_not_allowed)" in out.text
    assert "Delivery" not in out.text
    # M4b final fix 6 and 14 (deliberate): "Cancel review", and the S7
    # failure's heading is the stack form, not the task title's.
    assert [b["text"] for row in out.buttons for b in row] == ["Cancel review"]
    assert out.text.startswith("🧭 Stack review of 3 PRs on octo/app\n")


# --- notice text ---------------------------------------------------------------------


async def test_notice_text_counts_without_findings(stack_world):
    sw = stack_world
    a = sw.admit(prs=(11,))
    await run_all(sw, a)
    text = sw.w.core.get_message(sw.w.notices[0]).text
    assert text.startswith("Stack review ready: octo/app #11 — no blocking findings.")
    assert stack_kind.notice_text  # the module's notice builder


# --- M4b final fixes M3, M4 (Telegram) ------------------------------------------
# Failure modes, written first: a path in the gate list carries a bidi
# override or a terminal escape that makes it read as another path (M3);
# a failure for invalid_output relays reviewer-written text (a file name,
# a packet id, a step id the reviewer echoed) to the operator's phone (M4);
# the count or the kinds of problems are lost; delivery failures change.


def test_telegram_gate_paths_drop_control_and_bidi(stack_world):
    from switchboard import stack_cli
    from switchboard.core.models import Question

    sw = stack_world
    task = sw.w.core.create_task(
        "Stack review: octo/app #11", "app", mode="review_stack",
        workflow="review_stack",
    )  # fmt: skip
    evil = "#11 .claude/‮gnp.sh\x1b[31m⁦x⁩‏\x07"
    q = Question(
        id="q_1", run_id=None, kind="approval",
        body={"gate": "stack_config", "repo_slug": "octo/app", "prs": [11],
              "paths": [evil], "actions": ["allow", "cancel"]},
        status="pending", answer=None, answered_by=None, answered_via=None,
        answered_at=None, created_at="n", workflow_id="wf_1", step_id="st_1",
    )  # fmt: skip
    out = render.render_workflow_question(q, task, "https://sb.test")
    assert "• #11 .claude/gnp.sh[31mx" in out.text
    assert not stack_cli._CONTROL.search(out.text.replace("\n", ""))


async def test_telegram_invalid_output_shows_count_and_kinds_only(stack_world):
    sw = stack_world
    w = sw.w
    a = sw.admit(prs=(11, 12), first_step="review_pr")
    await w.advance(a.wf_id)
    s1 = a.first_step_id
    secret = "SECRET-reviewer-text <b>x</b>"
    bad = sw.verdict(
        s1,
        packets=[pr_packet(sw, 11, file=f"{secret}.py", id="p-evil")],
        pr_number=12,  # also a binding problem... which stops at the binding
    )
    bad2 = sw.verdict(s1, packets=[pr_packet(sw, 11, file=f"{secret}.py")])
    for _ in range(w.config.settings.delivery.output_retries):
        await sw.review(s1, bad)
    await sw.review(s1, bad2)
    q = w.question(a.wf_id)
    assert q is not None and q.body["error_kind"] == "invalid_output"
    assert secret in q.body["detail"]  # the dashboard still has it all
    assert q.body["problem_count"] == 1
    assert q.body["problem_kinds"] == {"location": 1}
    task = w.core.get_task(a.task_id)
    out = render.render_workflow_question(q, task, "https://sb.test")
    assert "SECRET" not in out.text and "p-evil" not in out.text
    assert "1 problem (location 1)" in out.text
    assert [b["text"] for row in out.buttons for b in row] == [
        "Retry this step", "Cancel review",
    ]  # fmt: skip
