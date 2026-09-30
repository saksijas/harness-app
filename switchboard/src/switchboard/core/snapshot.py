"""Read-only status snapshot shared by /status and the orchestrator."""

from typing import Any

from switchboard.core.service import Core

OPEN_RUN_STATUSES = ("starting", "running", "waiting", "idle", "failed")


def _task_row(task: Any) -> dict[str, str]:
    return {"task_id": task.id, "title": task.title, "repo": task.repo}


def status_snapshot(core: Core, *, max_runs: int = 20) -> dict[str, Any]:
    titles = {t.id: t.title for t in core.list_tasks()}
    runs = core.list_runs(statuses=OPEN_RUN_STATUSES)[:max_runs]
    return {
        "queue": [_task_row(t) for t in core.list_tasks(("queued",))],
        "drafts": [_task_row(t) for t in core.list_tasks(("draft",))][:20],
        "runs": [
            {
                "run_id": r.id,
                "task_id": r.task_id,
                "title": titles.get(r.task_id, ""),
                "status": r.status,
                "runtime": r.runtime,
            }
            for r in runs
        ],
        "pending_questions": [
            {"question_id": q.id, "run_id": q.run_id, "kind": q.kind}
            for q in core.pending_questions()
        ],
    }


def format_status(snapshot: dict[str, Any]) -> str:
    lines: list[str] = []
    if snapshot["runs"]:
        lines.append("Runs:")
        lines += [
            f"• {r['run_id']} {r['status']} — {r['title']} ({r['runtime']})"
            for r in snapshot["runs"]
        ]
    if snapshot["queue"]:
        lines.append(
            "Queue: "
            + "; ".join(f"{t['task_id']} {t['title']}" for t in snapshot["queue"])
        )
    if snapshot["drafts"]:
        lines.append(f"Drafts: {len(snapshot['drafts'])}")
    if pending := len(snapshot["pending_questions"]):
        lines.append(f"Pending questions: {pending} (/inbox)")
    return "\n".join(lines) or "Nothing running, queue empty, no pending questions."
