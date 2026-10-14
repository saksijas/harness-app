"""P2b Task 9: /api/github-issues, the GitHub issues intake's operator API.

Mounted inside `api_router` (its login and same-origin guards), beside
`linear_api` and `prwatch_api`:

- `GET /github-issues` answers whether the intake is on or off (with the fix);
  every other route is a 409 "GitHub issues are off" while the daemon has no
  intake. The intake comes from `app.state.github_issues`, read per request.
- Refusals use M4's 4xx object `{reason, fix, message}`
  (`workflow_api.refusal`): `GhPickRefused` and M4's `AdmissionRefused` are a
  422; `GhIssueConflict` (not waiting, no free slot, already delivered) a 409.
- Nothing served holds the token (it stays inside gh) or issue text beyond
  `owner/repo#N`, `agent_title`, the cleaned title, the intake state and its
  reason and fix. Bodies, comments, labels and logins of other people never
  appear; issue URLs are rebuilt from the slug and number; an op's request and
  receipt are not served, only its state and a redacted error.
"""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from switchboard.activity import redact
from switchboard.core.service import Core, NotFound
from switchboard.core.store import iso
from switchboard.github_issues import records
from switchboard.github_issues import status as gstatus
from switchboard.github_issues.intake import GhIssueConflict, PollStatus, open_count
from switchboard.github_issues.outbox import GhIssueConflict as OpConflict
from switchboard.github_issues.outbox import GhIssueOutbox, ops_for_task
from switchboard.github_issues.records import INTAKE_STATES, GhIssueRow, GhPickRefused
from switchboard.web import workflow_api as wapi
from switchboard.web.models import (
    CreatedTaskOut,
    GitHubIssueLinkOut,
    GitHubIssueOpOut,
)
from switchboard.web.task_stage import task_out
from switchboard.workflow.intake import AdmissionRefused
from switchboard.workflow.records import PublicationOp

if TYPE_CHECKING:
    from switchboard.github_issues.intake import GitHubIssuesIntake

OFF = "GitHub issues are off"
OFF_PROBLEM = "GitHub issues are off (github_issues.enabled is not set)"
OFF_FIX = "set github_issues.enabled: true in switchboard.yaml and restart the daemon"
ISSUES_LIMIT = 200
STATUS_CACHE = "private, max-age=30"

_OFF_409 = {409: {"description": "GitHub issues are off, or the action conflicts"}}
_REFUSED_422 = {422: {"description": "refused: reason and fix"}}


class GhLineOut(BaseModel):
    name: str
    level: str
    detail: str


class GitHubIssuesStatusOut(BaseModel):
    on: bool
    repos: list[str]
    operator_login: str | None
    last_poll_at: str | None
    last_ok_at: str | None
    last_error: str | None
    failures: int
    backoff_until: str | None
    next_poll_at: str | None
    paused: bool  # GitHub rejected the gh login (until `switchboard github login`)
    open: int  # open GitHub deliveries (slots used)
    max_open: int
    waiting: int  # issues waiting for a free slot
    needs_confirmation: int  # issues waiting for the operator's Start
    problem: str | None
    fix: str | None
    repo_errors: dict[str, str]
    lines: list[GhLineOut]


class GitHubIssueOut(BaseModel):
    node_id: str
    ref: str  # owner/repo#N
    slug: str
    number: int
    url: str  # rebuilt from the slug and number
    agent_title: str  # "GitHub issue owner/repo#N"
    title: str  # the cleaned title
    state: str
    repo: str
    intake: str
    reason: str | None
    fix: str | None
    task_id: str | None
    workflow_status: str | None
    pr_url: str | None
    changed_at: str | None
    changes: list[str]
    detached: str | None
    first_seen_at: str


class GitHubDeliverIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issue: str = Field(min_length=1, max_length=300)
    start: bool = True


def issue_url(slug: str, number: int) -> str:
    return f"https://github.com/{slug}/issues/{number}"


