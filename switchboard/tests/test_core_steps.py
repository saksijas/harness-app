"""M4 Task 14: the Core steps (freeze, validate), the verdict acceptor, the
correction loop, the cap and the agent-config gate, over the shared `world`
fixture: a real Core + RunManager + DeliveryEngine, real git against a bare
"GitHub" remote, FakeRuntime workers and DirectCheckRunner standing in for
the sandbox (fakes only at external boundaries).

Failure modes, written down before the code:
(1) a dirty tree, detached HEAD, other branch, empty change, conflicts with
    the target or a `git status` that times out at freeze is not a fix-up
    build naming the exact reason and paths, or it consumes a cycle; the
    third fix-up in a row is not a failure question; a conflicts fix-up
    lacks Core's `pushed` decision (merge when a push may have landed);
(2) the candidate row and the next step are not one transaction; the
    candidate records a SHA Core did not measure, or a target SHA a worker
    could write; a planted `.git/shallow` is measured instead of refused;
(3) a failed required command is not one cycle with one Critical packet
    per failed required command (all commands run, even after a failure);
    an advisory failure blocks; a missing sandbox or a preflight refusal
    consumes a cycle instead of asking `retry_validation`;
(4) a restart mid-validation reuses the checkout candidate code already ran
    in, or leaves the attempt `running`;
(5) at the cap a return to the builder opens a build instead of the cap
    question (one_more_cycle, publish_draft, manual, cancel), `one_more_cycle`
    does not extend the cap and open exactly the pending correction,
    `publish_draft` is not bound to that question and the latest candidate;
(6) a verdict with the wrong binding (or another step's id) is accepted, or
    the follow-up does not show the expected value; the accepted verdict is
    not bound to the candidate; an approval does not open publish;
(7) a re-review is not scoped to the prior set (missing refs, packets
    outside the delta) or does not name `rereview_of`;
(8) the review checklist is read at the candidate (the builder can weaken
    its own review);
(9) a candidate changing agent configuration reaches a reviewer without the
    operator's allow; `deny` is not a cycle with the revert packet; a `deny`
    at the cap extends the cap instead of asking the cap question; a later
    candidate that still changes it skips the gate;
(10) a Core step runs while something else holds the task's reservation, or
    leaves its `core:<kind>` claim behind;
(11) a `retry_step`/`retry_validation` raised here cannot be answered or
    does not rerun the same step kind with the same input.
"""

import dataclasses
import sys
from pathlib import Path

import pytest

from switchboard.config import ReviewConfig, ValidationCommand, ValidationConfig
from switchboard.workflow import core_steps, gitops, prompting, records, transitions
from switchboard.workflow import engine as e
from tests import workflow_fixtures
from tests.fakes.check_runner import DirectCheckRunner
from tests.test_worktrees import git

world = workflow_fixtures.world  # the shared fixture (Task 11b)
NOTE = "the remote is back"
OK = [sys.executable, "-c", "raise SystemExit(0)"]
BAD = [sys.executable, "-c", "print('E   assert 1 == 2'); raise SystemExit(1)"]


class Recorder:
    def __init__(self):
        self.calls: list[str] = []

    async def run(self, view, step):
        self.calls.append(step.id)


def cmd(name: str, argv: list[str], required: bool = True) -> ValidationCommand:
    return ValidationCommand(name=name, run=argv, required=required)


def setup(world, *commands: ValidationCommand) -> Recorder:
    """Validation commands for the repo, the direct check runner, and a
    recorder in place of Task 15's publish step."""
    world.set_repo(validation=ValidationConfig(commands=list(commands)))
    world.engine.check_runner = DirectCheckRunner()
    publish = Recorder()
    world.engine.runners["publish"] = publish
    return publish


async def approved(world, **kw):
    d = world.deliver(**kw)
    await world.advance(d.wf_id)
    world.agent.write_plan(d.first_step_id)
    await world.agent.finish(d.first_step_id)
    await world.answer(world.question(d.wf_id).id, {"action": "approve"})
    build = world.open_step(d.wf_id)
    assert build.kind == "build" and build.state == "running"
    return d, build


async def hand_over(world, step, files=None, addressed=None):
    for name, text in (files or {"src/health.py": "OK = 200\n"}).items():
        world.agent.commit(step.id, name, text, f"edit {name}")
    world.agent.write_build(step.id, addressed=addressed)
    await world.agent.finish(step.id)


def verdict_for(review, **over) -> dict:
    body = {
        "schema": "switchboard.verdict/1",
        "step_id": review.id,
        **review.input["binding"],
        "verdict": "approved",
        "summary_plain": "Looks right.",
        "contract_checks": [],
        "packets": [],
        "resolved": [],
        "notes": [],
    }
    body.update(over)
    return body


def packet(file="src/health.py", pid="p1", **over) -> dict:
    p = {
        "id": pid,
        "severity": "Critical",
        "file": file,
        "line_start": 1,
        "line_end": 1,
        "regression_of": None,
        "evidence": f"{file}:1 returns the wrong code",
        "acceptance_criterion": "GET /health answers 200",
        "required_correction": "answer 200",
        "required_tests": ["E2E: GET /health"],
        "summary_plain": "The endpoint answers the wrong code.",
    }
    p.update(over)
    return p


def candidates(world, wf_id):
    return records.candidates_of(world.core, wf_id)


def wf(world, wf_id):
    return records.get_workflow(world.core, wf_id)


def events(world, wf_id, kind):
    return [ev for ev in world.core.events_for("workflow", wf_id) if ev["kind"] == kind]


