"""The Linear API (M4L spec §5, §9; plan Task 11).

Mounted inside `api_router` (its Tailscale + same-origin guards). Every
route is `async def`: SQLite is read and written on the event loop only, and
Linear is called through the intake (httpx, awaited on the loop).

- `GET /linear` answers whether Linear is on or off (with the fix); every
  other route is a 409 "Linear is off" while the daemon has no intake.
- The intake comes from a provider called per request (`app.state.linear`
  in the daemon, set by the app wiring), so the router is built before it.
- Refusals use M4's 4xx object `{reason, fix, message}`
  (`workflow_api.refusal`): M4's `AdmissionRefused` and Linear's
  `LinearPickRefused` (422); `LinearConflict` is a plain 409.
- Nothing served holds the key or its fingerprint, and no Linear-supplied
  URL is served: issue URLs are rebuilt from the workspace and identifier
  (as the PR body's identity line does), or null.
"""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, HTTPException, Query

from switchboard.activity import redact
from switchboard.core.models import LINEAR_IDENTIFIER_RE
from switchboard.core.service import NotFound
from switchboard.core.store import iso
from switchboard.linear import records as lrecords
from switchboard.linear.intake import PollStatus, open_count
from switchboard.linear.outbox import LinearConflict, LinearOpRow, LinearOutbox
from switchboard.linear.outbox import ops_for_task as linear_ops_for_task
from switchboard.linear.records import INTAKE_STATES, LinearIssueRow, LinearPickRefused
from switchboard.web import workflow_api as wapi
from switchboard.web.models import (
    CreatedTaskOut,
    LinearDeliverIn,
    LinearIssueOut,
    LinearLinkOut,
    LinearOpOut,
    LinearStatusOut,
    RefusedStartOut,
)
from switchboard.web.task_stage import task_out  # P2e Task 3
from switchboard.workflow.publication import _LINEAR_URL
from switchboard.workflow.records import PublicationOp

if TYPE_CHECKING:
    from switchboard.core.runs import RunManager
    from switchboard.linear.intake import LinearIntake

OFF = "Linear is off"
OFF_PROBLEM = "Linear is off (linear_config_dir is not set)"
OFF_FIX = "switchboard linear login, then restart the daemon"
ISSUES_LIMIT = 200

LinearProvider = Callable[[], "LinearIntake | None"]

_OFF_409 = {409: {"description": "Linear is off, or the action conflicts"}}
_REFUSED_422 = {422: {"description": "refused: reason and fix"}}


def issue_url(identifier: str, stored: str | None) -> str | None:
    """`https://linear.app/<workspace>/issue/<IDENT>` from the stored URL's
    workspace (Linear's title slug dropped), or None when the stored URL is
    not linear.app's or names another issue."""
    if not LINEAR_IDENTIFIER_RE.fullmatch(identifier):
        return None
    m = _LINEAR_URL.fullmatch(stored or "")
    if m is None or m.group(2).upper() != identifier.upper():
        return None
    return f"https://linear.app/{m.group(1)}/issue/{identifier}"


def op_out(op: LinearOpRow) -> LinearOpOut:
    return LinearOpOut(
        id=op.id,
        kind=op.kind,
        milestone=op.milestone,
        state=op.state,
        attempts=op.attempts,
        next_attempt_at=op.next_attempt_at,
        error=redact(op.error) if op.error else op.error,
        adopted=bool(op.receipt and op.receipt.get("adopted")),
        updated_at=op.updated_at,
    )


def link_out(core: Any, task_id: str) -> LinearLinkOut | None:
    """The task detail's Linear block; None for a task with no Linear row."""
    row = lrecords.issue_for_task(core, task_id)
    if row is None:
        return None
    return LinearLinkOut(
        identifier=row.identifier,
        intake=row.intake,
        url=issue_url(row.identifier, row.url),
        changed_at=row.changed_at,
        changes=row.changes,
        detached=row.detached,
        ops=[op_out(op) for op in linear_ops_for_task(core, task_id)],
    )