def op_out(op: dict) -> GitHubIssueOpOut:
    return GitHubIssueOpOut(
        id=op["id"],
        kind=op["kind"],
        milestone=op["milestone"],
        state=op["state"],
        attempts=op["attempts"],
        next_attempt_at=op["next_attempt_at"],
        error=redact(op["error"]) if op["error"] else op["error"],
        adopted=bool((op["receipt"] or {}).get("adopted")),
        updated_at=op["updated_at"],
    )


def link_out(core: Core, task_id: str) -> GitHubIssueLinkOut | None:
    """The task detail's GitHub block; None for a task with no issue row."""
    row = records.issue_for_task(core, task_id)
    if row is None:
        return None
    return GitHubIssueLinkOut(
        ref=row.label,
        intake=row.intake,
        url=issue_url(row.slug, row.number),
        changed_at=row.changed_at,
        changes=row.changes,
        detached=row.detached,
        ops=[op_out(op) for op in ops_for_task(core, task_id)],
    )


def _count(core: Core, where: str) -> int:
    return int(
        core.conn.execute(f"SELECT COUNT(*) FROM gh_issues WHERE {where}").fetchone()[0]
    )


def _next_poll(
    intake: "GitHubIssuesIntake", st: PollStatus, paused: bool
) -> str | None:
    """The job's next run: the backoff's end, else the last poll plus the
    interval; None while paused on a rejected login or before the first poll."""
    if paused or not st.on:
        return None
    if st.backoff_until:
        return st.backoff_until
    if st.last_poll_at is None:
        return None
    at = datetime.fromisoformat(st.last_poll_at)
    return iso(at + timedelta(seconds=intake.s.poll_seconds))


def status_out(
    core: Core, intake: "GitHubIssuesIntake | None"
) -> GitHubIssuesStatusOut:
    if intake is None:
        return GitHubIssuesStatusOut(
            on=False,
            repos=[],
            operator_login=None,
            last_poll_at=None,
            last_ok_at=None,
            last_error=None,
            failures=0,
            backoff_until=None,
            next_poll_at=None,
            paused=False,
            open=open_count(core),
            max_open=0,
            waiting=0,
            needs_confirmation=0,
            problem=OFF_PROBLEM,
            fix=OFF_FIX,
            repo_errors={},
            lines=[],
        )
    st = intake.status()
    paused = intake.paused()
    return GitHubIssuesStatusOut(
        on=st.on,
        repos=list(st.repos or []),
        operator_login=st.operator_login,
        last_poll_at=st.last_poll_at,
        last_ok_at=st.last_ok_at,
        last_error=redact(st.last_error) if st.last_error else None,
        failures=st.failures,
        backoff_until=st.backoff_until,
        next_poll_at=_next_poll(intake, st, paused),
        paused=paused,
        open=open_count(core),
        max_open=intake.s.max_open,
        waiting=_count(core, "intake = 'waiting_slot' AND task_id IS NULL"),
        needs_confirmation=_count(core, "intake = 'needs_confirmation'"),
        problem=st.problem,
        fix=st.fix,
        repo_errors={k: redact(v) for k, v in (st.repo_errors or {}).items()},
        lines=[
            GhLineOut(name=ln.name, level=ln.level, detail=redact(ln.detail))
            for ln in gstatus.state_lines(core)
        ],
    )