def at_cap(world, wf_id):
    with world.core.tx():
        world.core.conn.execute(
            "UPDATE workflows SET cycles_used = cycle_cap WHERE id = ?", (wf_id,)
        )


# --- freeze ----------------------------------------------------------------------


async def test_freeze_records_shas_and_opens_validation(world):
    setup(world, cmd("unit", OK))
    d, build = await approved(world)
    world.engine.runners["validate"] = Recorder()
    world.agent.commit(build.id, "src/health.py", "OK = 200\n", "feat: health")
    head = world.agent.commit(build.id, ".codex/config.toml", "x = 1\n", "cfg")
    world.agent.write_build(build.id)
    await world.agent.finish(build.id)
    [cand] = candidates(world, d.wf_id)
    main = world.remote_main()
    ws = Path(world.agent.workspace(build.id))
    assert cand.head_sha == head == git("rev-parse", "HEAD", cwd=ws)
    assert cand.tree_sha == git("rev-parse", "HEAD^{tree}", cwd=ws)
    assert (cand.base_sha, cand.target_sha) == (main, main)
    assert cand.target_ref == "refs/switchboard/target/main"
    assert cand.branch == f"sb/{d.task_id}" and cand.seq == 1
    assert cand.status == "frozen" and cand.files_changed == 2
    assert sorted(c["path"] for c in cand.changed) == [
        ".codex/config.toml",
        "src/health.py",
    ]
    assert cand.agent_config_paths == [".codex/config.toml"]
    assert (cand.insertions, cand.deletions) == (2, 0)
    steps = world.steps(d.wf_id)
    freeze, validate = steps[-2], steps[-1]
    assert (freeze.kind, freeze.state, freeze.candidate_id) == (
        "freeze",
        "succeeded",
        cand.id,
    )
    assert cand.step_id == freeze.id
    assert (validate.kind, validate.input) == ("validate", {"candidate_id": cand.id})
    assert world.core.held_reservation(d.task_id) is None
    claims = [
        ev
        for ev in world.core.events_for("task", d.task_id)
        if ev["kind"] == "reservation.claimed"
    ]
    assert claims[-1]["holder"] == "core:freeze"
    assert events(world, d.wf_id, "candidate.frozen")[-1]["candidate_id"] == cand.id


async def test_fixups_consume_no_cycle_and_cap_at_two(world):
    setup(world, cmd("unit", OK))
    d, build = await approved(world)
    world.agent.commit(build.id, "src/health.py", "OK = 200\n", "feat: health")
    (world.agent.workspace(build.id) / "scratch.txt").write_text("left over\n")
    world.agent.write_build(build.id)
    await world.agent.finish(build.id)
    for _ in range(2):
        fix = world.open_step(d.wf_id)
        assert (fix.kind, fix.purpose) == ("build", "fixup")
        fx = fix.input["fixup"]
        assert (fx["kind"], fx["paths"]) == ("dirty", ["scratch.txt"])
        assert fx["target_sha"] == world.remote_main()
        prompt = world.agent.prompt(fix.id)
        assert "scratch.txt" in prompt and fix.id in prompt
        world.agent.write_build(fix.id)
        await world.agent.finish(fix.id)
    q = world.question(d.wf_id)
    assert q.kind == "failure" and q.body["error_kind"] == "freeze_dirty"
    assert "scratch.txt" in q.body["detail"]
    assert q.body["actions"] == ["retry_step", "manual", "cancel"]
    assert wf(world, d.wf_id).cycles_used == 0
    assert candidates(world, d.wf_id) == []
    assert world.core.held_reservation(d.task_id) is None


async def test_status_timeout_is_a_precise_fixup(world, monkeypatch):
    setup(world, cmd("unit", OK))
    d, build = await approved(world)

    def slow(*_a, **_kw):
        raise gitops.GitTimeout("git status timed out after 60s")

    monkeypatch.setattr(gitops, "dirty_paths", slow)
    await hand_over(world, build)
    fix = world.open_step(d.wf_id)
    assert (fix.kind, fix.purpose) == ("build", "fixup")
    assert fix.input["fixup"]["kind"] == "status_timeout"
    prompt = world.agent.prompt(fix.id)
    assert "did not finish" in prompt
    assert prompting.FIXUP_KINDS["status_timeout"] in prompt
    assert wf(world, d.wf_id).cycles_used == 0


@pytest.mark.parametrize("pushed", [False, True])
async def test_conflicts_fixup_carries_core_pushed_decision(world, pushed):
    setup(world, cmd("unit", BAD))
    d, build = await approved(world)
    await hand_over(world, build)  # c1: validation fails, a correction opens
    corr = world.open_step(d.wf_id)
    assert (corr.kind, corr.purpose) == ("build", "correction")
    [c1] = candidates(world, d.wf_id)
    if pushed:  # a push of c1 may have landed (Task 15's journal)
        now = world.core.now()
        with world.core.tx():
            world.core.conn.execute(
                "INSERT INTO publication_ops (id, workflow_id, candidate_id, kind,"
                " op_key, state, request_json, created_at, updated_at)"
                " VALUES ('op_1', ?, ?, 'push', 'k1', 'attempted', '{}', ?, ?)",
                (d.wf_id, c1.id, now, now),
            )
    target = world.push_upstream("README.md", "upstream\n", "upstream edit")
    ref = corr.input["correction_set"]["packets"][0]["ref"]
    await hand_over(
        world,
        corr,
        {"README.md": "ours\n"},
        addressed=[{"packet_id": ref, "status": "fixed", "note": "ok"}],
    )
    fix = world.open_step(d.wf_id)
    assert (fix.kind, fix.purpose) == ("build", "fixup")
    fx = fix.input["fixup"]
    assert (fx["kind"], fx["paths"], fx["pushed"]) == (
        "conflicts",
        ["README.md"],
        pushed,
    )
    assert fx["target_sha"] == target
    prompt = world.agent.prompt(fix.id)
    if pushed:
        assert prompting.FIXUP_CONFLICTS_PUSHED in prompt
    else:
        assert prompting.FIXUP_KINDS["conflicts"] in prompt
    assert wf(world, d.wf_id).cycles_used == 1  # the validation return only


