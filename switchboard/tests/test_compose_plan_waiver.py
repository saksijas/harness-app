"""Direct mode (spec 2026-11-05-direct-mode-design): a composed task's plan
waived on the operator's own message (`approval.waive_plan_tx`), honoured
by the publish gate's plan check, and refused from any other wake.

Ways it could go wrong, written before the code:
1. a waiver from a wake that is not the operator's message (a task event,
   an agent, an intake source with no wake) is written;
2. a waived task is still refused by `_plan_refusal`, or the waiver counts
   for another task;
3. the waiver has no audit (`compose.plan_waived` with the message id);
4. a plan recorded after the waiver keeps the waiver (it must be asked);
5. `admit_composed(plan="skip")` from intake writes a task before refusing;
6. a second waiver writes a second event.
"""

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from switchboard.compose import admit, approval, records
from switchboard.core.service import Core
from switchboard.orchestrator.agent import WakeContext
from switchboard.workflow import intake
from tests.test_worktrees import _ENV, make_repo

PLAN_PATH = "docs/plans/login.md"


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd, check=True, capture_output=True, text=True, env=_ENV,
    ).stdout.strip()  # fmt: skip


def commit(path: Path, files: dict[str, str]) -> str:
    for name, text in files.items():
        f = path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        git("add", name, cwd=path)
    git("commit", "-q", "-m", "c", cwd=path)
    return git("rev-parse", "HEAD", cwd=path)


@pytest.fixture
def cfg(config):
    config.settings.compose.enabled = True
    config.repos[0].github = "o/app"
    return config


def operator(core: Core, text: str = "look at this PR, just fix it") -> WakeContext:
    msg = core.record_message("user_to_orch", "web", text)
    return WakeContext(kind="user_message", message_id=msg.id)


def composed(core: Core, cfg, **kw) -> admit.Admitted:
    return admit.admit_composed(
        core, cfg, title="Login", repo="app", goal="Fix login",
        started_by="operator", origin="orchestrator", **kw,
    )  # fmt: skip


def waived_events(core: Core, task_id: str) -> list[dict]:
    return [
        json.loads(r["data_json"])
        for r in core.conn.execute(
            "SELECT data_json FROM events WHERE subject_id = ? AND kind = ?",
            (task_id, approval.WAIVE_EVENT),
        )
    ]


NOT_OPERATOR = [
    WakeContext(),
    WakeContext(kind="task_event", message_id=None),
    WakeContext(kind="user_message"),  # no stored message id
    WakeContext(kind="events", message_id="m_1"),
    WakeContext(kind="run_idle"),
]


@pytest.mark.parametrize("wake", NOT_OPERATOR)
def test_waiver_refusal_on_any_other_wake(wake):
    got = approval.waiver_refusal(wake)
    assert got is not None and "operator's own message only" in got
    assert "request_plan_approval" in got


def test_waiver_refusal_none_on_the_operators_message(core):
    assert approval.waiver_refusal(operator(core)) is None


def test_admit_skip_on_the_operators_message_waives_and_audits(core, cfg):
    wake = operator(core)
    got = composed(core, cfg, plan="skip", wake=wake)
    assert got.error is None and got.task is not None, got.error
    c = records.get(core, got.task.id)
    assert c.plan_approved_at and c.plan_approved_by == approval.WAIVED_BY
    assert approval.is_waived(c)
    assert waived_events(core, got.task.id) == [{"message_id": wake.message_id}]


@pytest.mark.parametrize("wake", [None, *NOT_OPERATOR])
def test_admit_skip_elsewhere_is_refused_and_writes_nothing(core, cfg, wake):
    before = core.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    got = composed(core, cfg, plan="skip", wake=wake)
    assert got.task is None and "operator's own message only" in (got.error or "")
    assert core.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == before


def test_admit_rejects_an_unknown_plan_value(core, cfg):
    got = composed(core, cfg, plan="maybe", wake=operator(core))
    assert got.task is None and "plan" in (got.error or "")


