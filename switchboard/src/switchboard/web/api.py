import asyncio
import logging  # repolish final fix (A-m3)
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from switchboard.core import account_state, capacity, mockups, worktrees
from switchboard.core.account_status import account_status  # M3c Task 10
from switchboard.core.agent_setup import EffectiveSetup
from switchboard.core.attachments import MAX_PER_MESSAGE  # attachments Task 2
from switchboard.core.capacity_view import capacity_dicts  # P1 Task 5
from switchboard.core.github import GitHubAuth, Runner, run_cmd  # M3c Task 10
from switchboard.core.health_monitor import HealthMonitor  # M3c Task 10
from switchboard.core.models import ACTIVE_RUN_STATUSES, Event, Run, agent_title
from switchboard.core.persona_resolve import (
    PersonaMismatch,
    choose_for_new_task,
    snapshot_for,
)
from switchboard.core.runs import (
    WORKFLOW_OWNED_MESSAGE,  # M4 Task 8
    CrewLoopRun,  # 088 T17
    PublicationInProgress,  # M4 Task 8
    RunClosed,
    RunManager,
    RuntimeUnavailable,
    WorkspaceBusy,
)
from switchboard.core.service import (  # M4 Task 11b fixes: TaskClosedError
    AlreadyAnswered,
    NotFound,
    TaskClosedError,
)
from switchboard.core.snapshot import OPEN_RUN_STATUSES
from switchboard.inbox import needs_you_count  # repolish Task 14
from switchboard.runtimes.tool_profiles import profile_for  # M4S Task 11
from switchboard.steps import mark_failed_tools, step_dict  # repolish Task 8
from switchboard.web import (
    admin_api,  # 060 self-restart
    agents_api,  # 048 Task 3
    helpers_api,  # P2c Task 7
    jobs_api,  # 075d
    linear_api,  # M4L Task 11
    situation_api,  # 050 Task 2
    transcript_api,  # workspace Task 2
)
from switchboard.web import executor_api as xapi  # M5 Task 9
from switchboard.web import health_api as hapi  # M4R Task 13
from switchboard.web import stack_api as sapi  # M4b Task 12
from switchboard.web import workflow_api as wapi  # M4 Task 17
from switchboard.web.attachments_api import attachment_out  # attachments Task 2
from switchboard.web.auth import (
    check_same_origin,
    require_login,
    require_same_origin,
)
from switchboard.web.github_api import RepoAdds, add_routes  # M3c Task 10
from switchboard.web.github_issues_api import link_out as github_link  # P2b Task 9
from switchboard.web.mockups_api import mockup_out  # mockups Task 4
from switchboard.web.models import (
    AccountOut,
    ActiveRunOut,
    ActivityPage,
    CapacityOut,
    ConversationPage,
    CreatedTaskOut,
    DeliveryPersonasIn,  # M4 Task 17
    EventOut,
    FileChangeOut,
    FilesOut,
    InboxOut,
    MeOut,
    MessageOut,
    OverviewOut,
    PersonaSnapshotOut,
    QuestionOut,
    QueueOut,
    RepoOut,
    RunDetailOut,
    RunEgressOut,  # M4S Task 11
    RunOut,
    SentOut,
    TaskDetailOut,
    TaskOut,
    UsageOut,
    ValidationCommandOut,  # M4 Task 17
)
from switchboard.web.personas_api import error_item, persona_router, setup_out
from switchboard.web.plans_api import docs_pr_of  # Plan docs PR
from switchboard.web.prwatch_api import pr_stack_out  # stacked PRs Task 5
from switchboard.web.prwatch_api import watch_line as prwatch_line  # P2 Task 4
from switchboard.web.stream import EventStreams
from switchboard.web.task_stage import task_out  # P2e Task 3
from switchboard.workflow import deadlines  # 075c
from switchboard.workflow import questions as wq  # M4 Task 9
from switchboard.workflow import records as wf_records  # M4 Task 17

PAGE_MAX = 200


# A task body, a steering message and a chat message share one cap.
MAX_TEXT = 32000

# M3c Task 10: how long "Check now" waits for its probe before answering with
# `checking: true` (the probe goes on; its result lands in Core). A probe can
# queue behind a running full check, each bounded by the monitor's cap.
CHECK_WAIT = 20.0
# M3c Task 10 fixes: a "Check now" within this many seconds of the last probe
# answers from the row (repeated clicks do not hammer the provider).
CHECK_MIN_INTERVAL = 30.0


class NewTask(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    repo: str
    body: str = Field(default="", max_length=MAX_TEXT)
    # None: the persona's runtime (the mode's default persona when no
    # persona_id is given). A runtime the persona does not run on is a 422.
    runtime: Literal["claude", "codex"] | None = None
    mode: Literal["deliver", "plan", "code", "review", "review_stack"] = "code"
    persona_id: str | None = None
    start: bool = False
    queue: bool = False
    # M4 Task 17: a `deliver` task's personas (None: each role's default;
    # `persona_id` stands for the build persona when `build` is unset).
    personas: DeliveryPersonasIn | None = None
    # end M4 Task 17
    # 082 (spec 2026-11-12-082 D7): a ticket preview's choice for a `deliver`
    # task (an issue key, "new" or "none"); None: the judge runs now (when
    # linear.ticket_judge is on)
    ticket: str | None = Field(default=None, min_length=1, max_length=20)
    # end 082
    # PR form (2026-11-23): an existing PR of the repo a `deliver` task
    # continues (#N, alias#N, owner/repo#N or its link): the task opens on the
    # PR's branch with its plan waived, and reads the PR before it builds
    pr: str | None = Field(default=None, min_length=1, max_length=300)
    # end PR form


# 082 (spec 2026-11-12-082 D7): the ticket preview before Start
class TicketPreviewIn(BaseModel):
    repo: str
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=MAX_TEXT)


class TicketRefOut(BaseModel):
    key: str
    title: str
    url: str


class TicketCandidateOut(TicketRefOut):
    score: int
    available: bool
    note: str | None = None


class TicketPreviewOut(BaseModel):
    # off, no_team, linear_down, no_candidates, judged
    state: str
    # an issue key (reuse), "new" (create) or "none" (no ticket)
    choice: str
    reason: str
    confidence: float | None = None
    ticket: TicketRefOut | None = None
    candidates: list[TicketCandidateOut] = []