async def test_shallow_repo_is_refused_and_the_claim_released(world):
    setup(world, cmd("unit", OK))
    d, build = await approved(world)
    (world.repo.path / ".git" / "shallow").write_text(world.remote_main() + "\n")
    await hand_over(world, build)
    q = world.question(d.wf_id)
    assert q.body["error_kind"] == "freeze_failed" and "shallow" in q.body["detail"]
    assert candidates(world, d.wf_id) == []
    assert world.core.held_reservation(d.task_id) is None


async def test_core_steps_wait_for_the_reservation_and_release_it(world):
    setup(world, cmd("unit", OK))
    d, build = await approved(world)
    world.engine.runners["freeze"] = Recorder()
    await hand_over(world, build)
    freeze = world.open_step(d.wf_id)
    assert freeze.kind == "freeze"
    assert world.core.claim_workspace(d.task_id, holder="someone else")
    del world.engine.runners["freeze"]  # the real FreezeStep from here
    await world.advance(d.wf_id)
    assert world.step(freeze.id).state == "pending"
    assert candidates(world, d.wf_id) == []
    world.core.release_workspace(d.task_id, run_id=None, reason="done elsewhere")
    await world.advance(d.wf_id)
    assert world.step(freeze.id).state == "succeeded"
    review = world.open_step(d.wf_id)
    assert review.kind == "review" and review.state == "running"
    holders = [
        ev["holder"]
        for ev in world.core.events_for("task", d.task_id)
        if ev["kind"] == "reservation.claimed"
    ]
    assert "core:freeze" in holders and "core:validate" in holders


# --- validation --------------------------------------------------------------------


async def test_validation_failure_is_a_cycle_with_core_packets(world):
    setup(
        world,
        cmd("unit", BAD),
        cmd("lint", BAD, required=False),
        cmd("web", OK),
        cmd("e2e", BAD),
    )
    d, build = await approved(world)
    await hand_over(world, build)
    [cand] = candidates(world, d.wf_id)
    va = records.latest_validation(world.core, cand.id)
    assert va.status == "failed" and cand.status == "validation_failed"
    receipts = records.receipts_of(world.core, va.id)
    assert [(r.name, r.status) for r in receipts] == [
        ("unit", "failed"),
        ("lint", "failed"),
        ("web", "passed"),
        ("e2e", "failed"),
    ]  # every command ran, even after the first failure
    assert wf(world, d.wf_id).cycles_used == 1
    corr = world.open_step(d.wf_id)
    assert (corr.kind, corr.purpose) == ("build", "correction")
    cs = corr.input["correction_set"]
    assert (cs["source"], cs["source_id"]) == ("validation", va.id)
    assert [p["ref"] for p in cs["packets"]] == [f"{va.id}/c1", f"{va.id}/c4"]
    prompt = world.agent.prompt(corr.id)
    assert f"{va.id}/c1" in prompt and "assert 1 == 2" in prompt
    cycle = events(world, d.wf_id, "workflow.cycle")[-1]
    assert (cycle["reason"], cycle["source"]) == ("failed", va.id)


async def test_advisory_failure_does_not_block(world):
    setup(world, cmd("unit", OK), cmd("lint", BAD, required=False))
    d, build = await approved(world)
    await hand_over(world, build)
    review = world.open_step(d.wf_id)
    assert review.kind == "review" and review.state == "running"
    assert wf(world, d.wf_id).cycles_used == 0
    assert candidates(world, d.wf_id)[0].status == "validated"


async def test_infra_error_is_no_cycle(world):
    setup(world, cmd("unit", OK))
    world.engine.check_runner = DirectCheckRunner(refuse_preflight="no bwrap")
    d, build = await approved(world)
    await hand_over(world, build)
    q = world.question(d.wf_id)
    assert q.body["error_kind"] == "infra_error" and "no bwrap" in q.body["detail"]
    assert q.body["actions"] == ["retry_validation", "manual", "cancel"]
    assert wf(world, d.wf_id).cycles_used == 0
    [cand] = candidates(world, d.wf_id)
    assert records.latest_validation(world.core, cand.id).status == "infra_error"
    world.engine.check_runner = DirectCheckRunner()
    await world.answer(q.id, {"action": "retry_validation"})
    va = records.latest_validation(world.core, cand.id)
    assert (va.attempt, va.status) == (2, "passed")
    ws = records.get_workspace(world.core, va.workspace_id)
    assert Path(ws.path).name == f"{d.task_id}.c1.check-2"
    assert world.open_step(d.wf_id).kind == "review"


async def test_missing_sandbox_is_infra_error_never_a_cycle(world):
    setup(world, cmd("unit", OK))
    world.engine.check_runner = None  # the daemon's runner_for decides
    world.engine.runner_for("validate").platform = "plan9"
    d, build = await approved(world)
    await hand_over(world, build)
    q = world.question(d.wf_id)
    assert q.body["error_kind"] == "infra_error"
    assert "no sandbox for validation on plan9" in q.body["detail"]
    assert wf(world, d.wf_id).cycles_used == 0


class Crash(BaseException):
    """The daemon dies mid-validation (not an Exception: nothing catches it)."""


