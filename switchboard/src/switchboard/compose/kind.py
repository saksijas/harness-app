"""The `composed` workflow kind (design B): `ComposeKind`, resolved lazily by
`workflow.kinds`.

A composed workflow has no steps: the orchestrator drives the task through
Core-checked tools, so `decide` only waits or finishes (any other action
would fail the workflow). What the kind does carry out is the operator's
answer to the task's compose questions (`compose/questions.py`), inside the
engine's answer transaction (`answer_tx`). The engine's generic `answer`
then notifies and kicks, and the question's attention item closes by its key.
"""

import asyncio  # 031 Task 3 correction 2
from typing import Any

from switchboard.compose import caps as compose_caps  # 031 Task 8
from switchboard.compose import notebook, records
from switchboard.compose import questions as compose_questions  # 031 Task 8
from switchboard.core import mockups  # 031 Task 3 correction 2
from switchboard.core.models import Question
from switchboard.workflow import (
    deadlines,  # 075c
    transitions,
)
from switchboard.workflow import questions as wq
from switchboard.workflow.engine import Action, Finish, InvariantBroken, Wait
from switchboard.workflow.records import Step, WorkflowView
from switchboard.workflow.transitions import Conflict


class ComposeKind:
    """`workflow.kinds.WorkflowKind` for `composed` workflows."""

    name = "composed"
    steps = None

    def __init__(self, engine: Any) -> None:
        self.e = engine

    def decide(self, view: WorkflowView) -> Action:
        """Wait or Finish only. The engine has already answered a terminal
        workflow and a closed task."""
        if view.workflow.status == "draft":
            return Wait("not admitted")
        if view.question is not None:
            return Wait("waiting for the operator")
        outcome = records.get(self.e.core, view.task.id).finished_outcome
        if outcome:
            return Finish(outcome)
        return Wait("composed by the orchestrator")

    def answer_tx(
        self, view: WorkflowView, q: Question, answer: dict[str, Any]
    ) -> str | None:
        """Carry out a validated compose answer in the engine's transaction;
        a task status to close the task with afterwards, or None. Conflict
        (the answer rolls back) for a stale plan approval or a workflow that
        moved on."""
        core, task_id = self.e.core, view.task.id
        compose, action = q.body.get("compose"), answer["action"]
        by = wq.get(core, q.id).answered_by or "operator"
        by = "operator" if by == "user" else by  # RunManager's default caller
        close: str | None = None
        if compose == "plan" and action == "approve":
            if records.get(core, task_id).plan_question_id != q.id:
                raise Conflict("a newer plan was asked")
            records.update_tx(
                core, task_id, plan_approved_at=core.now(), plan_approved_by=by
            )
        elif compose == "plan" and action == "comment":
            notebook.open_point_tx(
                core, task_id, f"Operator on the plan: {answer['text']}"
            )
        elif compose == "plan" and action == "stop":
            if not transitions.set_status_tx(
                core, view.workflow.id, "cancelled", expect=("active",),
                question_id=q.id,
            ):  # fmt: skip
                raise Conflict(f"workflow {view.workflow.id} is not active")
            close = "cancelled"
        elif compose == "ask" and action == "answer":
            said = answer.get("choice") or answer.get("text")
            # 075c: Core's answer at the deadline is never the operator's
            if by == deadlines.BY:
                notebook.core_line_tx(
                    core, task_id,
                    f"Core auto-answered (deadline passed, low risk): {said}",
                )  # fmt: skip
            else:
                notebook.core_line_tx(core, task_id, f"Operator answered: {said}")
            # end 075c
            notebook.close_point_tx(core, task_id, str(q.body["open_point"]))
            # 031 Task 8: an ask answered at the turn cap renews it (B-R14)
            # 075c: the operator's answer only, never Core's at a deadline
            if by != deadlines.BY and compose_caps.at_cap(core, task_id):
                compose_caps.renew_tx(
                    core, task_id, why="the operator answered its question",
                    question_id=q.id,
                )  # fmt: skip
            # end 031 Task 8
        # 031 Task 8: the turn cap, idle and budget questions
        elif compose in compose_questions.LIMIT_KINDS:
            compose_caps.answer_tx(self.e, task_id, q, action, by)
        # end 031 Task 8
        else:
            raise ValueError(f"a {compose!r} compose question has no {action!r}")
        # 031 Task 7: engine.answer wakes the task after the commit
        # (ComposeWaker.answered); this event is the record.
        # end 031 Task 7
        core._event(
            "task", task_id, "compose.answered",
            question_id=q.id, compose=compose, action=action,
        )  # fmt: skip
        return close

    async def raise_gate(self, view: WorkflowView, step: Step) -> None:
        raise InvariantBroken("B has no gate step")

    async def finish(self, view: WorkflowView, status: str) -> None:
        """031 Task 5: `decide`'s Finish(outcome) after the `finish` tool
        wrote the outcome but did not close (a crash between): the same
        idempotent completion, never a second `pr.ready`."""
        from switchboard.compose import finish as compose_finish

        await compose_finish.complete(self.e, view.task.id, wait=False)

    async def recover(self) -> None:
        """The engine's recovery of composed tasks: held mockups, then the
        finishes a failure cut short. The boot resume of composed tasks
        (their waits, agents and one `compose.resume` wake) is
        `compose/recover.py`, called once by app.py's lifespan: it needs the
        waker and must finish before the orchestrator's queue runs, and
        engine.recover spawns this one unawaited, so calling it here as
        well would double the resume. Turns need nothing at restart: they
        are in the DB, counted once per wake id."""
        # 031 Task 9: the docstring points at compose/recover.py
        # end 031 Task 9
        # 031 Task 3 correction 2 (vd_8f8cf6b8d60c/p1): plan questions'
        # mockups held but not published (a crash or a failed write) are
        # kept from the held copy, never re-read from a worktree.
        store = self.e.config.settings.mockups_dir
        held = await asyncio.to_thread(mockups.held_shas, store)
        if held:
            named = {
                row[0]
                for sha in sorted(held)
                for row in self.e.core.conn.execute(
                    "SELECT sha256 FROM mockups WHERE sha256 = ? LIMIT 1", (sha,)
                )
            }
            await asyncio.to_thread(mockups.replay_held, store, named)
        # end 031 Task 3 correction 2
        # 031 Task 5 correction 1 (vd_2751d66eeae0/p1): a finish whose
        # completion a failure or a stop cut short is carried out now.
        from switchboard.compose import finish as compose_finish

        await compose_finish.recover(self.e)
        # end 031 Task 5 correction 1
        return None