# end 082


class AnswerBody(BaseModel):
    answer: dict[str, Any]


class SendBody(BaseModel):
    text: str = Field(max_length=MAX_TEXT)
    mode: Literal["queue", "interrupt"] = "queue"


class CloseBody(BaseModel):
    status: Literal["done", "cancelled"]


class ChatBody(BaseModel):
    text: str = Field(max_length=MAX_TEXT)
    # attachments Task 2: staged uploads this message sends (the text may
    # then be empty).
    attachment_ids: list[str] = Field(default=[], max_length=MAX_PER_MESSAGE)
    # 051 Task 3: the session on screen (default: the current one); a
    # different one is made current first (spec §4).
    session: str | None = Field(default=None, max_length=64)


class ReorderBody(BaseModel):
    task_ids: list[str] = Field(max_length=500)


async def refused_request(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """FastAPI's 422 without `input`/`ctx` and with each `msg` capped: a 200 KB
    body must not come back as a 200 KB error."""
    detail = [error_item(e["loc"], e["msg"], e["type"]) for e in exc.errors()]
    return JSONResponse({"detail": detail}, status_code=422)


def install_error_handlers(app: FastAPI) -> None:
    """App-wide (an APIRouter cannot carry exception handlers): every route,
    the API and the M1 form pages alike."""
    app.add_exception_handler(RequestValidationError, refused_request)


# M3c final review
def _without_fix(detail: str | None) -> str | None:
    """The stored health detail without the monitor's own `fix:` command:
    the detail is cut at 300 characters, which can cut that command (a long
    `--config` path), and `fix` already carries the whole one."""
    if not detail:
        return detail
    head = detail.split("; fix:")[0]
    return None if head.lstrip().startswith("fix:") else head


async def start_or_409(manager: RunManager, task_id: str) -> Run | None:
    """Start a task; a refused start (workspace busy, runtime unavailable, a
    persona that cannot serve the mode) is a 409 with the reason, never a 500.
    None: no capacity (a full queue, or every account of the runtime disabled
    or cooling down), so the task was queued instead."""
    try:
        return await manager.start_task(task_id)
    except (WorkspaceBusy, RuntimeUnavailable, PersonaMismatch) as exc:
        raise HTTPException(409, str(exc)) from exc
    # M4 Task 11b fixes (I2): the task closed while it was starting.
    except TaskClosedError as exc:
        raise HTTPException(409, str(exc)) from exc
    # end M4 Task 11b fixes


def event_out(event: Event) -> EventOut:
    return EventOut(**asdict(event), step=step_dict(event))  # repolish Task 8


def api_router(
    manager: RunManager,
    *,
    # attachments Task 2: (text, attachment ids); ValueError: refused ids.
    # 051 Task 3: chat(text, attachment_ids, session=None)
    chat: Callable[..., Awaitable[None]] | None = None,
    streams: EventStreams | None = None,
    # workspace Task 2: the per-run transcript streams' own pool (16 slots
    # when None)
    transcript_streams: EventStreams | None = None,
    # M3c Task 10: None = probing off ("Check now" is a 409) / GitHub not set
    # up (the picker and POST /repos are 409s). `repo_adds` lets the app
    # cancel background clones at shutdown.
    health: HealthMonitor | None = None,
    github: GitHubAuth | None = None,
    gh_runner: Runner = run_cmd,
    repo_adds: RepoAdds | None = None,
    # M3c Task 10 fixes: the `--config <abs dir>` the fix lines name (the
    # CLI's and the health monitor's); None: no flag.
    config_hint: str | None = None,
    # M4 Task 17: the delivery engine (None: the manager's workflow guard,
    # when it is one).
    engine: Any | None = None,
    # M4L Task 11: returns the Linear intake per request (the daemon's
    # `app.state.linear`), None or returning None: Linear is off.
    linear: Callable[[], Any] | None = None,
    # end M4L Task 11
    # 048 Task 4: the Ask model boundary per request (the daemon's
    # `app.state.ask_client`; tests: a fake); None or None returned: a
    # ModelClient on this daemon's config.
    ask_client: Callable[[], Any] | None = None,
    # 083 S2: the daemon's snapshots (the lifespan refreshes them; a set of
    # its own when None) and the Issues page's test seam per call
    snapshots: Any | None = None,
    issues_sources: Callable[[], Any] | None = None,
    # end 083 S2
) -> APIRouter:
    """`chat` records a user_to_orch message and wakes the orchestrator; None
    when the orchestrator is off. The only locks are the Tailscale header and
    the same-origin check (no sign-in: user decision). `streams`: the live
    event stream's limits (defaults when None)."""
    core = manager.core
    settings = manager.config.settings
    live = streams or EventStreams(core)
    run_live = transcript_streams or EventStreams(core, max_streams=16)  # ws T2
    # M3c Task 10 fixes: shutdown (RepoAdds.stop) cancels clones, "Check now"
    # probes and the picker's listing.
    adds = repo_adds if repo_adds is not None else RepoAdds()
    # M4 Task 17
    if engine is None and hasattr(manager.workflow_guard, "waiting_reason"):
        engine = manager.workflow_guard
    # end M4 Task 17
    router = APIRouter(
        dependencies=[
            Depends(require_login(settings)),
            Depends(require_same_origin),
        ]
    )

    def found(fn: Callable[..., Any], *args: Any) -> Any:
        try:
            return fn(*args)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc

    def queued() -> list[TaskOut]:
        # P2e Task 3
        return [TaskOut(**task_out(core, t)) for t in core.list_tasks(("queued",))]

    @router.get("/me")
    async def me(request: Request) -> MeOut:
        # require_login already matched the header against the configured login.
        # Read from the request, not Header(): Tailscale Serve adds it, the
        # browser never sends it, so the schema must not declare it required.
        return MeOut(email=request.headers["tailscale-user-login"], auth_enabled=False)

    @router.get(
        "/events/stream",
        # A GET, but it holds one of a few slots: a cross-site page must not
        # be able to take them (fetch with mode "no-cors").
        dependencies=[Depends(check_same_origin)],
        response_class=StreamingResponse,
        responses={200: {"content": {"text/event-stream": {}}}},
    )
    async def event_stream(
        after: int | None = Query(default=None, ge=0),
        last_event_id: str | None = Header(default=None),
    ) -> StreamingResponse:
        response = await live.open(live.cursor(last_event_id, after))
        if response is None:
            raise HTTPException(
                503, "too many live streams", headers={"Retry-After": "5"}
            )
        return response

    transcript_api.add_routes(router, core, run_live, found)  # workspace Task 2
    agents_api.add_routes(router, manager, run_live, found, ask_client)  # 048
    situation_api.add_routes(router, manager, found)  # 050 Task 2
    admin_api.add_routes(router, manager)  # 060 self-restart
    jobs_api.add_routes(router, core)  # 075d

    # M4 Task 9: a workflow question has no run; it names its task instead.
    def question_out(q: Any) -> QuestionOut:
        extra: dict[str, Any] = {}
        if q.run_id is None and q.workflow_id is not None:
            task = wq.task_of(core, q)
            # M4L final fixes (22): "Linear issue ENG-1" for a Linear task (D3).
            extra = {"task_id": task.id, "task_title": agent_title(task)}
            extra["workflow_kind"] = task.workflow  # M4b final fix 6
        # mockups Task 4
        extra["mockups"] = [mockup_out(m) for m in mockups.for_question(core, q)]
        # end mockups Task 4
        extra["auto_answer_eligible"] = deadlines.eligible(  # 075c
            q, manager.config.settings
        )
        return QuestionOut(**asdict(q), **extra)

    # end M4 Task 9

    @router.get("/inbox")
    async def inbox() -> InboxOut:
        return InboxOut(
            # M4 Task 9: run and workflow questions.
            questions=[question_out(q) for q in core.all_pending_questions()],
            runs=[RunOut(**asdict(r)) for r in core.list_runs()[:50]],
            delivered=wapi.delivered(core),  # M4 Task 17
            stack_reviews=sapi.inbox_items(core),  # M4b Task 12
        )

    # repolish Task 16: the run page's heartbeat, one number.
    def quiet_minutes(run_id: str) -> int | None:
        hb = hapi.run_heartbeat(core, manager.config.settings, run_id)
        return hb.minutes_since_output if hb else None

    # end repolish Task 16

    # repolish final fix (A-m3): an Inbox error never 500s the main poll
    def badge() -> int:
        try:
            return needs_you_count(core, now=core.clock())
        except Exception:
            logging.getLogger(__name__).exception(
                "overview: the needs-you count failed; showing 0"
            )
            return 0

    # end repolish final fix

    @router.get("/overview")
    async def overview() -> OverviewOut:
        last_event_id = core.last_event_id()  # before the reads: no gap
        titles = core.task_titles()  # repolish final fix (A-I1)
        pending = {q.run_id: q.id for q in core.pending_questions()}
        runs = [
            ActiveRunOut(
                **asdict(r),
                title=titles.get(r.task_id, ""),
                latest=(
                    event_out(e) if (e := core.latest_run_activity(r.id)) else None
                ),
                pending_question_id=pending.get(r.id),
                # repolish Task 16
                minutes_since_output=quiet_minutes(r.id),
                # end repolish Task 16
            )
            for r in core.list_runs(statuses=OPEN_RUN_STATUSES)[:50]
        ]
        return OverviewOut(
            queue=queued(),
            drafts=[  # P2e Task 3
                TaskOut(**task_out(core, t)) for t in core.list_tasks(("draft",))[:50]
            ],
            runs=runs,
            pending_questions=len(pending),
            last_event_id=last_event_id,
            # repolish Task 14: the tab badge's count.
            needs_you=badge(),  # repolish final fix (A-m3)
            # end repolish Task 14
        )

    @router.get("/tasks")
    async def tasks() -> list[TaskOut]:
        return [TaskOut(**task_out(core, t)) for t in core.list_tasks()]  # P2e Task 3

    @router.post("/tasks", status_code=201)
    async def create_task(body: NewTask) -> CreatedTaskOut:
        try:
            manager.config.repo(body.repo)
        except KeyError as exc:
            raise HTTPException(422, f"unknown repo {body.repo}") from exc
        # PR form: only a composed task continues an existing PR
        if body.pr is not None and body.mode != "deliver":
            raise HTTPException(
                422, "an existing PR is taken only by the Deliver mode"
            )
        # 031 Task 14: a composed task, admitted through its brief
        if body.mode == "deliver":
            return await create_composed(body)
        # end 031 Task 14
        try:
            persona, runtime = choose_for_new_task(
                core,
                mode=body.mode,
                persona_id=body.persona_id,
                runtime=body.runtime,
                # Prefer a persona whose runtime can run here (P2).
                available={
                    rt for rt in manager.runtimes if not manager.unavailable_reason(rt)
                },
            )
        except PersonaMismatch as exc:
            raise HTTPException(422, str(exc)) from exc
        # The runtime the persona runs on; stored as default_runtime too.
        if reason := manager.unavailable_reason(runtime):
            raise HTTPException(422, reason)
        task = core.create_task(
            body.title,
            body.repo,
            body=body.body,
            runtime=runtime,
            mode=body.mode,
            persona_id=persona.id if persona else None,
            queued=body.queue and not body.start,
            origin="dashboard",  # repolish Task 24
        )
        note = None
        if body.start:
            if await start_or_409(manager, task.id) is None:
                # Queued instead: say why, so the caller does not retry.
                # M3c final review: the operator's skip percent and --config.
                note = capacity.waiting_note(
                    core,
                    runtime,
                    skip_percent=settings.usage_skip_percent,
                    config_hint=config_hint,
                )
        elif body.queue:
            await manager.pump_queue()
        # P2e Task 3
        return CreatedTaskOut(**task_out(core, core.get_task(task.id)), note=note)

    # 031 Task 14: mode deliver is a composed task (B replaces Deliver): the
    # form's brief, started by the operator with one wake (`start`), else a
    # draft its Start button starts. Personas and runtime are the agents'
    # business (the orchestrator spawns them), so they are not taken here.
    async def create_composed(body: NewTask) -> CreatedTaskOut:
        from switchboard.compose import admit
        from switchboard.workflow import intake

        if engine is None:
            raise HTTPException(409, "delivery workflows are not running")
        # 082 (D1, D7): the task's ticket, decided before it starts
        from switchboard.linear import ticket_judge

        judged = linear() if linear is not None else None
        text = body.body or body.title
        # PR form: the PR checked against GitHub first; nothing is written
        # on a refusal. Its task has the PR's ticket already: no judge.
        target = None
        if body.pr is not None:
            from switchboard.workflow import targets

            ref = body.pr.strip().removeprefix("#")
            form = ("dashboard", "operator")
            try:
                parsed = targets.parse({"pr": ref}, engine.config, body.repo)
                if (why := admit.precheck(core, engine.config, repo=body.repo,
                                          goal=text, plan="skip",
                                          form=form)) is not None:  # fmt: skip
                    raise admit.refused(why)
                target = await targets.resolve(engine, body.repo, parsed)
                if (why := admit.precheck(core, engine.config, repo=body.repo,
                                          goal=text, target=target, plan="skip",
                                          form=form)) is not None:  # fmt: skip
                    raise admit.refused(why)
            except intake.AdmissionRefused as exc:
                raise HTTPException(422, wapi.refusal(exc)) from exc
        # end PR form
        # fix round 1: admission's cheap refusals first, so a refused task
        # spends no model call and no Linear read
        if (why := admit.precheck(core, engine.config, repo=body.repo,
                                  goal=text)) is not None:  # fmt: skip
            raise HTTPException(422, wapi.refusal(admit.refused(why)))
        ticket_plan = None
        try:
            if target is None:  # PR form: a PR's task gets no new ticket
                ticket_plan = await ticket_judge.decide_for(
                    judged, repo=body.repo, title=body.title, body=text,
                    choice=body.ticket,
                )  # fmt: skip
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        # end 082
        brief = intake.FormSource().capture(
            title=body.title, repo=body.repo, body=body.body or body.title,
            now=core.clock(),
        )  # fmt: skip
        try:
            # PR form: on the PR's branch, plan waived, a goal that reads it
            pr_args: dict[str, Any] = {}
            if target is not None:
                slug = engine.config.repo(body.repo).github
                url = f"https://github.com/{slug}/pull/{target.pr_number}"
                pr_args = {
                    "target": target, "plan": "skip", "form_waiver": True,
                    "goal": admit.pr_goal(brief, target, url),
                    "wake_line": f"Continue PR #{target.pr_number}: read the PR,"
                                 " then compose it from the goal.",
                }  # fmt: skip
            # end PR form
            admitted = await admit.admit_brief(
                engine, brief, started_by="operator", origin="dashboard",
                via="api", start=body.start, **pr_args,
            )  # fmt: skip
        except intake.AdmissionRefused as exc:
            raise HTTPException(422, wapi.refusal(exc)) from exc
        note = None
        if ticket_plan is not None:  # 082: linked or created, never refused
            got = await ticket_judge.apply_or_note(
                judged, admitted.task.id, ticket_plan, repo=body.repo,
                title=body.title, body=text,
            )  # fmt: skip
            if got["note"] == ticket_judge.APPLY_FAILED:
                note = got["note"]
        return CreatedTaskOut(
            **task_out(core, core.get_task(admitted.task.id)), note=note
        )

    # 082 (spec 2026-11-12-082 D7): read-only; nothing is created
    @router.post("/tasks/ticket-preview")
    async def ticket_preview(body: TicketPreviewIn) -> TicketPreviewOut:
        from switchboard.linear import ticket_judge

        try:
            manager.config.repo(body.repo)
        except KeyError as exc:
            raise HTTPException(422, f"unknown repo {body.repo}") from exc
        got = await ticket_judge.plan(
            linear() if linear is not None else None,
            repo=body.repo, title=body.title, body=body.body or body.title,
        )  # fmt: skip
        return TicketPreviewOut(**got.to_out())

    # end 082

    # end 031 Task 14

    @router.get("/tasks/{task_id}")
    async def task(task_id: str) -> TaskDetailOut:
        t = found(core.get_task, task_id)
        # P2b Task 9: the task's own `github_issue` label is not the detail's
        # `github_issue` block (below); the block replaces it.
        # P2e Task 3: task_out adds stage and next_action.
        fields = {**task_out(core, t), "github_issue": None}
        # end P2b Task 9
        # M4 Task 17: a delivery adds its read model and its workflow's
        # events; a manual task is unchanged (delivery: null).
        wf = wf_records.workflow_for_task(core, task_id)
        # M4b Task 12: a stack review's task links its review (draft or
        # started) and carries no delivery read model (the dashboard would
        # draw a delivery timeline); its workflow's events stay.
        if wf is not None and wf.kind == "review_stack":
            from switchboard.workflow.stack import records as srec

            review = srec.review_for_task(core, task_id)
            return TaskDetailOut(
                **fields,
                runs=[RunOut(**asdict(r)) for r in core.list_runs(task_id=task_id)],
                events=wapi.task_events(core, t, wf),
                stack_review_id=review.id if review else None,
                **helpers_api.detail_extras(core, task_id),  # P2c Task 7
            )
        # end M4b Task 12
        if wf is not None:
            return TaskDetailOut(
                **{k: v for k, v in fields.items() if k != "github_issue"},
                runs=[RunOut(**asdict(r)) for r in core.list_runs(task_id=task_id)],
                events=wapi.task_events(core, t, wf),
                delivery=wapi.delivery_out(core, engine, wf),
                linear=linear_api.link_out(core, task_id),  # M4L Task 11
                pr_watch=prwatch_line(
                    core, task_id, settings=manager.config.settings.pr_watch
                ),  # P2 Task 4; 071: the merge fields
                pr_stack=pr_stack_out(core, task_id),  # stacked PRs Task 5
                github_issue=github_link(core, task_id),  # P2b Task 9
                **helpers_api.detail_extras(core, task_id),  # P2c Task 7
            )
        # end M4 Task 17
        return TaskDetailOut(
            **fields,
            runs=[RunOut(**asdict(r)) for r in core.list_runs(task_id=task_id)],
            events=core.events_for("task", task_id),
            **helpers_api.detail_extras(core, task_id),  # P2c Task 7
            docs_pr=docs_pr_of(core, task_id),  # Plan docs PR
        )

    @router.post("/tasks/{task_id}/queue")
    async def queue_task(task_id: str) -> TaskOut:
        t = found(core.get_task, task_id)
        if t.status != "draft":
            raise HTTPException(409, f"task is {t.status}, not a draft")
        # M4 Task 8: a task its delivery workflow drives is never queued by
        # hand (spec §1.6).
        guard = manager.workflow_guard
        if guard is not None and guard.owns(t):
            raise HTTPException(409, WORKFLOW_OWNED_MESSAGE)
        # end M4 Task 8
        # The runtime the task's persona resolves to, not default_runtime
        # (start_task checks the same one again when the queue reaches it).
        try:
            runtime = snapshot_for(core, t).runtime
        except PersonaMismatch as exc:
            raise HTTPException(422, str(exc)) from exc
        if reason := manager.unavailable_reason(runtime):
            raise HTTPException(422, reason)
        # The same lock start_task applies: refused now, not parked later.
        try:
            manager.check_runtime_lock(
                task_id,
                runtime,
                worktree=manager.manual_lock_path(t),  # M4 Task 8
            )
        except RuntimeUnavailable as exc:
            raise HTTPException(409, str(exc)) from exc
        core.queue_task(task_id)
        await manager.pump_queue()
        return TaskOut(**task_out(core, core.get_task(task_id)))  # P2e Task 3

    @router.post("/tasks/{task_id}/close")
    async def close_task(task_id: str, body: CloseBody) -> TaskOut:
        found(core.get_task, task_id)
        # M4 Task 8: refused while a publication operation is attempted.
        try:
            closed = await manager.close_task(task_id, body.status, by="operator")
        except PublicationInProgress as exc:
            raise HTTPException(409, str(exc)) from exc
        # end M4 Task 8
        return TaskOut(**task_out(core, closed))  # P2e Task 3

    @router.post("/queue/reorder")
    async def reorder_queue(body: ReorderBody) -> QueueOut:
        try:
            core.reorder_queue(body.task_ids)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return QueueOut(queue=queued())

    @router.get("/questions/{question_id}")
    async def question(question_id: str) -> QuestionOut:
        return question_out(found(core.get_question, question_id))  # M4 Task 9

    @router.post("/questions/{question_id}/answer")
    async def answer(question_id: str, body: AnswerBody) -> QuestionOut:
        found(core.get_question, question_id)
        try:
            q = await manager.answer(question_id, body.answer, via="api")
        except AlreadyAnswered as exc:
            raise HTTPException(
                409,
                {
                    "answered_by": exc.question.answered_by,
                    "answered_via": exc.question.answered_via,
                    "status": exc.question.status,
                },
            ) from exc
        # M4 Task 9: an approve naming a replaced plan version (before the
        # generic ValueError -> 422).
        except wq.StaleAnswer as exc:
            raise HTTPException(
                409,
                {
                    "stale": True,
                    "message": "this plan was replaced by a newer version",
                    "latest_plan_output_id": exc.latest,
                },
            ) from exc
        # end M4 Task 9
        except NotFound as exc:  # M4 Task 9: gone between the read and here
            raise HTTPException(404, "not found") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return question_out(q)  # M4 Task 9

    @router.get("/runs/{run_id}")
    async def run(run_id: str) -> RunDetailOut:
        r = found(core.get_run, run_id)
        snap = manager.snapshot_of(r)  # the legacy snapshot for a pre-M3b run
        eff = EffectiveSetup.from_json(r.setup_json) if r.setup_json else None
        data = {
            k: v
            for k, v in asdict(r).items()
            if k not in ("persona_json", "setup_json")
        }
        # M4S Task 11: the tool profile the Claude runtime passes
        # (`spec.tools or profile_for(capability)`) and the run's egress.
        setup = setup_out(eff, snap) if eff else None
        if setup is not None:
            setup.tools = list(snap.tools or profile_for(snap.capability))
            # M4R Task 13 (M4S product review): Codex has no per-tool list
            # (its sandbox and web search off decide), so a Codex run lists
            # none rather than Claude's profile.
            if r.runtime != "claude":
                setup.tools = []
            # end M4R Task 13
            egress = manager.egress_of(run_id)
            setup.egress = RunEgressOut(**egress) if egress else None
        # end M4S Task 11
        return RunDetailOut(
            **data,
            events=core.events_for("run", run_id)[-50:],
            persona=PersonaSnapshotOut(**asdict(snap)),
            setup=setup,
            # M4R Task 13: the heartbeat line (Task 5's snapshot).
            heartbeat=hapi.run_heartbeat(core, manager.config.settings, run_id),
            # end M4R Task 13
            plan=core.latest_run_plan(run_id),  # repolish Task 9
        )

    @router.get("/runs/{run_id}/activity")
    async def run_activity(
        run_id: str,
        before: int | None = Query(default=None, ge=1),
        limit: int = Query(default=100, ge=1, le=PAGE_MAX),
    ) -> ActivityPage:
        found(core.get_run, run_id)
        events = core.run_events(run_id, before=before, limit=limit)
        older = len(events) == limit and events
        return ActivityPage(
            events=[event_out(e) for e in mark_failed_tools(events)],
            next_before=events[0].id if older else None,
        )

    @router.get("/runs/{run_id}/files")
    async def run_files(run_id: str) -> FilesOut:
        r = found(core.get_run, run_id)
        task = core.get_task(r.task_id)
        if not r.branch:
            return FilesOut(base=None, files=[], total=0, error="no branch yet")
        try:
            repo = manager.config.repo(task.repo)
            worktree = Path(r.worktree) if r.worktree else None
            # M4S Task 13: `git diff` against the worktree runs clean filters
            # from .git/config: the laptop guard first (its reason as error).
            sha = await worktrees.guard_git_config(core, repo, manager.config)
            # end M4S Task 13
            # git runs in a worker thread: it touches no database.
            # M4S final fix D: re-checked right before each of its git calls.
            with worktrees.guarded(repo, sha):
                changed = await asyncio.to_thread(
                    worktrees.changed_files, repo, worktree, r.branch
                )
            # end M4S final fix D
        except (KeyError, worktrees.WorktreeError) as exc:
            return FilesOut(base=None, files=[], total=0, error=str(exc)[:500])
        return FilesOut(
            base=changed.base,
            files=[FileChangeOut(**asdict(f)) for f in changed.files],
            total=changed.total,
            error=None,
        )

    @router.post("/runs/{run_id}/send")
    async def send(run_id: str, body: SendBody) -> SentOut:
        found(core.get_run, run_id)
        # workspace Task 7: a composed agent's current run goes through
        # compose_agents.message (an ended agent is refused, an opening run
        # holds it), as the operator's own message
        from switchboard.compose import agents as compose_agents
        from switchboard.compose import records as compose_records

        agent = compose_records.agent_for_run(core, run_id)
        if agent is not None:
            try:
                await compose_agents.message(
                    manager, core, agent.agent_id, body.text, body.mode,
                    source="operator",
                )  # fmt: skip
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            except RunClosed as exc:
                raise HTTPException(409, "run is closed") from exc
            return SentOut(status="sent")
        # end workspace Task 7
        try:
            await manager.send(run_id, body.text, body.mode)
        # 088 T17
        except CrewLoopRun as exc:
            raise HTTPException(409, "A crew loop takes no messages.") from exc
        # end 088 T17
        except RunClosed as exc:
            raise HTTPException(409, "run is closed") from exc
        return SentOut(status="sent")

    @router.post("/runs/{run_id}/interrupt")
    async def interrupt(run_id: str) -> RunOut:
        found(core.get_run, run_id)
        # 088 T18: a crew loop's run is never steered (as send, T17)
        from switchboard.core import crew_loops

        if crew_loops.is_loop_run(core, run_id):
            raise HTTPException(409, "A crew loop takes no messages.")
        # end 088 T18
        try:
            await manager.interrupt(run_id)
        except RunClosed as exc:
            raise HTTPException(409, "run is not running") from exc
        return RunOut(**asdict(core.get_run(run_id)))

    @router.post("/runs/{run_id}/stop")
    async def stop(run_id: str) -> RunOut:
        found(core.get_run, run_id)
        return RunOut(**asdict(await manager.stop(run_id, by="operator")))

    @router.get("/conversation")
    async def conversation(
        before: str | None = None,
        limit: int = Query(default=50, ge=1, le=PAGE_MAX),
        session: str | None = None,  # 051 Task 3: default the current one
    ) -> ConversationPage:
        # 051 Task 3
        from switchboard.core import chat_sessions

        try:
            sid = (
                chat_sessions.get(core, session).id
                if session is not None
                else chat_sessions.current(core).id
            )
            messages = core.conversation(before=before, limit=limit, session=sid)
            # end 051 Task 3
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc
        # attachments Task 2: every message's files in one query.
        files = core.attachments_for([m.id for m in messages])
        return ConversationPage(
            messages=[
                MessageOut(
                    **_message(m),
                    attachments=[attachment_out(a) for a in files.get(m.id, [])],
                )
                for m in messages
            ],
            next_before=messages[0].id if len(messages) == limit else None,
            orchestrator_on=chat is not None,
        )

    @router.post("/chat", status_code=202)
    async def chat_route(body: ChatBody) -> SentOut:
        if chat is None:
            raise HTTPException(409, "the orchestrator is off")
        text = body.text.strip()
        if not text and not body.attachment_ids:  # attachments Task 2
            raise HTTPException(422, "text is empty")
        try:
            # 051 Task 3: the session on screen
            await chat(text, list(body.attachment_ids), session=body.session)
        except NotFound as exc:  # 051 Task 3: an unknown session
            raise HTTPException(404, f"not found: {exc}") from exc
        except ValueError as exc:  # attachments Task 2: an id refused
            raise HTTPException(422, str(exc)) from exc
        return SentOut(status="queued")

    # M3c Task 10: account health, status and "Check now".
    checks: dict[str, asyncio.Task[Any]] = {}

    def checking(alias: str) -> bool:
        task = checks.get(alias)
        return task is not None and not task.done()

    def account_rows() -> list[AccountOut]:
        active = {a.alias: a.active_runs for a in core.list_accounts()}
        now = core.clock()
        rows = []
        # M3c final review: configured accounts only, like `switchboard
        # account list` (a removed alias's fix would refuse it).
        configured = {a.alias for a in manager.config.accounts}
        for s in account_state.list_states(core):
            if s.alias not in configured:
                continue
            status = account_status(s, now, config_hint)  # M3c Task 10 fixes
            rows.append(
                AccountOut(
                    alias=s.alias,
                    provider=s.provider,
                    max_runs=s.max_runs,
                    cooldown_until=s.cooldown_until,
                    # Switched on: what capacity.has_usable_account counts.
                    usable=s.usable
                    and not s.disabled
                    and s.health not in (*capacity.FLAGGED_HEALTH, "auth"),
                    active_runs=active.get(s.alias, 0),
                    status=status.label,
                    fix=status.fix,
                    fix_warning=status.warning,  # M3c Task 10 fixes
                    health=s.health,
                    health_detail=_without_fix(s.health_detail),  # final review
                    health_at=s.health_at,
                    disabled=s.disabled,
                    cooldown_kind=s.cooldown_kind,
                    cooldown_reason=s.cooldown_reason,
                    fingerprint=(s.fingerprint or "")[:8] or None,
                    email=account_state.email_of(core, s.alias),  # account emails
                    usage=[
                        UsageOut(
                            kind=w.kind,
                            used_percent=w.used_percent,
                            resets_at=_utc(w.resets_at),
                        )
                        for w in s.usage
                    ],
                    usage_at=s.usage_at,
                    checking=checking(s.alias),
                )
            )
        return rows

    def orchestrator_account() -> str | None:
        from switchboard.orchestrator.account import ACCOUNT_KEY

        try:
            return core.get_kv(ACCOUNT_KEY) or (
                manager.config.orchestrator_account_config().alias
            )
        except KeyError:
            return None

    @router.get("/accounts")
    async def accounts() -> CapacityOut:
        return CapacityOut(
            accounts=account_rows(),
            capacity=capacity_dicts(core, core.clock()),  # P1 Task 5
            max_concurrent_runs=settings.max_concurrent_runs,
            active_runs=len(core.list_runs(statuses=ACTIVE_RUN_STATUSES)),
            orchestrator_account=orchestrator_account() if chat is not None else None,
        )

    @router.post(
        "/accounts/{alias}/check",
        responses={404: {}, 409: {"description": "probing off / not configured"}},
    )
    async def check_account(alias: str) -> AccountOut:
        """Probe one account now through the health monitor (its rules, caps
        and notices). Answers within CHECK_WAIT: with the result, or with
        `checking: true` while the probe is still queued or running (GET
        /accounts and the live stream show the result when it lands). A
        second request for the same account joins the probe in flight."""
        if alias not in {a.alias for a in core.list_accounts()}:
            raise HTTPException(404, f"not found: {alias}")
        if health is None:
            raise HTTPException(409, "health checks are off in this build")
        if alias not in {a.alias for a in health.accounts}:
            raise HTTPException(
                409, f"{alias} is not in accounts.yaml; it cannot be checked"
            )
        task = checks.get(alias)
        if task is None or task.done():
            # M3c Task 10 fixes: probed moments ago: answer from the row.
            if _recent(account_state.get_state(core, alias).health_at, core):
                return next(a for a in account_rows() if a.alias == alias)
            # pump=True: a recovered account starts the tasks waiting for it.
            task = checks[alias] = asyncio.create_task(health.check({alias}))
            adds.track(task)  # M3c Task 10 fixes: cancelled at shutdown
        # asyncio.wait never cancels the probe; a client that goes away
        # leaves it running too.
        await asyncio.wait({task}, timeout=CHECK_WAIT)
        return next(a for a in account_rows() if a.alias == alias)

    # end M3c Task 10

    @router.get("/repos")
    async def repos() -> list[RepoOut]:
        return [
            RepoOut(
                alias=r.alias,
                default_branch=r.default_branch,
                roles=dict(r.roles),
                allow_mcp=r.allow_mcp,
                # M4 Task 17: the delivery settings.
                github=r.github,
                validation=(
                    None
                    if r.validation is None
                    else [
                        ValidationCommandOut(
                            name=c.name,
                            run=list(c.run),
                            cwd=c.cwd,
                            required=c.required,
                            network=c.network,
                            timeout_seconds=c.timeout_seconds,
                        )
                        for c in r.validation.commands
                    ]
                ),
                macos_network=bool(r.validation and r.validation.macos_network),
                checklist=r.review.checklist,
                publish_draft=r.publish.draft,
                # end M4 Task 17
                # M4L final fixes (8): the Linear mapping (plain text).
                linear_team=r.linear_team,
                linear_project=r.linear_project,
            )
            for r in manager.config.repos
        ]

    router.include_router(persona_router(manager))
    router.include_router(wapi.workflow_router(manager, engine))  # M4 Task 17
    router.include_router(linear_api.linear_router(manager, linear))  # M4L Task 11
    router.include_router(sapi.stack_router(manager, engine))  # M4b Task 12
    router.include_router(hapi.health_router(manager))  # M4R Task 13
    from switchboard.web.plans_api import plans_router  # keep-plans

    router.include_router(plans_router(manager, engine))  # Plan docs PR: engine
    # M5 Task 9
    router.include_router(xapi.executor_router(manager, engine))
    # end M5 Task 9
    # yolo mode: permission grants
    from switchboard.web.grants_api import grants_router

    router.include_router(grants_router(manager))
    # end yolo mode
    # chat approvals: approval cards in the orchestrator chat
    from switchboard.web.approvals_api import approvals_router

    router.include_router(approvals_router(manager))
    # end chat approvals
    # repolish Task 14: the one Inbox's items, snooze, clear and restore.
    from switchboard.web.inbox_api import inbox_router

    router.include_router(inbox_router(core))
    # end repolish Task 14
    # Pair Task 5: the task view's ack is in attention_api, mounted by app.py.
    # P2e Task 5: Home and the Tasks list.
    from switchboard.web.home_api import home_router

    router.include_router(home_router(core))
    # end P2e Task 5
    # 034 Task 3: the gate checklist and the interrupt counter
    from switchboard.web.gate_api import gate_router

    router.include_router(gate_router(core))
    # end 034 Task 3
    # 077 Task 11: the PR reviews page (read-only)
    from switchboard.web.pr_reviews_api import pr_reviews_router

    router.include_router(
        pr_reviews_router(
            core,
            manager.config.config_dir,
            # 077 F2: the daemon's reviewer (app.py), read per request
            lambda: getattr(manager, "pr_reviewer", None),
        )
    )
    # end 077 Task 11
    # 052 Task 4: Home's Fleet section (crew's drain, stop-all, captain queue)
    from switchboard.web.crew_api import crew_router

    router.include_router(crew_router(manager))
    # end 052 Task 4
    # 088 T15: the hosted crew loops' pause, stop and resume
    from switchboard.web.crew_host_api import crew_host_router

    router.include_router(crew_host_router(manager))
    # end 088 T15
    # 088 T8: the Crew desk (the platform repo's crew asks)
    from switchboard.web.crew_platform_api import crew_platform_router

    router.include_router(crew_platform_router(manager))
    # end 088 T8
    # 054 Task 5: the scorecard and the knobs
    from switchboard.web.protocol_api import protocol_router

    router.include_router(protocol_router(manager))
    # end 054 Task 5
    # 056 Task 5: token spend, the caps' hold and the budget mode
    from switchboard.web.spend_api import spend_router

    router.include_router(spend_router(manager))
    # 013 Task 4: a composed plan's tasks
    from switchboard.web.plan_api import plan_router

    router.include_router(plan_router(manager))
    # end 013 Task 4
    # end 056 Task 5
    # review-outcome learning Task 3: the week's brief (Home's card)
    from switchboard.web.review_learning_api import review_learning_router

    router.include_router(review_learning_router(manager))
    # end review-outcome learning Task 3
    # Pair Task 24: Chat's Decisions tab and Settings -> Integrations.
    from switchboard.web.decisions_api import decisions_router
    from switchboard.web.integrations_api import integrations_router

    router.include_router(decisions_router(core))
    # 083 S2: the GitHub rows are a snapshot the daemon refreshes
    from switchboard.web.snapshots import Snapshots

    snaps = snapshots if snapshots is not None else Snapshots()
    router.include_router(integrations_router(manager, github, gh_runner, snaps))
    # end Pair Task 24
    # Pair Task 16: the shared task card (GET /api/tasks/{id}/card).
    from switchboard.web.cards import cards_router

    router.include_router(cards_router(core, lambda: manager.config))
    # end Pair Task 16
    # 031 Task 2: a composed task's notebook (GET /api/tasks/{id}/notebook).
    from switchboard.web.compose_api import compose_router

    router.include_router(compose_router(core))
    # end 031 Task 2
    # 069 Task 4: Reopen a review finding the loop guard declined
    from switchboard.web.review_guard_api import review_guard_router

    router.include_router(review_guard_router(manager))
    # end 069 Task 4
    # Pair Task 17: Home as a board (GET /api/board).
    from switchboard.web.board_api import board_router

    router.include_router(board_router(core, lambda: manager.config))
    # end Pair Task 17
    # Pair Task 21: the Feed (GET /api/feed, GET /api/feed/unread).
    from switchboard.web.feed_api import feed_router

    router.include_router(feed_router(core, lambda: manager.config))
    # end Pair Task 21
    # Pair Task 23: the Worktrees page (GET /api/worktrees, POST .../cleanup).
    from switchboard.web.worktrees_api import worktrees_router

    router.include_router(worktrees_router(manager, getattr(engine, "hooks", None)))
    # end Pair Task 23
    # workspace Task 3: the workspace tree (GET /api/workspace/tree).
    from switchboard.web.workspace_api import workspace_router

    # workspace Task 7: the engine, for Take over and Hand back
    router.include_router(workspace_router(manager, engine=engine))
    # end workspace Task 3
    # 047 Task 3: jams (POST/GET /api/jams, messages, archive)
    from switchboard.web.jams_api import jams_router

    router.include_router(jams_router(manager, engine=engine, chat=chat))
    # end 047 Task 3
    # workspace Task 8: the worktree panel (GET /api/worktrees/detail, /diff).
    from switchboard.web.worktree_detail_api import worktree_detail_router

    router.include_router(
        worktree_detail_router(manager, github=github, gh_runner=gh_runner)
    )
    # end workspace Task 8
    # P1 Task 10: the work report and the digest.
    from switchboard.web.report_api import report_router

    router.include_router(report_router(core))
    # end P1 Task 10
    # P2 Task 4: the PR watcher's API.
    from switchboard.web.prwatch_api import prwatch_router

    router.include_router(
        prwatch_router(core, engine, lambda: manager.config.settings.pr_watch)
    )
    # end P2 Task 4
    # P2b Task 9: the GitHub issues intake's API (its intake is read per
    # request from `app.state.github_issues`; 409 while it is off).
    from switchboard.web.github_issues_api import github_issues_router

    router.include_router(github_issues_router(core, manager.config))
    # end P2b Task 9
    # Pair Task 22: the Issues page; Start work is the chat message.
    from switchboard.web.issues_api import issues_router

    router.include_router(
        issues_router(
            core,
            lambda: manager.config,
            chat,
            github=lambda: github,
            gh_runner=gh_runner,
            linear=linear,
            snapshots=snaps,  # 083 S2
            sources_override=issues_sources,  # 083 S2
        )
    )
    # end Pair Task 22
    # 090 Task 1: the My PRs page's snapshot and read API
    from switchboard.web.my_prs_api import my_prs_router

    router.include_router(
        my_prs_router(
            core,
            lambda: manager.config,
            github=lambda: github,
            gh_runner=gh_runner,
            snapshots=snaps,
        )
    )
    # end 090 Task 1
    # P2c Task 7: helper requests on the task page, proposals' Start/Dismiss.
    router.include_router(
        helpers_api.helpers_router(
            core, engine, lambda: manager.config.settings.helpers
        )
    )
    # end P2c Task 7
    # attachments Task 2: the chat's file uploads.
    from switchboard.web.attachments_api import attachments_router

    router.include_router(attachments_router(core, lambda: settings.attachments_dir))
    # end attachments Task 2
    # mockups Task 4: the design mockups on question and plan cards.
    from switchboard.web.mockups_api import mockups_router

    router.include_router(mockups_router(core, lambda: settings.mockups_dir))
    # end mockups Task 4
    # 087 T8: doc pages (always mounted so the schema has them; every route
    # is a 404 while `doc_pages.enabled` is false, checked per request)
    from switchboard.web.doc_pages_api import doc_pages_router

    router.include_router(
        doc_pages_router(
            core,
            lambda: manager.config,
            lambda: manager.config.settings.doc_pages_dir,
        )
    )
    # end 087 T8
    # P5a Task 2: the bucket list.
    from switchboard.web.improve_api import improve_router

    router.include_router(improve_router(manager))
    # end P5a Task 2
    # 086 T7: the notification monitor (GET /notify/health, POST /notify/test)
    from switchboard.web.notify_api import notify_router

    def telegram_on() -> bool:
        return bool(getattr(manager, "telegram_configured", False))

    router.include_router(notify_router(core, telegram_on))
    # end 086 T7
    # 086 T8: web push subscriptions (404 while push is off)
    from switchboard.web.push_api import push_router

    router.include_router(push_router(core))
    # end 086 T8
    # M3c Task 10: the GitHub repo picker and POST /repos (always mounted, so
    # the schema has them; 409 when GitHub is not set up).
    add_routes(router, manager, github, gh_runner, adds)
    # M3c github login: GET /api/github (signed in or the CLI command to run).
    from switchboard.web.github_status import add_status_route

    add_status_route(router, manager.config, github, gh_runner, config_hint)
    # end M3c github login
    return router


# M3c Task 10
def _recent(health_at: str | None, core: Any) -> bool:
    """Whether the last probe is younger than CHECK_MIN_INTERVAL."""
    if not health_at:
        return False
    try:
        at = datetime.fromisoformat(health_at)
    except ValueError:
        return False
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    age = (core.clock() - at).total_seconds()
    return 0 <= age < CHECK_MIN_INTERVAL


def _utc(when: Any) -> str | None:
    """A usage reset time as UTC ISO; None when absent or naive (unknown
    offset)."""
    if when is None or when.tzinfo is None:
        return None
    return account_state.utc_iso(when)


# end M3c Task 10


def _message(message: Any) -> dict[str, Any]:
    data = asdict(message)
    data.pop("external_id", None)
    return data