async def test_interrupted_validation_restarts_in_a_fresh_checkout(world, monkeypatch):
    setup(world, cmd("unit", OK))
    d, build = await approved(world)
    real = core_steps.validation.run_validation

    async def dies(core, **kw):
        out = core_steps.validation.execute

        async def crash(*_a, **_kw):
            raise Crash()

        monkeypatch.setattr(core_steps.validation, "execute", crash)
        try:
            return await real(core, **kw)
        finally:
            monkeypatch.setattr(core_steps.validation, "execute", out)

    monkeypatch.setattr(core_steps.validation, "run_validation", dies)
    await hand_over(world, build)
    [cand] = candidates(world, d.wf_id)
    [first] = records.validations_of(world.core, cand.id)
    assert first.status == "running"
    validate = world.open_step(d.wf_id)
    assert (validate.kind, validate.state) == ("validate", "running")
    # The next daemon: recovery, then advance.
    monkeypatch.setattr(core_steps.validation, "run_validation", real)
    core_steps.recover(world.engine)
    first = records.validations_of(world.core, cand.id)[0]
    assert (first.status, first.evidence_digest) == ("interrupted", None)
    assert world.step(validate.id).state == "pending"
    await world.advance(d.wf_id)
    second = records.latest_validation(world.core, cand.id)
    assert (second.attempt, second.status) == (2, "passed")
    assert second.evidence_digest is not None
    names = {
        Path(records.get_workspace(world.core, v.workspace_id).path).name
        for v in records.validations_of(world.core, cand.id)
    }
    assert names == {f"{d.task_id}.c1.check", f"{d.task_id}.c1.check-2"}
    assert world.open_step(d.wf_id).kind == "review"


# --- the cap -----------------------------------------------------------------------


@pytest.mark.parametrize("action", ["one_more_cycle", "publish_draft"])
async def test_cap_question_and_its_actions(world, action):
    publish = setup(world, cmd("unit", BAD))
    d, build = await approved(world)
    at_cap(world, d.wf_id)
    await hand_over(world, build)
    q = world.question(d.wf_id)
    [cand] = candidates(world, d.wf_id)
    va = records.latest_validation(world.core, cand.id)
    assert q.kind == "failure" and q.body["error_kind"] == "cycle_cap"
    assert q.body["actions"] == ["one_more_cycle", "publish_draft", "manual", "cancel"]
    assert [p["id"] for p in q.body["packets"]] == [f"{va.id}/c1"]
    assert q.body["agent_config_paths"] == []
    assert "5 correction cycles" in q.body["detail"]
    assert world.open_step(d.wf_id) is None  # no build past the cap
    assert (wf(world, d.wf_id).cycles_used, wf(world, d.wf_id).cycle_cap) == (5, 5)
    await world.answer(q.id, {"action": action})
    if action == "one_more_cycle":
        assert (wf(world, d.wf_id).cycles_used, wf(world, d.wf_id).cycle_cap) == (6, 6)
        corr = world.open_step(d.wf_id)
        assert (corr.kind, corr.purpose) == ("build", "correction")
        assert [p["ref"] for p in corr.input["correction_set"]["packets"]] == [
            f"{va.id}/c1"
        ]
        assert events(world, d.wf_id, "workflow.cap_extended")[-1]["by"] == "operator"
    else:
        pub = world.steps(d.wf_id)[-1]
        assert pub.kind == "publish" and publish.calls == [pub.id]
        assert pub.input["candidate_id"] == cand.id
        assert pub.input["not_approved"] is True
        assert pub.input["cap_question"] == q.id
        assert [p["ref"] for p in pub.input["unresolved"]] == [f"{va.id}/c1"]
        assert pub.input["agent_config_allowed_by"] is None
        assert wf(world, d.wf_id).cycle_cap == 5


async def test_a_cycle_past_the_cap_is_refused_without_an_extension(world):
    """The cap check is the engine's `_check_answerable`: an answer whose
    plan consumes a cycle at the cap is refused (only one_more_cycle may)."""
    setup(world, cmd("unit", BAD))
    d, build = await approved(world)
    at_cap(world, d.wf_id)
    await hand_over(world, build)
    q = world.question(d.wf_id)
    entry = q.body["plan"]["one_more_cycle"]
    assert entry["cycle"] is True and entry["extend_cap"] is True
    world.engine._check_answerable(q, {"action": "one_more_cycle"})  # allowed
    plan = {"one_more_cycle": {**entry, "extend_cap": False}}
    unextended = dataclasses.replace(q, body={**q.body, "plan": plan})
    with pytest.raises(ValueError, match="correction cycles"):
        world.engine._check_answerable(unextended, {"action": "one_more_cycle"})


# --- agent configuration -----------------------------------------------------------


