"""The self-improvement API (P5a Task 2: the bucket list; Task 8 adds more).
Mounted inside `api_router`, so every route has its login and same-origin
guards."""

import asyncio
import sqlite3  # P5a Task 8
from datetime import datetime  # P5a Task 8

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from switchboard.core.runs import RunManager
from switchboard.improve import (  # P5a Tasks 5, 8; asks Task 4: asks
    asks,
    bucket,
    proposals,
    scout,
    store,
)

MAX_BYTES = 200_000  # of UTF-8, not characters


class BucketOut(BaseModel):
    text: str
    etag: str
    added: list[str] = []
    unchanged: int = 0
    removed: list[str] = []
    refused: list[str] = []


class BucketIn(BaseModel):
    text: str
    etag: str  # the etag of the text the operator opened


# P5a Task 5
class PasteIn(BaseModel):
    text: str


class PasteOut(BaseModel):
    added: int


# end P5a Task 5


# P5a Task 8
SUMMARY_MAX = 200
HELPERS = ("miner", "scout", "ux", "asks")  # asks Task 4: asks


# asks Task 4: Make this grant, Core's own offer (never the client's)
class IdeaOfferOut(BaseModel):
    label: str  # "Always allow commands for Builder on app"
    repo: str
    role: str
    kinds: list[str]


class GrantIdeaOut(BaseModel):
    grant_id: str
    text: str  # the grant in plain words ("Bash for Builder runs on app")
    answered: list[str]  # the waiting questions it answered


# end asks Task 4


class FindingOut(BaseModel):
    id: str
    source: str  # miner | scout | paste | ux | agent | asks
    kind: str
    title: str  # cleaned plain text, at most 80 characters
    summary: str  # cleaned plain text, at most 200 characters
    detail: str  # plain text, never markdown or HTML
    est_usd_saved: float | None
    est_minutes_saved: float | None
    state: str  # new | starting | started | done
    task_id: str | None
    needs_confirmation: bool  # prompt and instructions kinds: not measured yet
    confirm_text: str | None
    offer: IdeaOfferOut | None = None  # asks Task 4: Make this grant instead of Start


class SpendOut(BaseModel):
    week_usd: float
    cap_usd: float


# P5a x P2c: named apart from web/models.HelperOut (a helper agent row), so
# the OpenAPI schema keeps one `HelperOut`.
class ImproveHelperOut(BaseModel):
    name: str  # miner | scout | ux | asks
    last_run: datetime | None


class ImproveOut(BaseModel):
    findings: list[FindingOut]
    spend: SpendOut
    helpers: list[ImproveHelperOut]
    enabled: bool


class StartIn(BaseModel):
    # The second yes for an unmeasured idea: separate, explicit, never defaulted
    # to true (a client that sends nothing has not confirmed anything).
    confirm_unmeasured: bool = False


class StartOut(BaseModel):
    task_id: str


def _plain(text: str, limit: int) -> str:
    return " ".join(str(text).split())[:limit]


# asks Task 4
def _offer_out(r: sqlite3.Row) -> IdeaOfferOut | None:
    """The offer Core stored on an asks idea (only Core writes it)."""
    offer = asks.stored_offer(r)
    if offer is None:
        return None
    try:
        return IdeaOfferOut(
            label=_plain(offer["label"], 200), repo=str(offer["repo"]),
            role=str(offer["role"]), kinds=[str(k) for k in offer["kinds"]],
        )  # fmt: skip
    except (KeyError, TypeError, ValueError):
        return None


# end asks Task 4


# end P5a Task 8


