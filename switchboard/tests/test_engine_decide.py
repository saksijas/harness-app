"""M4 Task 11a: the pure `decide(view)` table and the recipe.

Failure modes pinned here (written before the code, AGENTS.md):
(1) an idle run, a waiting run or a run still working advancing its step;
(2) a pending workflow question being stepped past;
(3) a workflow with no open step and no outcome silently doing nothing
    (a failed last step must raise its failure question again);
(4) carry-over (Wave 1 review): a task closed `done`/`cancelled` while its
    workflow is still open (a close whose `after_close` failed) is treated as
    running: decide must finish the workflow close, before anything else,
    even for a draft;
(5) the recipe answering an outcome it does not know with a default.
"""

import pytest

from switchboard.core.models import Question, Run, Task
from switchboard.workflow import engine as e
from switchboard.workflow.records import Step, Workflow, WorkflowView


def wf(status="active"):
    return Workflow(
        "wf_1", "t_1", "deliver", 1, "python", status, {}, 0, 5, 0, "a" * 40,
        "sb/t_1", "main", "o/r", None, None, None, None, "now", "now",
    )  # fmt: skip


def step(kind, state="pending", seq=1):
    return Step(
        f"st_{seq}", "wf_1", seq, kind, "initial", state, None, None, None, {},
        None, 0, None, "now", None, None,
    )  # fmt: skip


def run(status):
    return Run(
        "r_1", "t_1", "claude", "build", "claude-a", "/w", "sb/t_1", "s", status,
        "now", "now", step_id="st_1",
    )  # fmt: skip


def view(
    *,
    status="active",
    open_step=None,
    run_=None,
    last=None,
    question=None,
    task_status="active",
):
    task = Task(
        "t_1", "x", "", "app", None, None, task_status, None, "brainstorm",
        "claude", None, None, "now", "deliver", None, "deliver",
    )  # fmt: skip
    return WorkflowView(
        wf(status),
        task,
        tuple(s for s in (last, open_step) if s),
        open_step,
        open_step or last,
        run_,
        None,
        None,
        None,
        question,
        (),
    )


@pytest.mark.parametrize(
    "v, expected",
    [
        (view(status="draft"), e.Wait("not admitted")),
        (view(status="delivered"), e.Wait("delivered")),
        (view(status="manual"), e.Wait("manual")),
        (view(status="cancelled"), e.Wait("cancelled")),
        (view(open_step=step("plan")), e.StartAgentStep("st_1")),
        (view(open_step=step("plan", "waiting_capacity")), e.Wait("capacity")),
        (
            view(open_step=step("plan", "running"), run_=run("running")),
            e.Wait("agent working"),
        ),
        (
            view(open_step=step("plan", "running"), run_=run("starting")),
            e.Wait("agent working"),
        ),
        (
            view(open_step=step("plan", "running"), run_=run("waiting")),
            e.Wait("agent working"),
        ),
        (
            view(open_step=step("plan", "running"), run_=run("idle")),
            e.ReadOutput("st_1"),
        ),
        (
            view(open_step=step("review", "running"), run_=run("done")),
            e.ReadOutput("st_1"),
        ),
        (
            view(open_step=step("build", "running"), run_=run("stopped")),
            e.StepRunEnded("st_1", "stopped"),
        ),
        (
            view(open_step=step("build", "running"), run_=run("failed")),
            e.Wait("the run's failure question"),
        ),
        (view(open_step=step("build", "running")), e.StartAgentStep("st_1")),
        (view(open_step=step("plan_gate")), e.RaiseGate("st_1")),
        (view(open_step=step("freeze")), e.RunCoreStep("st_1", "freeze")),
        (view(open_step=step("validate")), e.RunCoreStep("st_1", "validate")),
        (
            view(open_step=step("publish", "running")),
            e.RunCoreStep("st_1", "publish"),
        ),
        (view(last=step("publish", "succeeded")), e.Finish("delivered")),
        (view(last=step("build", "failed")), e.RaiseFailure("st_1")),
        (view(last=step("freeze", "succeeded")), e.Wait("no open step")),
        (view(), e.Wait("no open step")),
    ],
)
def test_decide_table(v, expected):
    assert e.decide(v) == expected


def test_a_pending_question_always_waits():
    q = Question(
        "q_1", None, "approval", {}, "pending", None, None, None, None, "now",
        workflow_id="wf_1",
    )  # fmt: skip
    v = view(
        status="waiting_operator", open_step=step("plan_gate", "running"), question=q
    )
    assert e.decide(v) == e.Wait("waiting for the operator")
    # Even with an idle run on an agent step (a question raised by a raiser
    # that left the step open): the question comes first.
    v = view(open_step=step("build", "running"), run_=run("idle"), question=q)
    assert e.decide(v) == e.Wait("waiting for the operator")


def test_waiting_operator_without_a_question_waits():
    v = view(status="waiting_operator", open_step=step("plan_gate", "running"))
    assert e.decide(v) == e.Wait("waiting for the operator")


@pytest.mark.parametrize("closed", ["done", "cancelled"])
@pytest.mark.parametrize("status", ["draft", "active", "waiting_operator"])
def test_a_closed_task_finishes_the_workflow_close(closed, status):
    # Carry-over: the task closed but its workflow did not (after_close
    # failed, or a crash between the two): finish the close, whatever the
    # step or question says.
    q = Question(
        "q_1", None, "failure", {}, "pending", None, None, None, None, "now",
        workflow_id="wf_1",
    )  # fmt: skip
    v = view(
        status=status,
        open_step=step("build", "running"),
        run_=run("idle"),
        question=q,
        task_status=closed,
    )
    assert e.decide(v) == e.TaskClosed(closed)


@pytest.mark.parametrize("status", ["delivered", "manual", "cancelled"])
def test_a_terminal_workflow_with_a_closed_task_just_waits(status):
    assert e.decide(view(status=status, task_status="done")) == e.Wait(status)


def test_recipe_is_total_for_every_outcome_the_engine_emits():
    assert e.next_after("plan", "accepted") == "plan_gate"
    assert e.next_after("plan_gate", "approve") == "build"
    assert e.next_after("plan_gate", "request_changes") == "plan"
    assert e.next_after("build", "accepted") == "freeze"
    assert e.next_after("freeze", "frozen") == "validate"
    assert e.next_after("freeze", "refused") == "build"
    assert e.next_after("validate", "passed") == "review"
    assert e.next_after("validate", "failed") == "build"
    assert e.next_after("review", "approved") == "publish"
    assert e.next_after("review", "corrections_required") == "build"
    assert e.next_after("publish", "published") is None
    with pytest.raises(KeyError):
        e.next_after("review", "maybe")
    assert set(e.RECIPE) == {
        ("plan", "accepted"),
        ("plan_gate", "approve"),
        ("plan_gate", "request_changes"),
        ("build", "accepted"),
        ("freeze", "frozen"),
        ("freeze", "refused"),
        ("validate", "passed"),
        ("validate", "failed"),
        ("review", "approved"),
        ("review", "corrections_required"),
        ("publish", "published"),
    }


def test_decide_is_pure_and_actions_are_frozen():
    v = view(open_step=step("plan"))
    assert e.decide(v) == e.decide(v)
    with pytest.raises(AttributeError):
        e.decide(v).step_id = "x"  # type: ignore[misc]