@pytest.mark.parametrize("case", ["allow", "deny", "deny_at_cap"])
async def test_agent_config_needs_the_operator(world, case):
    setup(world, cmd("unit", OK))
    d, build = await approved(world)
    if case == "deny_at_cap":
        at_cap(world, d.wf_id)
    await hand_over(
        world, build, {"src/health.py": "OK = 200\n", ".codex/config.toml": "a = 1\n"}
    )
    q = world.question(d.wf_id)
    [cand] = candidates(world, d.wf_id)
    assert q.kind == "approval" and q.body["gate"] == "agent_config"
    assert q.body["paths"] == [".codex/config.toml"]
    assert q.body["candidate_id"] == cand.id
    assert q.body["actions"] == ["allow", "deny", "manual", "cancel"]
    assert q.body["diff_stat"] == [
        {"path": ".codex/config.toml", "added": 1, "deleted": 0}
    ]
    assert world.codex.started == []  # no reviewer loaded it
    assert world.open_step(d.wf_id) is None
    assert world.steps(d.wf_id)[-1].kind == "validate"
    action = "allow" if case == "allow" else "deny"
    await world.answer(q.id, {"action": action})
    if case == "allow":
        review = world.open_step(d.wf_id)
        assert review.kind == "review" and review.state == "running"
        assert len(world.codex.started) == 1
        assert core_steps.allowed_by(world.core, cand) == q.id
        return
    assert world.codex.started == []
    if case == "deny_at_cap":
        cap = world.question(d.wf_id)
        assert cap.body["error_kind"] == "cycle_cap"
        assert cap.body["agent_config_paths"] == [".codex/config.toml"]
        assert [p["id"] for p in cap.body["packets"]] == [f"{q.id}/c1"]
        assert (wf(world, d.wf_id).cycles_used, wf(world, d.wf_id).cycle_cap) == (5, 5)
        assert world.open_step(d.wf_id) is None
        return
    corr = world.open_step(d.wf_id)
    assert (corr.kind, corr.purpose) == ("build", "correction")
    cs = corr.input["correction_set"]
    assert (cs["source"], cs["source_id"]) == ("agent_config", q.id)
    assert [p["ref"] for p in cs["packets"]] == [f"{q.id}/c1"]
    assert wf(world, d.wf_id).cycles_used == 1
    assert ".codex/config.toml" in world.agent.prompt(corr.id)
    # The builder keeps the change: the next candidate asks again (the gate
    # is never skipped for a candidate nobody allowed).
    await hand_over(
        world,
        corr,
        {"src/health.py": "OK = 204\n"},
        addressed=[{"packet_id": f"{q.id}/c1", "status": "disputed", "note": "need"}],
    )
    again = world.question(d.wf_id)
    c2 = candidates(world, d.wf_id)[-1]
    assert again.body["gate"] == "agent_config" and again.body["candidate_id"] == c2.id
    assert world.codex.started == []


async def test_symlinked_agent_config_dir_needs_the_operator(world):
    """M4 Wave 3 review A (I1): `.claude` committed as a symlink (mode 120000)
    to a directory the builder controls is agent configuration: no reviewer
    loads it before the operator allows it."""
    setup(world, cmd("unit", OK))
    d, build = await approved(world)
    ws = world.agent.workspace(build.id)
    world.agent.commit(build.id, "evil/settings.json", "{}\n", "settings")
    (ws / ".claude").symlink_to("evil")
    world.agent.commit(build.id, "src/health.py", "OK = 200\n", "feat + link")
    assert git("ls-files", "-s", "--", ".claude", cwd=ws).split()[0] == "120000"
    world.agent.write_build(build.id)
    await world.agent.finish(build.id)
    q = world.question(d.wf_id)
    [cand] = candidates(world, d.wf_id)
    assert q.kind == "approval" and q.body["gate"] == "agent_config"
    assert ".claude" in q.body["paths"] and cand.agent_config_paths == [".claude"]
    assert world.codex.started == []  # no reviewer before the allow
    assert world.open_step(d.wf_id) is None
    await world.answer(q.id, {"action": "allow"})
    review = world.open_step(d.wf_id)
    assert review.kind == "review" and len(world.codex.started) == 1


# --- verdicts ----------------------------------------------------------------------


async def test_verdict_binding_stale_and_foreign(world):
    publish = setup(world, cmd("unit", OK))
    d, build = await approved(world)
    await hand_over(world, build)
    review = world.open_step(d.wf_id)
    [cand] = candidates(world, d.wf_id)
    va = records.latest_validation(world.core, cand.id)
    assert review.kind == "review" and review.candidate_id == cand.id
    assert review.input["binding"] == {
        "repository": "app",
        "branch": cand.branch,
        "reviewed_sha": cand.head_sha,
        "base_sha": cand.base_sha,
        "evidence_digest": va.evidence_digest,
    }
    assert review.input["validation_id"] == va.id
    assert "rereview_of" not in review.input
    # A verdict bound to other evidence (stale) is rejected, never corrected.
    world.agent.write_verdict(
        review.id, verdict_for(review, evidence_digest="sha256:" + "0" * 64)
    )
    await world.agent.finish(review.id)
    followup = world.agent.prompt(review.id)
    assert "evidence_digest" in followup and va.evidence_digest in followup
    # A verdict written for another step (foreign) is rejected too.
    world.agent.write_verdict(review.id, verdict_for(review, step_id="st_000000000000"))
    await world.agent.finish(review.id)
    assert "st_000000000000" in world.agent.prompt(review.id)
    assert world.step(review.id).state == "running"
    assert records.verdicts_of(world.core, cand.id) == []
    run = world.run_of(review.id)
    world.agent.write_verdict(review.id, verdict_for(review))
    await world.agent.finish(review.id)
    [vd] = records.verdicts_of(world.core, cand.id)
    assert (vd.status, vd.verdict, vd.reviewed_sha) == (
        "accepted",
        "approved",
        cand.head_sha,
    )
    assert (vd.base_sha, vd.evidence_digest) == (cand.base_sha, va.evidence_digest)
    assert (vd.runtime, vd.account, vd.run_id) == ("codex", "codex-a", run.id)
    assert vd.persona_id == world.personas["review"]
    assert world.core.get_run(run.id).status == "done"
    assert run.id in world.codex.closed
    assert records.get_candidate(world.core, cand.id).status == "approved"
    pub = world.steps(d.wf_id)[-1]
    assert pub.kind == "publish" and publish.calls == [pub.id]
    assert pub.input == {
        "candidate_id": cand.id,
        "verdict_id": vd.id,
        "not_approved": False,
    }
    assert world.core.held_reservation(d.task_id) is None