def status_out(core: Any, intake: "LinearIntake | None") -> LinearStatusOut:
    if intake is None:
        return LinearStatusOut(
            on=False,
            configured=False,
            signed_in=False,
            viewer=None,
            workspace=None,
            last_poll_at=None,
            last_error=None,
            backoff_until=None,
            open=open_count(core),
            max_open=0,
            truncated=False,
            skipped=[],
            problem=OFF_PROBLEM,
            fix=OFF_FIX,
        )
    st: PollStatus = intake.status()
    return LinearStatusOut(
        on=intake.config.settings.linear_config_dir is not None,
        configured=st.configured,
        signed_in=st.signed_in,
        viewer=st.viewer_name,
        workspace=st.workspace,
        last_poll_at=st.last_poll_at,
        last_error=st.last_error,
        backoff_until=st.backoff_until,
        open=open_count(core),
        max_open=intake.s.max_open,
        truncated=st.truncated,
        skipped=list(st.skipped or []),
        problem=st.problem,
        fix=st.fix,
        waiting=_waiting(core),
        next_poll_at=_next_poll(intake, st),
        ticket_judge=intake.config.settings.linear.ticket_judge,  # 082
    )


# M4L final fixes (17, 18)
def _waiting(core: Any) -> int:
    row = core.conn.execute(
        "SELECT COUNT(*) FROM linear_issues"
        " WHERE intake = 'waiting_slot' AND task_id IS NULL"
    ).fetchone()
    return int(row[0])


def _next_poll(intake: "LinearIntake", st: PollStatus) -> str | None:
    """When the daemon's loop polls next: the backoff's end, else the last
    poll plus the interval; None while paused on a rejected key (only a key
    change or "Poll now" resumes) or before the first poll."""
    if st.auth_failed_fingerprint is not None:
        return None
    if st.backoff_until:
        return st.backoff_until
    if st.last_poll_at is None:
        return None
    at = datetime.fromisoformat(st.last_poll_at)
    return iso(at + timedelta(seconds=intake.s.poll_seconds))


# end M4L final fixes (17, 18)


def issues_out(core: Any, rows: list[LinearIssueRow]) -> list[LinearIssueOut]:
    """Rows with their workflow status and PR (two queries, not per row)."""
    task_ids = [r.task_id for r in rows if r.task_id is not None]
    wfs: dict[str, tuple[str, str]] = {}  # task id -> (workflow id, status)
    prs: dict[str, str] = {}  # workflow id -> PR url
    if task_ids:
        marks = ",".join("?" * len(task_ids))
        for w in core.conn.execute(
            f"SELECT id, task_id, status FROM workflows WHERE task_id IN ({marks})",
            task_ids,
        ):
            wfs[w["task_id"]] = (w["id"], w["status"])
        wf_ids = [wf_id for wf_id, _ in wfs.values()]
        if wf_ids:
            marks = ",".join("?" * len(wf_ids))
            ops: dict[str, list[PublicationOp]] = {i: [] for i in wf_ids}
            for r in core.conn.execute(
                f"SELECT * FROM publication_ops WHERE workflow_id IN ({marks})"
                " AND kind = 'pr' ORDER BY created_at, rowid",
                wf_ids,
            ):
                op = PublicationOp.from_row(r)
                ops[op.workflow_id].append(op)
            for wf_id, found in ops.items():
                if (pr := wapi.pr_of(found)) is not None:
                    prs[wf_id] = pr.url
    out = []
    for r in rows:
        wf = wfs.get(r.task_id) if r.task_id else None
        out.append(
            LinearIssueOut(
                issue_id=r.issue_id,
                identifier=r.identifier,
                url=issue_url(r.identifier, r.url),
                title=r.title,
                team_key=r.team_key,
                project_name=r.project_name,
                state_name=r.state_name,
                repo=r.repo,
                intake=r.intake,
                reason=r.reason,
                fix=r.fix,
                task_id=r.task_id,
                workflow_status=wf[1] if wf else None,
                pr_url=prs.get(wf[0]) if wf else None,
                changed_at=r.changed_at,
                changes=r.changes,
                detached=r.detached,
                first_seen_at=r.first_seen_at,
            )
        )
    return out


