"""P1 Task 9: the work digest (roadmap 001a): what happened between two
moments, in four buckets. A read-only query over the deliveries changed in
the window; each task is in exactly one bucket."""

from dataclasses import dataclass, field
from datetime import datetime

from switchboard.core.service import Core
from switchboard.report.model import TaskReport, build_task_report


@dataclass
class Digest:
    since: datetime
    until: datetime
    delivered: list[TaskReport] = field(default_factory=list)
    in_progress: list[TaskReport] = field(default_factory=list)
    blocked: list[TaskReport] = field(default_factory=list)
    failed: list[TaskReport] = field(default_factory=list)


def build_digest(core: Core, since: datetime, now: datetime) -> Digest:
    """Deliveries whose last change falls in [since, now]: delivered ones,
    and the unfinished ones by what holds them (failed before blocked before
    in progress). Cancelled and completed reviews are not work to report."""
    digest = Digest(since=since, until=now)
    rows = core.conn.execute(
        "SELECT task_id, status FROM workflows WHERE updated_at >= ?"
        " AND updated_at <= ? ORDER BY updated_at, rowid",
        (since.isoformat(timespec="seconds"), now.isoformat(timespec="seconds")),
    ).fetchall()
    for row in rows:
        status = row["status"]
        if status in ("cancelled", "completed", "draft"):
            continue
        rep = build_task_report(core, row["task_id"])
        if status == "delivered":
            digest.delivered.append(rep)
        elif status == "manual" or rep.failed:
            digest.failed.append(rep)
        elif rep.blocked or status == "waiting_operator":
            digest.blocked.append(rep)
        else:
            digest.in_progress.append(rep)
    return digest