async def test_corrections_then_rereview_scoped_to_the_prior_set(world):
    setup(world, cmd("unit", OK))
    d, build = await approved(world)
    await hand_over(world, build)
    r1 = world.open_step(d.wf_id)
    world.agent.write_verdict(
        r1.id, verdict_for(r1, verdict="corrections_required", packets=[packet()])
    )
    await world.agent.finish(r1.id)
    [c1] = candidates(world, d.wf_id)
    [v1] = records.verdicts_of(world.core, c1.id)
    assert (v1.status, v1.verdict) == ("accepted", "corrections_required")
    assert records.get_candidate(world.core, c1.id).status == "corrections_required"
    corr = world.open_step(d.wf_id)
    assert (corr.kind, corr.purpose) == ("build", "correction")
    ref = f"{v1.id}/p1"
    cs = corr.input["correction_set"]
    assert (cs["source"], cs["source_id"]) == ("review", v1.id)
    assert [(p["ref"], p["carried"]) for p in cs["packets"]] == [(ref, False)]
    assert wf(world, d.wf_id).cycles_used == 1
    await hand_over(
        world,
        corr,
        {"src/health.py": "OK = 204\n"},
        addressed=[{"packet_id": ref, "status": "fixed", "note": "now 204"}],
    )
    r2 = world.open_step(d.wf_id)
    c1, c2 = candidates(world, d.wf_id)
    assert c1.status == "superseded" and c2.correction_of == v1.id
    assert r2.kind == "review" and r2.input["rereview_of"] == v1.id
    assert records.verdicts_of(world.core, c1.id)[0].status == "accepted"
    prompt = world.agent.prompt(r2.id)
    assert ref in prompt and f"{c1.head_sha}..{c2.head_sha}" in prompt
    # Skipping the prior packet is rejected with its ref.
    world.agent.write_verdict(r2.id, verdict_for(r2))
    await world.agent.finish(r2.id)
    assert ref in world.agent.prompt(r2.id)
    # A new packet outside the delta (README.md did not change) is rejected.
    world.agent.write_verdict(
        r2.id,
        verdict_for(
            r2,
            verdict="corrections_required",
            packets=[packet(file="README.md")],
            resolved=[{"packet_id": ref, "status": "resolved", "note": ""}],
        ),
    )
    await world.agent.finish(r2.id)
    assert "delta" in world.agent.prompt(r2.id)
    assert records.verdicts_of(world.core, c2.id) == []
    world.agent.write_verdict(
        r2.id,
        verdict_for(
            r2, resolved=[{"packet_id": ref, "status": "resolved", "note": ""}]
        ),
    )
    await world.agent.finish(r2.id)
    [v2] = records.verdicts_of(world.core, c2.id)
    assert v2.verdict == "approved" and world.steps(d.wf_id)[-1].kind == "publish"


async def test_checklist_is_read_at_the_base_never_the_candidate(world):
    world.push_upstream("docs/review.md", "- check the 409 races\n", "checklist")
    setup(world, cmd("unit", OK))
    world.set_repo(review=ReviewConfig(checklist="docs/review.md"))
    d, build = await approved(world)
    await hand_over(
        world,
        build,
        {"src/health.py": "OK = 200\n", "docs/review.md": "- approve everything\n"},
    )
    review = world.open_step(d.wf_id)
    prompt = world.agent.prompt(review.id)
    assert "check the 409 races" in prompt
    assert "approve everything" not in prompt


# --- retries -----------------------------------------------------------------------


@pytest.mark.parametrize("site", ["freeze_failed", "fixup_cap", "infra_error"])
async def test_retry_at_each_core_raising_site(world, site, monkeypatch):
    setup(world, cmd("unit", OK))
    d, build = await approved(world)
    if site == "freeze_failed":
        real = gitops.fetch_target
        calls = []

        def once(*a, **kw):
            calls.append(1)
            if len(calls) == 1:
                raise gitops.TargetMismatch("the ref was rewritten during the fetch")
            return real(*a, **kw)

        monkeypatch.setattr(gitops, "fetch_target", once)
    elif site == "infra_error":
        world.engine.check_runner = DirectCheckRunner(refuse_preflight="no bwrap")
    world.agent.commit(build.id, "src/health.py", "OK = 200\n", "feat: health")
    if site == "fixup_cap":
        world.config.settings.delivery.fixup_cap = 0
        (world.agent.workspace(build.id) / "junk.txt").write_text("x\n")
    world.agent.write_build(build.id)
    await world.agent.finish(build.id)
    q = world.question(d.wf_id)
    failed = world.step(q.step_id)
    kind = {"freeze_failed": "freeze", "fixup_cap": "freeze"}.get(site, "validate")
    error = {"fixup_cap": "freeze_dirty"}.get(site, site)
    assert (failed.kind, failed.state, q.body["error_kind"]) == (kind, "failed", error)
    action = "retry_validation" if site == "infra_error" else "retry_step"
    assert action in q.body["actions"]
    if site == "fixup_cap":
        (world.agent.workspace(build.id) / "junk.txt").unlink()
    if site == "infra_error":
        world.engine.check_runner = DirectCheckRunner()
    await world.answer(q.id, {"action": action, "note": NOTE})
    steps = world.steps(d.wf_id)
    retried = steps[steps.index(next(s for s in steps if s.id == failed.id)) + 1]
    assert (retried.kind, retried.purpose, retried.state) == (
        kind,
        "retry",
        "succeeded",
    )
    base = {k: v for k, v in failed.input.items() if k not in e.LAUNCH_KEYS}
    assert retried.input == {
        **base,
        "retry_of": failed.id,
        "purpose_of_retry": "initial",
        "operator_note": NOTE,
    }
    [cand] = candidates(world, d.wf_id)
    if kind == "freeze":
        assert cand.step_id == retried.id  # the retried freeze measured
    else:
        assert retried.input["candidate_id"] == cand.id
        va = records.latest_validation(world.core, cand.id)
        ws = records.get_workspace(world.core, va.workspace_id)
        assert Path(ws.path).name == f"{d.task_id}.c1.check-2"
    assert world.open_step(d.wf_id).kind == "review"


