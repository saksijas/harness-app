"""Admitting a composed task (B-R1, B-R3, B-R28): the task, its `composed`
workflow row and its `composed_tasks` row, in one transaction, as
`intake.admit_delivery` writes a delivery. Nothing starts: the orchestrator
drives the task from here (`ComposeKind.decide` only waits).

Refusals (compose off, an unknown repo, an empty goal) come back as
`Admitted.error` with nothing written; they never raise."""

import json
import re
from dataclasses import asdict, dataclass
from typing import Literal

from switchboard.compose import records
from switchboard.config import Config
from switchboard.core.models import Task
from switchboard.core.service import Core
from switchboard.core.store import new_id
from switchboard.workflow import intake, transitions
from switchboard.workflow.targets import Target

GOAL_MAX_CHARS = 2000
OFF = (
    "compose is off: set `compose: {enabled: true}` in switchboard.yaml "
    "(laptops only) and restart"
)
# C0/C1 controls but tab and newline, and bidi overrides, isolates and marks.
_UNSAFE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f‎‏‪-‮⁦-⁩]")


@dataclass(frozen=True)
class Admitted:
    task: Task | None
    workflow_id: str | None
    error: str | None


def clean_goal(goal: str) -> str:
    text = _UNSAFE.sub("", goal.replace("\r\n", "\n").replace("\r", "\n"))
    return text.strip()[:GOAL_MAX_CHARS]


def _title(title: str, goal: str) -> str:
    """One line: the title, else the goal's first line."""
    line = " ".join(_UNSAFE.sub("", title).split())
    return (line or goal.splitlines()[0])[: intake.TITLE_LIMIT]


def admit_composed(
    core: Core,
    config: Config,
    *,
    title: str,
    repo: str,
    goal: str,
    started_by: Literal["operator", "core"],
    origin: str,
    linear_id: str | None = None,
    github_issue: str | None = None,
    target: Target | None = None,
) -> Admitted:
    """The composed task, active, with `started_by` as its callers judged it
    (B-R3); its branch is `sb/<task id>` or the adopted target's (B-R28)."""
    if started_by not in ("operator", "core"):
        raise ValueError(f"started_by must be operator or core, not {started_by!r}")
    if not config.settings.compose.enabled:
        return Admitted(None, None, OFF)
    try:
        repo_cfg = config.repo(repo)
    except KeyError:
        return Admitted(
            None,
            None,
            f"repo {repo!r} is not registered; fix: add it with "
            "`switchboard repo add owner/name`",
        )
    cleaned = clean_goal(goal)
    if not cleaned:
        return Admitted(None, None, "the goal is empty; say what the task is for")
    try:
        slug = intake.slug_for(repo_cfg)
    except intake.AdmissionRefused as exc:
        return Admitted(None, None, str(exc))
    task_id = new_id("t")
    with core.tx():
        core._insert_task(
            task_id,
            _title(title, cleaned),
            repo,
            body=cleaned,
            linear_id=linear_id,
            github_issue=github_issue,
            runtime="claude",
            queued=False,
            mode="deliver",
            persona_id=None,
            workflow="composed",
            origin=origin,
        )
        # Here, not in _insert_task, so Core's task writer stays as it is.
        core.conn.execute(
            "UPDATE tasks SET started_by = ?, status = 'active' WHERE id = ?",
            (started_by, task_id),
        )
        branch = target.branch if target else f"sb/{task_id}"
        wf_id = transitions.create_workflow_tx(
            core,
            task_id=task_id,
            personas={},  # agents pick theirs at spawn (Task 6)
            cycle_cap=config.settings.delivery.max_correction_cycles,
            branch=branch,
            base_ref=target.base_ref if target else repo_cfg.default_branch,
            repo_slug=slug,
            kind="composed",
        )
        # 031 Task 3: admitted at once, `draft -> active`, as transitions.
        # admit_tx does it but with no step (KIND_STEPS["composed"] is
        # empty): the orchestrator's questions need an active workflow.
        now = core.now()
        core.conn.execute(
            "UPDATE workflows SET status = 'active', admitted_at = ?,"
            " admitted_by = ?, admitted_via = ?, updated_at = ?"
            " WHERE id = ? AND status = 'draft'",
            (now, started_by, origin, now, wf_id),
        )
        core._event("workflow", wf_id, "workflow.admitted", by=started_by, via=origin)
        # end 031 Task 3
        core.conn.execute(
            "INSERT INTO composed_tasks (task_id, workflow_id, goal, branch,"
            " target_json, pr_number, turn_cap, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                wf_id,
                cleaned,
                branch,
                json.dumps(asdict(target), sort_keys=True) if target else None,
                target.pr_number if target else None,
                records.MAX_TURNS,
                core.now(),
            ),
        )
    return Admitted(core.get_task(task_id), wf_id, None)