def improve_router(manager: RunManager) -> APIRouter:
    router = APIRouter(prefix="/improve")
    core = manager.core
    config = manager.config
    path = bucket.bucket_path(config)
    bucket.cleanup_temp(path)

    @router.get("/bucket", response_model=BucketOut)
    async def get_bucket() -> BucketOut:
        text = await asyncio.to_thread(bucket.read, path)
        return BucketOut(text=text, etag=bucket.etag(text))

    def save(body: BucketIn) -> None:
        if len(body.text.encode("utf-8")) > MAX_BYTES:
            raise HTTPException(422, f"the bucket list is over {MAX_BYTES} bytes")
        with bucket.locked(path):
            if bucket.etag(bucket.read(path)) != body.etag:
                raise HTTPException(
                    409, "the bucket list changed since you opened it"
                )
            bucket.write(path, body.text)

    @router.put("/bucket", response_model=BucketOut)
    async def put_bucket(body: BucketIn) -> BucketOut:
        await asyncio.to_thread(save, body)
        res = bucket.sync(core, config, path)  # the event loop owns the db
        text = bucket.read(path)
        return BucketOut(text=text, etag=bucket.etag(text), **vars(res))

    # P5a Task 5: "Paste ideas" (Grok text) through the same parser as Scout.
    @router.post("/paste", response_model=PasteOut)
    async def paste(body: PasteIn) -> PasteOut:
        if len(body.text.encode("utf-8")) > scout.PASTE_MAX_BYTES:
            raise HTTPException(422, f"over {scout.PASTE_MAX_BYTES} bytes")
        return PasteOut(added=scout.ingest(core, body.text))

    # end P5a Task 5

    # P5a Task 8: the Improve page.
    engine = manager.workflow_guard

    def finding_out(r: sqlite3.Row) -> FindingOut:
        kind = r["kind"]
        unmeasured = kind in proposals.UNMEASURED
        offer = _offer_out(r)  # asks Task 4
        return FindingOut(
            id=r["id"],
            source=r["source"],
            kind=kind,
            title=_plain(r["title"], proposals.TITLE_MAX),
            summary=_plain(r["summary"], SUMMARY_MAX),
            detail=r["detail_md"],
            est_usd_saved=r["est_usd_saved"],
            est_minutes_saved=r["est_minutes_saved"],
            state=r["state"],
            task_id=r["task_id"],
            needs_confirmation=unmeasured,
            confirm_text=proposals.CONFIRM_TEXT if unmeasured else None,
            offer=offer,  # asks Task 4
        )

    @router.get("", response_model=ImproveOut)
    async def get_improve() -> ImproveOut:
        now = core.clock()
        live = ("new", "starting", "started", "done")
        rows = [r for r in store.findings(core.conn) if r["state"] in live]
        helpers = []
        for name in HELPERS:
            stamp = core.get_kv(f"improve.{name}.done")
            try:
                last = datetime.fromisoformat(stamp) if stamp else None
            except ValueError:
                last = None
            helpers.append(ImproveHelperOut(name=name, last_run=last))
        return ImproveOut(
            findings=[finding_out(r) for r in rows],
            spend=SpendOut(
                week_usd=round(store.week_spend(core.conn, store.week_of(now)), 4),
                cap_usd=config.settings.improve.max_usd_per_week,
            ),
            helpers=helpers,
            enabled=config.settings.improve.enabled,
        )

    @router.post(
        "/findings/{finding_id}/start",
        response_model=StartOut,
        responses={
            404: {"description": "no such idea"},
            409: {"description": "not startable, or needs the second confirmation"},
            422: {"description": "admission refused: reason and fix"},
        },
    )
    async def start_finding(finding_id: str, body: StartIn | None = None) -> StartOut:
        from switchboard.web.workflow_api import refusal
        from switchboard.workflow import intake

        if engine is None:
            raise HTTPException(409, "delivery workflows are not running")
        confirm = body.confirm_unmeasured if body else False
        try:
            task_id = await proposals.start_finding(
                core, engine, finding_id, confirm_unmeasured=confirm
            )
        except proposals.NeedsConfirmation as exc:
            raise HTTPException(
                409, {"needs_confirmation": True, "message": str(exc)}
            ) from exc
        except proposals.FindingError as exc:
            code = 404 if str(exc).startswith("no finding") else 409
            raise HTTPException(code, str(exc)) from exc
        except intake.AdmissionRefused as exc:
            raise HTTPException(422, refusal(exc)) from exc
        return StartOut(task_id=task_id)

    @router.post(
        "/findings/{finding_id}/dismiss",
        responses={
            404: {"description": "no such idea"},
            409: {"description": "not dismissable now"},
        },
    )
    async def dismiss_finding(finding_id: str) -> dict[str, bool]:
        try:
            await proposals.dismiss(core, finding_id, engine=engine)
        except proposals.FindingError as exc:
            code = 404 if str(exc).startswith("no finding") else 409
            raise HTTPException(code, str(exc)) from exc
        return {"ok": True}

    # end P5a Task 8

    # asks Task 4: Make this grant. Core recomputes and re-checks the offer
    # (asks.check_offer); the request carries nothing but the idea's id.
    @router.post(
        "/findings/{finding_id}/grant",
        response_model=GrantIdeaOut,
        responses={
            404: {"description": "no such idea"},
            409: {"description": "this idea makes no grant now: the reason"},
        },
    )
    async def grant_finding(finding_id: str) -> GrantIdeaOut:
        try:
            grant, answered = await asks.make_grant(manager, finding_id)
        except asks.NoFinding as exc:
            raise HTTPException(404, str(exc)) from exc
        except asks.GrantRefused as exc:
            raise HTTPException(409, str(exc)) from exc
        return GrantIdeaOut(grant_id=grant.id, text=grant.describe(), answered=answered)

    # end asks Task 4

    return router
