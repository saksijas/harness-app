"""The one status vocabulary (repolish spec §2). web/lib/status.ts has the same
table; tests/e2e/artifacts/rp_status.e2e.json is the list both are checked
against."""

STATUSES = (
    "up_next", "starting", "working", "waiting", "needs_you",
    "stuck", "ready", "done", "quiet",
)  # fmt: skip

_LABELS = {
    "up_next": "Up next",
    "starting": "Starting…",
    "working": "Working",
    "waiting": "Waiting",
    "needs_you": "Needs you",
    "stuck": "Stuck",
    "ready": "Ready to review",
    "done": "Done",
}
# P2e Task 3: the task-level words (web/lib/status.ts statusOfTask)
STATUSES = (*STATUSES, "failed", "draft", "cancelled")
_LABELS |= {"failed": "Failed", "draft": "Draft", "cancelled": "Cancelled"}
# end P2e Task 3


def status_label(status: str, quiet_minutes: int | None = None) -> str:
    """The label for `status`; an unknown status reads "Waiting"."""
    if status == "quiet":
        if quiet_minutes is None or quiet_minutes < 1:
            return "Quiet for a while"
        return f"Quiet for {quiet_minutes} min"
    return _LABELS.get(status, "Waiting")


# repolish Task 14: the Python twin of web/lib/status.ts roleName (p01 Task 5).
_ROLES = {
    "build": "Builder",
    "plan": "Planner",
    "review": "Reviewer",
    "stack_review": "Stack reviewer",
}


def role_name(role: str | None) -> str:
    """A run role as the operator reads it ("Builder"); None: "An agent"."""
    if not role:
        return "An agent"
    return _ROLES.get(role, role.replace("_", " ").capitalize())


# end repolish Task 14