def list_newest(core: Any, intake: list[str] | None) -> list[LinearIssueRow]:
    """Newest `first_seen_at` first, at most ISSUES_LIMIT."""
    if intake:
        marks = ",".join("?" * len(intake))
        rows = core.conn.execute(
            f"SELECT * FROM linear_issues WHERE intake IN ({marks})"
            " ORDER BY first_seen_at DESC, rowid DESC LIMIT ?",
            (*intake, ISSUES_LIMIT),
        )
    else:
        rows = core.conn.execute(
            "SELECT * FROM linear_issues ORDER BY first_seen_at DESC, rowid DESC"
            " LIMIT ?",
            (ISSUES_LIMIT,),
        )
    return [LinearIssueRow.from_row(r) for r in rows]


def linear_router(manager: "RunManager", linear: LinearProvider | None) -> APIRouter:
    from switchboard.workflow import intake as wintake

    core = manager.core
    router = APIRouter()

    def on() -> "LinearIntake":
        intake = linear() if linear is not None else None
        if intake is None:
            raise HTTPException(409, OFF)
        return intake

    def created(adm: Any) -> CreatedTaskOut:
        reply = adm.refused_reply()
        return CreatedTaskOut(
            **task_out(core, core.get_task(adm.task.id)),  # P2e Task 3
            note=adm.error,
            refused=RefusedStartOut(**reply) if reply else None,
        )

    async def admit(act: Any) -> CreatedTaskOut:
        try:
            adm = await act
        except LinearConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except (LinearPickRefused, wintake.AdmissionRefused) as exc:
            raise HTTPException(422, wapi.refusal(exc)) from exc
        return created(adm)

    @router.get("/linear")
    async def linear_status() -> LinearStatusOut:
        return status_out(core, linear() if linear is not None else None)

    @router.get("/linear/issues", responses=_OFF_409)
    async def linear_issues(
        intake: Annotated[list[str] | None, Query()] = None,
    ) -> list[LinearIssueOut]:
        on()
        unknown = sorted(set(intake or ()) - set(INTAKE_STATES))
        if unknown:
            raise HTTPException(
                422,
                f"unknown intake state {unknown[0]!r}; one of "
                + ", ".join(INTAKE_STATES),
            )
        return issues_out(core, list_newest(core, intake))

    @router.post(
        "/linear/issues/{issue_id}/start",
        status_code=201,
        responses={
            404: {"description": "no such Linear issue row"},
            **_OFF_409,
            **_REFUSED_422,
        },
    )
    async def linear_start(issue_id: str) -> CreatedTaskOut:
        """Start a `needs_confirmation` issue (the operator confirms)."""
        intake = on()
        if lrecords.get_issue(core, issue_id) is None:
            raise HTTPException(404, f"not found: {issue_id}")
        return await admit(intake.start_issue(issue_id, by="operator", via="api"))

    @router.post(
        "/linear/deliver",
        status_code=201,
        responses={**_OFF_409, **_REFUSED_422},
    )
    async def linear_deliver(body: LinearDeliverIn) -> CreatedTaskOut:
        """The manual pick: an identifier, UUID or issue URL of the key's
        workspace (label and assignee not required)."""
        intake = on()
        return await admit(
            intake.deliver(body.issue, start=body.start, by="operator", via="api")
        )

    @router.post("/linear/poll", responses=_OFF_409)
    async def linear_poll() -> LinearStatusOut:
        """Poll now (through a backoff, not a rejected key's pause). 409 while
        a poll, pump, Start or pick holds the lock: never two at once."""
        intake = on()
        if intake.poll_lock.locked():
            raise HTTPException(409, "a Linear poll is running; try again shortly")
        await intake.poll_once(force=True)
        return status_out(core, intake)

    @router.post(
        "/linear/ops/{op_id}/retry",
        responses={404: {"description": "no such Linear op"}, **_OFF_409},
    )
    async def linear_retry(op_id: str) -> LinearOpOut:
        """A `failed` write-back op goes back to `pending` with a fresh
        budget; the Linear loop is kicked to send it."""
        intake = on()
        box = intake.outbox
        if not isinstance(box, LinearOutbox):
            box = LinearOutbox(core, manager.config)
        try:
            op = box.retry(op_id, by="operator")
        except NotFound as exc:
            raise HTTPException(404, f"not found: {op_id}") from exc
        except LinearConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        intake.kick()
        return op_out(op)

    return router