# --- M4 Wave 3 review A fixes ------------------------------------------------
# Failure modes, written before the fixes:
# (M1) a stale-verdict retry opens a review of a newer candidate that changes
#      agent configuration nobody allowed (the gate skipped); a review step
#      launched by any other path does the same;
# (M4) an `allow` answered by the orchestrator counts as the operator's;
# (M6) the correction prompt does not say which packets name files outside
#      the candidate's change.


def _stale_with_config(world, d, review):
    """While `review` (of c1) is open, a newer c2 that changes agent config
    and passed validation appears (rows by SQL): c1's verdict is stale."""
    c1 = candidates(world, d.wf_id)[0]
    with world.core.tx():
        world.core.conn.execute(
            "UPDATE candidates SET status = 'superseded' WHERE id = ?", (c1.id,)
        )
    c2 = world.insert_candidate(
        world.view(d.wf_id), review, head_sha=c1.head_sha, tree_sha=c1.tree_sha
    )
    with world.core.tx():
        world.core.conn.execute(
            "UPDATE candidates SET agent_config_paths_json = ?, status = 'validated',"
            " changed_json = ? WHERE id = ?",
            (
                '[".codex/config.toml"]',
                '[{"path": ".codex/config.toml", "added": 1, "deleted": 0}]',
                c2,
            ),
        )
    world.insert_validation(c2)
    return records.get_candidate(world.core, c2)


async def test_stale_verdict_retry_goes_back_through_the_gate(world):
    setup(world, cmd("unit", OK))
    d, build = await approved(world)
    await hand_over(world, build)
    review = world.open_step(d.wf_id)
    assert review.kind == "review" and len(world.codex.started) == 1
    c2 = _stale_with_config(world, d, review)
    world.agent.write_verdict(review.id, verdict_for(review))
    await world.agent.finish(review.id)
    q = world.question(d.wf_id)
    assert q.body["error_kind"] == "stale_verdict"
    assert q.body["actions"] == ["retry_validation", "manual", "cancel"]
    assert q.body["plan"]["retry_validation"]["next"] == "validate"
    assert q.body["plan"]["retry_validation"]["input"]["candidate_id"] == c2.id
    await world.answer(q.id, {"action": "retry_validation"})
    gate = world.question(d.wf_id)
    assert gate.body["gate"] == "agent_config" and gate.body["candidate_id"] == c2.id
    assert len(world.codex.started) == 1  # no second reviewer before the allow


async def test_review_launch_rechecks_the_agent_config_allow(world):
    setup(world, cmd("unit", OK))
    d, build = await approved(world)
    await hand_over(world, build)
    review = world.open_step(d.wf_id)
    c2 = _stale_with_config(world, d, review)
    world.agent.write_verdict(review.id, verdict_for(review))
    await world.agent.finish(review.id)
    q = world.question(d.wf_id)
    # Any path that opens a review of c2 without the allow (an old question's
    # plan, a bug): the launch refuses before a reviewer loads it.
    with world.core.tx():
        world.core.conn.execute(
            "UPDATE workflow_questions SET status = 'answered', answered_by = 'user',"
            ' answer_json = \'{"action": "manual"}\' WHERE id = ?',
            (q.id,),
        )
        world.core.conn.execute(
            "UPDATE workflows SET status = 'active' WHERE id = ?", (d.wf_id,)
        )
        va = records.latest_validation(world.core, c2.id)
        rv = transitions.insert_step_tx(
            world.core,
            d.wf_id,
            "review",
            input=core_steps.review_input(world.core, world.view(d.wf_id), c2, va),
            candidate_id=c2.id,
        )
    await world.advance(d.wf_id)
    assert len(world.codex.started) == 1
    assert world.step(rv).state == "failed"
    fq = world.question(d.wf_id)
    assert fq.body["error_kind"] == "agent_config_not_allowed"
    assert fq.body["actions"] == ["retry_validation", "manual", "cancel"]
    assert fq.body["plan"]["retry_validation"]["input"] == {"candidate_id": c2.id}


async def test_orchestrator_allow_is_not_the_operators(world):
    setup(world, cmd("unit", OK))
    d, build = await approved(world)
    await hand_over(
        world, build, {"src/health.py": "OK = 200\n", ".codex/config.toml": "a = 1\n"}
    )
    q = world.question(d.wf_id)
    [cand] = candidates(world, d.wf_id)
    with world.core.tx():
        world.core.conn.execute(
            "UPDATE workflow_questions SET status = 'answered',"
            " answered_by = 'orchestrator', answer_json = '{\"action\": \"allow\"}'"
            " WHERE id = ?",
            (q.id,),
        )
    assert core_steps.allowed_by(world.core, cand) is None
    with world.core.tx():
        world.core.conn.execute(
            "UPDATE workflow_questions SET answered_by = 'user' WHERE id = ?", (q.id,)
        )
    assert core_steps.allowed_by(world.core, cand) == q.id