def test_admit_brief_from_intake_refuses_skip(core, cfg):
    engine = type("E", (), {"core": core, "config": cfg, "compose_waker": None})()
    brief = intake.Brief(
        source="github_issue", external_ref="o/app#7", title="Fix login",
        request="plan: skip, just fix it", transcript=(), repo="app",
        captured_at="2026-11-05T00:00:00Z",
    )  # fmt: skip
    with pytest.raises(intake.AdmissionRefused) as exc:
        asyncio.run(
            admit.admit_brief(
                engine,
                brief,
                started_by="core",
                origin="github_issue",
                via="t",
                start=True,
                plan="skip",
            )
        )
    assert "operator's own message only" in exc.value.reason
    assert core.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_a_waived_task_passes_the_plan_check_at_any_sha(core, cfg):
    repo = make_repo(cfg.repos[0].path)
    mine = composed(core, cfg).task.id
    other = composed(core, cfg).task.id
    sha = commit(repo.path, {"app.py": "x = 1\n"})
    wake = operator(core)
    with core.tx():
        assert approval.waive_plan_tx(core, mine, message_id=wake.message_id)
    assert approval.publish_refusal(core, mine, repo=repo, sha=sha) is None
    assert approval.publish_refusal(core, other, repo=repo, sha=sha) == (
        approval.NO_PLAN.format(id=other)
    )


def test_a_second_waiver_writes_no_second_event(core, cfg):
    t = composed(core, cfg).task.id
    wake = operator(core)
    with core.tx():
        assert approval.waive_plan_tx(core, t, message_id=wake.message_id)
    with core.tx():
        assert not approval.waive_plan_tx(core, t, message_id=wake.message_id)
    assert len(waived_events(core, t)) == 1


def test_waiver_needs_a_stored_message(core, cfg):
    t = composed(core, cfg).task.id
    with pytest.raises(ValueError), core.tx():
        approval.waive_plan_tx(core, t, message_id="")
    assert not approval.is_waived(records.get(core, t))


def test_a_plan_recorded_after_the_waiver_clears_it(core, cfg, tmp_path):
    t = composed(core, cfg).task.id
    wake = operator(core)
    with core.tx():
        approval.waive_plan_tx(core, t, message_id=wake.message_id)
    with core.tx():
        approval.record_plan_tx(
            core, t, plan_ref=f"t_a:{PLAN_PATH}", path=PLAN_PATH, commit="a" * 40,
            blob="b" * 40, data=b"# Plan\n", state_dir=tmp_path,
        )  # fmt: skip
    c = records.get(core, t)
    assert not approval.is_waived(c) and c.plan_approved_at is None


def test_the_notebook_says_the_plan_is_waived(core, cfg):
    from switchboard.compose import notebook

    t = composed(core, cfg, plan="skip", wake=operator(core)).task.id
    text = notebook.render(core, t)
    assert "waived" in text.lower()


# --- the waive_plan tool (Task 2) ----------------------------------------------------


@pytest.fixture
def tools(harness, cfg):
    from switchboard.orchestrator.tools import OrchestratorTools

    async def send(text: str) -> None:
        return None

    harness.manager.config.settings.compose.enabled = True
    harness.manager.config.repos[0].github = "o/app"
    return OrchestratorTools(harness.manager, send, wake=WakeContext())


def call(tools, wake: WakeContext, name: str, args: dict) -> dict:
    tools.wake.kind, tools.wake.message_id = wake.kind, wake.message_id

    async def go() -> dict:
        return await getattr(tools, name)(args)

    return asyncio.run(go())


def text(result: dict) -> str:
    return result["content"][0]["text"]


def test_waive_plan_on_the_operators_message(tools, harness):
    core = harness.manager.core
    t = composed(core, harness.manager.config).task.id
    wake = operator(core)
    got = call(tools, wake, "waive_plan", {"task": t})
    assert not got.get("is_error"), got
    assert "plan waived" in text(got)
    assert approval.is_waived(records.get(core, t))
    assert waived_events(core, t) == [{"message_id": wake.message_id}]
    again = call(tools, wake, "waive_plan", {"task": t})
    assert "waived already" in text(again)


