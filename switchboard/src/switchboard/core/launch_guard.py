"""The launch guard (082, spec 2026-11-12-082 D8): the last check before a
run's row is written.

Two open tasks must never work on one branch. Admission refuses it
(`workflow/targets._in_use`, and again inside `admit_composed`'s own
transaction), but a check made before slow awaited work can be stale by the
time a session starts: control-center's jobs 931 and 959 were created five
seconds apart for one PR and both launched. So `RunManager._start` asks
`conflict` before the claim and again after it, just before the run's
workspace is made (a refused launch leaves no worktree). Each check is
synchronous (no await between its reads); it is not in `create_run`'s
transaction, so the workspace and setup awaits after the last check are a
narrow window (a follow-up).

The run's workflow is its task's, or, for a composed agent (a child task),
its composed task's. It conflicts with another open workflow (draft, active,
waiting for the operator) of the same repo on the same non-empty branch when
that other task has a live run (its own or one of its agents') or was
admitted first. One task's own agents are never compared with each other,
and a second live run of the same task is the workspace reservation's to
refuse (`Core.claim_workspace`), as before.

Read-only and synchronous; the words are Switchboard's own (task ids only,
never a branch name GitHub reported).
"""

from switchboard.core.models import ACTIVE_RUN_STATUSES
from switchboard.core.service import Core

OPEN_WORKFLOWS = ("draft", "active", "waiting_operator")
DUPLICATE = (
    "another open task ({other}) already works on this task's branch, so this "
    "session was not started (two sessions must never push to one PR). Fix: "
    "follow {other}, or cancel one of the two tasks"
)


def owner_of(core: Core, task_id: str) -> str:
    """The task whose workflow a run of `task_id` belongs to: a composed
    agent's composed task, else the task itself."""
    row = core.conn.execute(
        "SELECT task_id FROM compose_agents WHERE agent_id = ?", (task_id,)
    ).fetchone()
    return str(row["task_id"]) if row is not None else task_id


def _live(core: Core, task_id: str) -> bool:
    marks = ",".join("?" * len(ACTIVE_RUN_STATUSES))
    row = core.conn.execute(
        "SELECT 1 FROM runs r JOIN tasks t ON t.id = r.task_id"
        f" WHERE r.status IN ({marks}) AND (t.id = ? OR t.parent_id = ?) LIMIT 1",
        (*ACTIVE_RUN_STATUSES, task_id, task_id),
    ).fetchone()
    return row is not None


def branch_owner(
    core: Core, slug: str, branch: str, *, exclude: str | None = None
) -> str | None:
    """The first open workflow's task on `slug`'s `branch` (oldest first),
    other than `exclude`; None when the branch is free."""
    marks = ",".join("?" * len(OPEN_WORKFLOWS))
    row = core.conn.execute(
        f"SELECT task_id FROM workflows WHERE status IN ({marks})"
        " AND branch = ? AND lower(repo_slug) = lower(?) AND task_id != ?"
        " ORDER BY created_at, rowid LIMIT 1",
        (*OPEN_WORKFLOWS, branch, slug, exclude or ""),
    ).fetchone()
    return None if row is None else str(row["task_id"])


def conflict(core: Core, task_id: str) -> str | None:
    """The refusal for starting a run of `task_id` now, or None."""
    owner = owner_of(core, task_id)
    me = core.conn.execute(
        "SELECT rowid, repo_slug, branch, created_at FROM workflows WHERE task_id = ?",
        (owner,),
    ).fetchone()
    if me is None or not me["branch"]:
        return None
    marks = ",".join("?" * len(OPEN_WORKFLOWS))
    others = core.conn.execute(
        f"SELECT rowid, task_id, created_at FROM workflows WHERE status IN ({marks})"
        " AND branch = ? AND lower(repo_slug) = lower(?) AND task_id != ?"
        " ORDER BY created_at, rowid",
        (*OPEN_WORKFLOWS, me["branch"], me["repo_slug"], owner),
    ).fetchall()
    for o in others:
        earlier = (o["created_at"], o["rowid"]) < (me["created_at"], me["rowid"])
        if earlier or _live(core, str(o["task_id"])):
            return DUPLICATE.format(other=o["task_id"])
    return None
