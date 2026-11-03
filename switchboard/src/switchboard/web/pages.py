from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from switchboard.channels.tool_text import summarize
from switchboard.core.runs import RunClosed, RunManager
from switchboard.core.service import AlreadyAnswered, NotFound
from switchboard.web.answers import form_to_answer
from switchboard.web.api import start_or_409
from switchboard.web.auth import require_login, require_same_origin
from switchboard.workflow import questions as wq  # M4 Task 9

# Jinja2Templates autoescapes .html templates; agent text is untrusted, so
# templates must never use |safe.
TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")
TEMPLATES.env.globals["tool_summary"] = summarize


def pages_router(manager: RunManager, *, dashboard: bool = False) -> APIRouter:
    """The M1 server-rendered pages (the phone fallback). With the dashboard
    built, `/` opens it; the M1 inbox is always at /inbox."""
    core = manager.core
    router = APIRouter(
        include_in_schema=False,
        dependencies=[
            Depends(require_login(manager.config.settings)),
            Depends(require_same_origin),
        ],
    )

    def found(fn: Callable[..., Any], *args: Any) -> Any:
        try:
            return fn(*args)
        except NotFound as exc:
            raise HTTPException(404, "not found") from exc

    def render(
        request: Request, name: str, status: int = 200, **ctx: Any
    ) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(request, name, ctx, status_code=status)

    # Every route is async so sqlite work stays on the event loop thread.

    def inbox_page(request: Request) -> HTMLResponse:
        return render(
            request,
            "inbox.html",
            questions=core.pending_questions(),
            runs=core.list_runs()[:30],
            tasks=core.list_tasks()[:30],
        )

    @router.get("/", response_model=None)
    async def home(request: Request) -> HTMLResponse | RedirectResponse:
        if dashboard:
            return RedirectResponse("/app/", status_code=303)
        return inbox_page(request)

    @router.get("/inbox", response_class=HTMLResponse)
    async def inbox(request: Request) -> HTMLResponse:
        return inbox_page(request)

    def question_page(
        request: Request, q: Any, status: int = 200, error: str | None = None
    ) -> HTMLResponse:
        run = core.get_run(q.run_id)
        context = [
            e for e in core.events_for("run", run.id) if e["kind"] == "run.message"
        ][-5:]
        return render(
            request,
            "question.html",
            status=status,
            q=q,
            run=run,
            task=core.get_task(run.task_id),
            context=context,
            error=error,
        )

    # M4 Task 9: a workflow question has no run; the dashboard answers it
    # (its plan page, its task timeline). This fallback page never does.
    def to_dashboard(q: Any) -> RedirectResponse | None:
        if q.run_id is not None:
            return None
        task = found(wq.task_of, core, q)
        return RedirectResponse(f"/app/tasks/{task.id}", status_code=303)

    # end M4 Task 9

    @router.get("/q/{question_id}", response_model=None)
    async def question(
        request: Request, question_id: str
    ) -> HTMLResponse | RedirectResponse:
        q = found(core.get_question, question_id)
        return to_dashboard(q) or question_page(request, q)  # M4 Task 9

    @router.post("/q/{question_id}")
    async def answer(request: Request, question_id: str) -> Any:
        q = found(core.get_question, question_id)
        if (moved := to_dashboard(q)) is not None:  # M4 Task 9
            return moved
        form = {k: str(v) for k, v in (await request.form()).items()}
        try:
            await manager.answer(question_id, form_to_answer(q, form), via="web")
        except AlreadyAnswered as exc:
            return render(
                request,
                "question.html",
                status=409,
                q=exc.question,
                run=core.get_run(q.run_id),
                task=None,
                context=[],
                error=f"already answered by {exc.question.answered_by} "
                f"via {exc.question.answered_via}",
            )
        except ValueError as exc:
            return question_page(request, q, 422, f"invalid answer: {exc}")
        return RedirectResponse("/", status_code=303)

    @router.get("/run/{run_id}", response_class=HTMLResponse)
    async def run(request: Request, run_id: str) -> HTMLResponse:
        r = found(core.get_run, run_id)
        return render(
            request,
            "run.html",
            run=r,
            task=core.get_task(r.task_id),
            events=core.events_for("run", run_id)[-40:],
            pending=core.pending_question_for(run_id),
        )

    @router.post("/run/{run_id}/send")
    async def send(
        run_id: str,
        text: str = Form(...),
        mode: Literal["queue", "interrupt"] = Form("queue"),
    ) -> RedirectResponse:
        found(core.get_run, run_id)
        try:
            await manager.send(run_id, text, mode)
        except RunClosed as exc:
            raise HTTPException(409, "run is closed") from exc
        return RedirectResponse(f"/run/{run_id}", status_code=303)

    @router.post("/run/{run_id}/stop")
    async def stop(run_id: str) -> RedirectResponse:
        found(core.get_run, run_id)
        await manager.stop(run_id, by="operator")
        return RedirectResponse(f"/run/{run_id}", status_code=303)

    @router.get("/task/{task_id}", response_class=HTMLResponse)
    async def task(request: Request, task_id: str) -> HTMLResponse:
        t = found(core.get_task, task_id)
        return render(
            request,
            "task.html",
            task=t,
            runs=core.list_runs(task_id=task_id),
            events=core.events_for("task", task_id),
        )

    @router.get("/new", response_class=HTMLResponse)
    async def new_form(request: Request) -> HTMLResponse:
        return render(request, "new_task.html", repos=manager.config.repos)

    @router.post("/new")
    async def new(
        title: str = Form(...),
        repo: str = Form(...),
        body: str = Form(""),
        start: str | None = Form(None),
    ) -> RedirectResponse:
        try:
            manager.config.repo(repo)
        except KeyError as exc:
            raise HTTPException(422, "unknown repo") from exc
        if reason := manager.unavailable_reason("claude"):
            raise HTTPException(422, reason)
        task = core.create_task(
            title, repo, body=body, runtime="claude", origin="dashboard"
        )  # repolish Task 24
        if start:
            await start_or_409(manager, task.id)
        return RedirectResponse(f"/task/{task.id}", status_code=303)

    return router
