"""050 Task 8: Start over (spec 2026-11-03-048-050 §6, D9, D10; plan
Q9-Q11, review focus 4).

Failure modes, written before the code (AGENTS.md):
1. the new task reuses the old branch or worktree (it must be new, from the
   default branch);
2. the title is not " (attempt N)", or a third attempt says "attempt 2";
3. the old task stays open, or its run keeps going;
4. the two tasks are not linked both ways;
5. a push in flight still writes a new task;
6. a stack review, a jam or a composed agent's child is started over, or a
   task is started over twice.
"""

import pytest

from switchboard.core import recovery, situation
from switchboard.core.runs import PublicationInProgress


def link(task_id):
    return f"https://sb.test/tasks/{task_id}"


def test_attempt_title():
    assert recovery.attempt_title("Fix login") == "Fix login (attempt 2)"
    assert recovery.attempt_title("Fix login (attempt 2)") == "Fix login (attempt 3)"


async def test_manual_start_over(harness):
    core, manager = harness.core, harness.manager
    task = core.create_task("Fix login", "app", body="Make it work", mode="code")
    run = await manager.start_task(task.id)
    await manager.failed(run.id, "crash", "boom")
    got = await recovery.start_over(
        manager, task.id, keep_plan=None, by="operator", via="web", link=link
    )
    new = core.get_task(got["task_id"])
    assert new.title == "Fix login (attempt 2)" and new.body == "Make it work"
    assert new.repo == "app" and new.mode == "code"
    old = core.get_task(task.id)
    assert old.status == "cancelled"
    assert core.get_run(run.id).status == "stopped"
    # a new branch and worktree, from the default branch
    assert new.branch == f"sb/{new.id}" and new.branch != old.branch
    assert new.worktree != old.worktree
    assert core.list_runs(task_id=new.id)  # started
    assert situation.situation(core, task.id)["restarted_as"]["task_id"] == new.id
    assert situation.situation(core, new.id)["restarted_from"]["task_id"] == task.id
    acts = {a["name"]: a for a in recovery.actions_for(core, manager.config, task.id)}
    assert acts["start_over"]["enabled"] is False
    assert acts["start_over"]["why_not"] == f"started over already as {new.id}"
    with pytest.raises(recovery.Refused):
        await recovery.start_over(
            manager, task.id, keep_plan=None, by="operator", via="web", link=link
        )


async def test_publication_in_progress_writes_nothing(harness):
    core, manager = harness.core, harness.manager
    task = core.create_task("Deliver", "app", workflow="composed")

    class Guard:
        def before_close(self, t):
            raise PublicationInProgress("publication in progress")

        def owns(self, t):
            return True

    manager.workflow_guard = Guard()
    before = len(core.list_tasks())
    with pytest.raises(recovery.Refused) as err:
        await recovery.start_over(
            manager, task.id, keep_plan=None, by="operator", via="web", link=link
        )
    assert err.value.status == 409
    assert err.value.detail == "a push is in flight: try again in a minute"
    assert len(core.list_tasks()) == before


async def test_not_started_over(harness):
    core, manager = harness.core, harness.manager
    from switchboard.workflow import transitions

    stack = core.create_task(
        "Stack", "app", mode="review_stack", workflow="review_stack"
    )
    with core.tx():
        transitions.create_workflow_tx(
            core, task_id=stack.id, personas={}, cycle_cap=0, branch="",
            base_ref="", repo_slug="o/app", kind="review_stack",
        )  # fmt: skip
    acts = {a["name"]: a for a in recovery.actions_for(core, manager.config, stack.id)}
    assert acts["start_over"]["why_not"] == "a stack review is rerun from its page"