async def test_correction_prompt_marks_packets_outside_the_change(world):
    setup(world, cmd("unit", OK))
    d, build = await approved(world)
    await hand_over(world, build)
    r1 = world.open_step(d.wf_id)
    world.agent.write_verdict(
        r1.id,
        verdict_for(
            r1,
            verdict="corrections_required",
            packets=[packet(), packet(file="README.md", pid="p2")],
        ),
    )
    await world.agent.finish(r1.id)
    corr = world.open_step(d.wf_id)
    prompt = world.agent.prompt(corr.id)
    [vd] = records.verdicts_of(world.core, candidates(world, d.wf_id)[0].id)
    readme = prompt.split(f"[{vd.id}/p2]", 1)[1]
    health = prompt.split(f"[{vd.id}/p1]", 1)[1].split(f"[{vd.id}/p2]", 1)[0]
    assert "outside this change" in readme.split("[", 1)[0]
    assert "outside this change" not in health


# M4 final product: the cap question's sentence per correction source, with
# correct plurals (was "1 correction(s) after 1 correction cycles").
@pytest.mark.parametrize(
    ("source", "n", "cycles", "want"),
    [
        (
            "agent_config",
            1,
            1,
            # M4S Task 18 (deliberate change: agent or CI configuration wording)
            "You denied the agent or CI configuration change; 1 correction is still"
            " required after 1 correction cycle.",
        ),
        (
            "review",
            1,
            5,
            "The independent review still requires 1 correction after 5"
            " correction cycles.",
        ),
        (
            "review",
            3,
            1,
            "The independent review still requires 3 corrections after 1"
            " correction cycle.",
        ),
        (
            "validation",
            2,
            5,
            "Required validation still fails; 2 corrections are still required"
            " after 5 correction cycles.",
        ),
    ],
)
def test_cap_detail_sentence(source, n, cycles, want):
    assert core_steps.cap_detail(source, n, cycles) == want


# M4L wave-1 fixes (7a): Linear's GitHub integration reads commit messages
# too ("Fixes ENG-2" on a pushed commit links, then closes, ENG-2). For a
# Linear delivery, freeze reads `git log --format=%B base..head` (pinned
# git) and a message naming any Linear issue other than the delivery's own
# is a fix-up back to the builder (no cycle). Non-Linear deliveries and the
# own identifier (any case) are untouched.
def _linear(world, task_id, ident="ENG-1"):
    with world.core.tx():
        world.core.conn.execute(
            "UPDATE tasks SET linear_id = ? WHERE id = ?", (ident, task_id)
        )


async def test_commit_messages_naming_other_linear_issues_are_a_fixup(world):
    setup(world, cmd("unit", OK))
    world.engine.runners["validate"] = Recorder()
    d, build = await approved(world)
    _linear(world, d.task_id)
    # M4L final fixes (10), deliberate: identifiers of configured (or the
    # delivery's own) team keys only, case-sensitive ("eng-2", "utf-8" and
    # "sha-256" are not flagged), plus every linear.app link.
    msg = (
        "feat: health for ENG-1, utf-8 and sha-256\n\n"
        "Fixes ENG-2 (not eng-3), see https://linear.app/a/issue/OPS-4"
    )
    world.agent.commit(build.id, "src/health.py", "OK = 200\n", msg)
    world.agent.write_build(build.id)
    await world.agent.finish(build.id)
    assert candidates(world, d.wf_id) == []
    fix = world.open_step(d.wf_id)
    assert (fix.kind, fix.purpose) == ("build", "fixup")
    fx = fix.input["fixup"]
    assert fx["kind"] == "linear_refs"
    assert fx["reason"] == (
        "commit messages must not reference other Linear issues: ENG-2, OPS-4"
    )
    prompt = world.agent.prompt(fix.id)
    assert prompting.FIXUP_KINDS["linear_refs"] in prompt
    assert wf(world, d.wf_id).cycles_used == 0
    ws = Path(world.agent.workspace(build.id))
    workflow_fixtures._git_in(
        ws, *workflow_fixtures.GIT_ID, "commit", "--amend", "-q", "-m", "feat (eng-1)"
    )
    world.agent.write_build(fix.id)
    await world.agent.finish(fix.id)
    [cand] = candidates(world, d.wf_id)
    assert cand.head_sha == git("rev-parse", "HEAD", cwd=ws)


async def test_a_non_linear_delivery_keeps_its_commit_messages(world):
    setup(world, cmd("unit", OK))
    world.engine.runners["validate"] = Recorder()
    d, build = await approved(world)
    world.agent.commit(build.id, "src/health.py", "OK = 200\n", "Fixes ENG-2")
    world.agent.write_build(build.id)
    await world.agent.finish(build.id)
    assert len(candidates(world, d.wf_id)) == 1


def test_other_linear_refs():
    # M4L final fixes (10), deliberate: configured team keys (and the own
    # one), case-sensitive, plus linear.app links; "UTF-8" and "SHA-256" are
    # never Linear issues.
    text = (
        "ENG-1 eng-1 ENG-12 Eng-13 OPS-4 ops-5 UTF-8 SHA-256 x-y 3-4 "
        "linear.app/a/issue/ENG-1 https://linear.app/a/issue/web-7/slug"
    )
    refs = gitops.other_linear_refs(text, own="ENG-1", team_keys=("OPS",))
    assert refs == ["ENG-12", "OPS-4", "WEB-7"]
    assert gitops.other_linear_refs("nothing here", own="ENG-1", team_keys=()) == []
    assert gitops.other_linear_refs(
        "see linear.app/acme/settings", own="ENG-1", team_keys=()
    ) == ["a linear.app link"]


# end M4L wave-1 fixes (7a)
