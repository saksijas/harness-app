"""047 Task 3: the jam API (spec 2026-11-03-jam-design §7).

- `POST /jams {repo, title?}`: a new jam (no run until its first message);
- `GET /jams?repo=&archived=`: the list, newest activity first;
- `GET /jams/{id}`: one jam, its current run and its outputs;
- `POST /jams/{id}/messages {text}`: the operator's message (202);
- `POST /jams/{id}/archive`: stop it, release its checkout, move it to
  Archived (read-only); `POST /jams/{id}/unarchive` brings it back.

The transcript, its stream and Stop are the `/runs/{run_id}/...` endpoints.
404 an unknown jam; 409 archived or its repo gone; 422 an empty or too long
message, an unknown repo. Mounted inside `api_router`, behind its guards.
"""

from collections.abc import Awaitable, Callable
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from switchboard.core.runs import RunManager
from switchboard.core.service import NotFound
from switchboard.jams import distil, service, store
from switchboard.web.jobs_api import JobAcceptedOut, accepted
from switchboard.web.workspace_api import last_line, state_word


class JamOut(BaseModel):
    jam_id: str
    task_id: str
    repo: str
    title: str
    base_sha: str
    created_at: str
    last_active_at: str
    archived_at: str | None


class JamOutputOut(BaseModel):
    output_id: str
    kind: str
    version: int
    title: str
    slug: str
    markdown: str
    status: str
    unformatted: bool
    pr_url: str | None
    branch: str | None
    path: str | None
    created_at: str


class JamChipOut(BaseModel):
    output_id: str
    kind: str
    version: int
    title: str
    status: str
    unformatted: bool
    pr_url: str | None


class JamRowOut(JamOut):
    run_id: str | None
    state: str | None  # the run's state word (workspace_api), None: no run yet
    last_line: str
    outputs: list[JamChipOut]


class JamDetailOut(BaseModel):
    jam: JamOut
    run_id: str | None
    # every run of the jam, oldest first: its stored conversation is their
    # transcripts in this order (GET /runs/{id}/transcript)
    run_ids: list[str]
    state: str | None
    distilling: bool
    outputs: list[JamOutputOut]


class JamIn(BaseModel):
    repo: str = Field(min_length=1, max_length=100)
    title: str | None = Field(default=None, max_length=200)


class JamMessageIn(BaseModel):
    text: str = Field(max_length=service.TEXT_MAX + 1000)
    # 047 Task 5: revising this output (its next version is the answer)
    revising: str | None = Field(default=None, max_length=100)


class JamDistilIn(BaseModel):  # 047 Task 5
    kind: Literal["spec", "note", "roadmap"]


class JamPublishIn(BaseModel):  # 047 Task 7
    version: int = Field(ge=1)
    allow_findings: str | None = Field(default=None, max_length=200)


class JamSendIn(BaseModel):  # 047 Task 7
    version: int = Field(ge=1)


class JamSentOut(BaseModel):
    status: str


def jam_out(j: store.Jam) -> JamOut:
    return JamOut(**{k: getattr(j, k) for k in JamOut.model_fields})


def output_out(o: store.JamOutput) -> JamOutputOut:
    data = {k: getattr(o, k) for k in JamOutputOut.model_fields}
    data["unformatted"] = bool(o.unformatted)
    return JamOutputOut(**data)


def _chip(o: store.JamOutput) -> JamChipOut:
    data = {k: getattr(o, k) for k in JamChipOut.model_fields}
    data["unformatted"] = bool(o.unformatted)
    return JamChipOut(**data)


