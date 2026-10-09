"""M4S final fix C2: a draft the orchestrator writes outside a user wake.

A non-user wake may still create a draft (create_task stays draft-only
there, M4S Task 21), and its session wrote the title after reading worker
text. The task and the record that says so (`core.snapshot.NON_USER_DRAFT`,
which fences the title wherever it reaches an orchestrator session) are
written in one transaction, so no such task exists without its record.
Core writes both, through `_insert_task` as workflow intake does; tools.py
stays free of SQL. Deliveries need nothing here: their `intake.brief` event
already records who admitted them and from which user message.
"""

from switchboard.core.models import Task
from switchboard.core.service import Core
from switchboard.core.snapshot import NON_USER_DRAFT
from switchboard.core.store import new_id


def create_non_user_draft(
    core: Core,
    title: str,
    repo: str,
    *,
    wake: str | None,
    body: str,
    runtime: str,
    mode: str,
    persona_id: str | None,
) -> Task:
    """`Core.create_task` for an unqueued draft, plus its NON_USER_DRAFT
    event naming the wake kind (None: no wake), in one transaction."""
    task_id = new_id("t")
    with core.tx():
        core._insert_task(
            task_id,
            title,
            repo,
            body=body,
            linear_id=None,
            runtime=runtime,
            queued=False,
            mode=mode,
            persona_id=persona_id,
            workflow="manual",
            origin="orchestrator",  # repolish Task 24
        )
        core._event("task", task_id, NON_USER_DRAFT, wake=wake)
    return core.get_task(task_id)