@pytest.mark.parametrize(
    "wake",
    [
        WakeContext(kind="task_event"),
        WakeContext(kind="run_idle"),
        WakeContext(kind="events", message_id="m_1"),
        WakeContext(kind="user_message"),  # no message id
    ],
)
def test_waive_plan_elsewhere_is_refused(tools, harness, wake):
    core = harness.manager.core
    t = composed(core, harness.manager.config).task.id
    got = call(tools, wake, "waive_plan", {"task": t})
    assert got.get("is_error"), got
    assert "user message" in text(got)
    assert not approval.is_waived(records.get(core, t))
    assert waived_events(core, t) == []


def test_open_task_rejects_a_bad_plan_value(tools, harness):
    wake = operator(harness.manager.core)
    tools.engine = object()  # past the engine check
    got = call(
        tools, wake, "open_task",
        {"repo": "app", "title": "x", "goal": "g", "plan": "later"},
    )  # fmt: skip
    assert got.get("is_error") and "plan must be ask or skip" in text(got)


# 059 agents unblock: the operator's answer to a question on the task that
# waives the plan is a waiver too (2026-11-06: "Waive plan, push code only"
# answered on the web, then refused at push and asked again).
def answered(core: Core, task_id: str, answer: dict, *, by: str = "user") -> str:
    """A workflow question on the task's workflow, answered `by`."""
    wf = records.get(core, task_id).workflow_id
    assert wf is not None
    qid = f"q_{abs(hash((task_id, json.dumps(answer), by))) % 10**9}"
    with core.tx():
        core.conn.execute(
            "INSERT INTO workflow_questions (id, workflow_id, kind, body_json,"
            " status, answer_json, answered_by, answered_via, answered_at,"
            " created_at) VALUES (?, ?, 'approval', '{}', 'answered', ?, ?,"
            " 'web', ?, ?)",
            (qid, wf, json.dumps(answer), by, core.now(), core.now()),
        )
    return qid


WAIVE_ANSWER = {"action": "answer", "text": "Waive plan, push code only"}


@pytest.mark.parametrize(
    "wake", [WakeContext(kind="task_event"), WakeContext(kind="run_idle")]
)
def test_waive_plan_on_the_operators_answer(tools, harness, wake):
    core = harness.manager.core
    t = composed(core, harness.manager.config).task.id
    qid = answered(core, t, WAIVE_ANSWER)
    got = call(tools, wake, "waive_plan", {"task": t, "question_id": qid})
    assert not got.get("is_error"), got
    assert approval.is_waived(records.get(core, t))
    assert waived_events(core, t) == [{"question_id": qid}]


def test_waive_plan_on_an_answer_is_refused_unless_it_is_the_operators(tools, harness):
    core = harness.manager.core
    cfg = harness.manager.config
    t = composed(core, cfg).task.id
    other = composed(core, cfg).task.id
    cases = {
        "orchestrator": answered(core, t, WAIVE_ANSWER, by="orchestrator"),
        "operator_ask": answered(core, t, WAIVE_ANSWER, by="operator_ask"),
        "no waive": answered(core, t, {"action": "answer", "text": "Approve"}),
        "other task": answered(core, other, WAIVE_ANSWER),
    }
    wake = WakeContext(kind="task_event")
    for why, qid in cases.items():
        got = call(tools, wake, "waive_plan", {"task": t, "question_id": qid})
        assert got.get("is_error"), (why, got)
    unknown = call(tools, wake, "waive_plan", {"task": t, "question_id": "q_nope"})
    assert unknown.get("is_error")
    assert not approval.is_waived(records.get(core, t))
    assert waived_events(core, t) == []


def test_the_task_wake_session_is_shown_waive_plan():
    from switchboard.orchestrator import policy

    assert "waive_plan" in policy.session_tools(policy.TASK_WAKE)


# end 059 agents unblock