def jams_router(
    manager: RunManager,
    *,
    engine: Any = None,
    chat: Callable[[str, list[str]], Awaitable[None]] | None = None,
) -> APIRouter:
    core = manager.core
    router = APIRouter()

    def found(jam_id: str) -> store.Jam:
        try:
            return store.get(core, jam_id)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {jam_id}") from exc

    def state_of(jam: store.Jam) -> tuple[str | None, str | None]:
        run = service.current_run(core, jam)
        if run is None:
            return None, None
        pending = core.pending_question_for(run.id) is not None
        return run.id, state_word(run.status, pending, None, quiet_after=10**9)

    @router.post("/jams", status_code=201)
    async def create_jam(body: JamIn) -> JamOut:
        try:
            jam = await service.create(
                manager, repo=body.repo, title=body.title, engine=engine
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return jam_out(jam)

    @router.get("/jams")
    async def list_jams(
        repo: str | None = Query(default=None), archived: bool = False
    ) -> list[JamRowOut]:
        rows = []
        for jam in store.list_jams(core, repo=repo, archived=archived):
            run_id, word = state_of(jam)
            rows.append(
                JamRowOut(
                    **jam_out(jam).model_dump(),
                    run_id=run_id,
                    state=word,
                    last_line=last_line(core, run_id) if run_id else "",
                    outputs=[_chip(o) for o in store.outputs(core, jam.jam_id)],
                )
            )
        return rows

    @router.get("/jams/{jam_id}")
    async def get_jam(jam_id: str) -> JamDetailOut:
        jam = found(jam_id)
        run_id, word = state_of(jam)
        return JamDetailOut(
            jam=jam_out(jam),
            run_id=run_id,
            run_ids=[r.id for r in reversed(core.list_runs(task_id=jam.task_id))],
            state=word,
            distilling=distil.busy(core, jam),
            outputs=[output_out(o) for o in store.outputs(core, jam.jam_id)],
        )

    @router.post("/jams/{jam_id}/messages", status_code=202)
    async def send_message(jam_id: str, body: JamMessageIn) -> JamSentOut:
        jam = found(jam_id)
        if not body.text.strip():
            raise HTTPException(422, "the message is empty")
        if len(body.text.strip()) > service.TEXT_MAX:
            raise HTTPException(
                422, f"the message is over {service.TEXT_MAX} characters"
            )
        try:
            if body.revising is not None:  # 047 Task 5
                await distil.revise(manager, jam.jam_id, body.revising, body.text)
            else:
                await service.send(manager, jam.jam_id, body.text)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return JamSentOut(status="sent")

    # 047 Task 5: distil, versions, download
    @router.post("/jams/{jam_id}/distil", status_code=202)
    async def distil_jam(jam_id: str, body: JamDistilIn) -> JamSentOut:
        jam = found(jam_id)
        try:
            await distil.request(manager, jam.jam_id, body.kind)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return JamSentOut(status="asked")

    def versions_of(jam: store.Jam, output_id: str) -> list[store.JamOutput]:
        rows = store.versions(core, output_id)
        if not rows or rows[0].jam_id != jam.jam_id:
            raise HTTPException(404, f"not found: {output_id}")
        return rows

    @router.get("/jams/{jam_id}/outputs/{output_id}/versions")
    async def output_versions(jam_id: str, output_id: str) -> list[JamOutputOut]:
        return [output_out(o) for o in versions_of(found(jam_id), output_id)]

    @router.get("/jams/{jam_id}/outputs/{output_id}/versions/{version}/download")
    async def download(jam_id: str, output_id: str, version: int) -> Response:
        rows = versions_of(found(jam_id), output_id)
        match = [o for o in rows if o.version == version]
        if not match:
            raise HTTPException(404, f"not found: v{version}")
        o = match[0]
        name = f"{o.slug}-v{o.version}.md"
        return Response(
            content=o.markdown.encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )

    # end 047 Task 5

    # 047 Task 7: publish, send as task, refresh
    @router.post(
        "/jams/{jam_id}/outputs/{output_id}/publish",
        # 075d: with slow_calls_as_jobs on, 202 {job_id}; its result is the JamOutputOut
        responses={202: {"model": JobAcceptedOut}},
    )
    async def publish_output(
        jam_id: str, output_id: str, body: JamPublishIn
    ) -> JamOutputOut:
        """409 detail {code, message} with code `refused` or `findings` (then
        `findings` and `findings_digest`, sent back as `allow_findings`), as
        the plan docs PR's; 502 `failed`. As a job those are the failed job's
        result `{status, detail}`."""
        from switchboard.jams import publish
        from switchboard.workflow import docs_pr

        jam = found(jam_id)
        versions_of(jam, output_id)
        if engine is None:
            raise HTTPException(
                409, {"code": "refused", "message": "This daemon has no engine."}
            )

        async def run() -> JamOutputOut:
            try:
                out = await publish.publish(
                    engine, jam.jam_id, output_id, body.version,
                    allow_findings=body.allow_findings,
                )  # fmt: skip
            except NotFound as exc:
                raise HTTPException(404, f"not found: {exc}") from exc
            except docs_pr.DocsPrNeedsConfirm as exc:
                raise HTTPException(
                    409,
                    {
                        "code": "findings",
                        "message": str(exc),
                        "findings": exc.findings,
                        "findings_digest": exc.digest,
                    },
                ) from exc
            except docs_pr.DocsPrRefused as exc:
                raise HTTPException(
                    409, {"code": "refused", "message": str(exc)}
                ) from exc
            except docs_pr.DocsPrFailed as exc:
                raise HTTPException(
                    502, {"code": "failed", "message": str(exc)}
                ) from exc
            return output_out(out)

        if manager.config.settings.slow_calls_as_jobs:  # 075d
            return accepted(  # type: ignore[return-value]
                core.start_job(
                    "jam.publish", f"{jam.jam_id}:{output_id}:{body.version}", run
                )
            )
        return await run()

    @router.post("/jams/{jam_id}/outputs/{output_id}/send")
    async def send_output(jam_id: str, output_id: str, body: JamSendIn) -> JamOutputOut:
        from switchboard.jams import publish

        jam = found(jam_id)
        versions_of(jam, output_id)
        try:
            out = await publish.send_as_task(
                core, chat, jam.jam_id, output_id, body.version
            )
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return output_out(out)

    @router.post(
        "/jams/{jam_id}/refresh",
        # 075d: with slow_calls_as_jobs on, 202 {job_id}; its result is the JamOut
        responses={202: {"model": JobAcceptedOut}},
    )
    async def refresh_jam(jam_id: str) -> JamOut:
        jam = found(jam_id)

        async def run() -> JamOut:
            try:
                return jam_out(
                    await service.refresh(manager, jam.jam_id, engine=engine)
                )
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc

        if manager.config.settings.slow_calls_as_jobs:  # 075d
            return accepted(  # type: ignore[return-value]
                core.start_job("jam.refresh", jam.jam_id, run)
            )
        return await run()

    # end 047 Task 7

    @router.post("/jams/{jam_id}/archive")
    async def archive_jam(jam_id: str) -> JamOut:
        jam = found(jam_id)
        return jam_out(await service.archive(manager, jam.jam_id))

    @router.post("/jams/{jam_id}/unarchive")
    async def unarchive_jam(jam_id: str) -> JamOut:
        jam = found(jam_id)
        return jam_out(await service.unarchive(manager, jam.jam_id))

    return router