def issues_out(core: Core, rows: list[GhIssueRow]) -> list[GitHubIssueOut]:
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
            GitHubIssueOut(
                node_id=r.node_id,
                ref=r.label,
                slug=r.slug,
                number=r.number,
                url=issue_url(r.slug, r.number),
                agent_title=f"GitHub issue {r.label}",
                title=r.title,
                state=r.state,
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


def list_newest(core: Core, intake: list[str] | None) -> list[GhIssueRow]:
    """Newest `first_seen_at` first, at most ISSUES_LIMIT."""
    if intake:
        marks = ",".join("?" * len(intake))
        rows = core.conn.execute(
            f"SELECT * FROM gh_issues WHERE intake IN ({marks})"
            " ORDER BY first_seen_at DESC, rowid DESC LIMIT ?",
            (*intake, ISSUES_LIMIT),
        )
    else:
        rows = core.conn.execute(
            "SELECT * FROM gh_issues ORDER BY first_seen_at DESC, rowid DESC LIMIT ?",
            (ISSUES_LIMIT,),
        )
    return [GhIssueRow.from_row(r) for r in rows]


def github_issues_router(core: Core, config: Any) -> APIRouter:
    router = APIRouter()

    def provided(request: Request) -> "GitHubIssuesIntake | None":
        return getattr(request.app.state, "github_issues", None)

    def on(request: Request) -> "GitHubIssuesIntake":
        intake = provided(request)
        if intake is None:
            raise HTTPException(409, OFF)
        return intake

    async def admit(act: Any) -> CreatedTaskOut:
        try:
            adm = await act
        except GhIssueConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except (GhPickRefused, AdmissionRefused) as exc:
            raise HTTPException(422, wapi.refusal(exc)) from exc
        # `start_issue` and `deliver` answer the new task's id.
        # The task's body is the captured brief, which holds the issue's text;
        # this API shows the label only.
        task = core.get_task(adm)
        # P2e Task 3: TaskOut carries stage and next_action.
        shown = {**task_out(core, task), "body": f"GitHub issue {task.github_issue}"}
        return CreatedTaskOut(**shown)

    @router.get("/github-issues")
    async def status(request: Request, response: Response) -> GitHubIssuesStatusOut:
        response.headers["Cache-Control"] = STATUS_CACHE
        return status_out(core, provided(request))

    @router.get("/github-issues/issues", responses=_OFF_409)
    async def issues(
        request: Request,
        intake: Annotated[list[str] | None, Query()] = None,
    ) -> list[GitHubIssueOut]:
        on(request)
        unknown = sorted(set(intake or ()) - set(INTAKE_STATES))
        if unknown:
            raise HTTPException(
                422,
                f"unknown intake state {unknown[0]!r}; one of "
                + ", ".join(INTAKE_STATES),
            )
        return issues_out(core, list_newest(core, intake))

    @router.post(
        "/github-issues/issues/{node_id}/start",
        status_code=201,
        responses={
            404: {"description": "no such GitHub issue row"},
            **_OFF_409,
            **_REFUSED_422,
        },
    )
    async def start(request: Request, node_id: str) -> CreatedTaskOut:
        """Start a `needs_confirmation` issue (the operator confirms)."""
        intake = on(request)
        if records.get_issue(core, node_id) is None:
            raise HTTPException(404, f"not found: {node_id}")
        return await admit(intake.start_issue(node_id, by="operator", via="api"))

    @router.post(
        "/github-issues/deliver",
        status_code=201,
        responses={**_OFF_409, **_REFUSED_422},
    )
    async def deliver(request: Request, body: GitHubDeliverIn) -> CreatedTaskOut:
        """The manual pick: `owner/repo#N`, `alias#N` or the issue URL of a
        repo with `github_issues: true` (label and assignee not required)."""
        intake = on(request)
        return await admit(
            intake.deliver(body.issue, start=body.start, by="operator", via="api")
        )

    @router.post("/github-issues/poll", responses=_OFF_409)
    async def poll(request: Request) -> GitHubIssuesStatusOut:
        """Poll now (through a backoff, not a rejected login's pause). 409
        while a poll, Start or pick holds the lock: never two at once."""
        intake = on(request)
        if intake.poll_lock.locked():
            raise HTTPException(
                409, "a GitHub issues poll is running; try again shortly"
            )
        await intake.poll_once(force=True)
        return status_out(core, intake)

    @router.post(
        "/github-issues/ops/{op_id}/retry",
        responses={404: {"description": "no such GitHub issue op"}, **_OFF_409},
    )
    async def retry(request: Request, op_id: str) -> GitHubIssueOpOut:
        """A `failed` comment op goes back to `uncertain` with a fresh budget
        (reconciled before it is sent); the job is kicked to run it."""
        intake = on(request)
        try:
            op = GhIssueOutbox(core, config).retry(op_id, by="operator")
        except NotFound as exc:
            raise HTTPException(404, f"not found: {op_id}") from exc
        except OpConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        intake.kick()
        return op_out(op)

    return router
