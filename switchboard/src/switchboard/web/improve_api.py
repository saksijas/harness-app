"""The self-improvement API (P5a Task 2: the bucket list; Task 8 adds more).
Mounted inside `api_router`, so every route has its login and same-origin
guards."""

import asyncio
import json  # 032 Task 4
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
    study,  # 032 Task 2
    study_store,  # 032 Task 2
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


# 032 Task 4: a Research Scout proposal (plain text; links are Core-made)
class ProposalOut(BaseModel):
    rating: int  # 1-5 stars
    value: str
    effort: str  # S | M | L
    risk: str  # low | medium | high
    fit: str  # a roadmap item id, or "new"
    why: str
    links: list[str]  # https only; shown as text, never as links
    lands: str
    brief: str  # the draft brief Start carries
    study_url: str | None


class StudyOut(BaseModel):
    id: str
    url: str
    kind: str  # repo | web
    source: str  # chat | discovery | followup
    state: str  # queued | studying | studied | failed
    reason: str | None
    report: str | None
    created_at: datetime
    studied_at: datetime | None


class StudyIn(BaseModel):
    url: str


class StudyQueuedOut(BaseModel):
    id: str
    url: str
    kind: str
    queued: bool  # False: it was already queued or being studied


# end 032 Task 4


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
    proposal: ProposalOut | None = None  # 032 Task 4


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
    studies: list[StudyOut] = []  # 032 Task 4: newest first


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


# 032 Task 4
def _proposal_out(r: sqlite3.Row) -> ProposalOut | None:
    """The proposal Core stored on a study's finding, re-cleaned."""
    try:
        ev = json.loads(r["evidence_json"] or "{}")
        p, st = ev.get("proposal"), ev.get("study") or {}
        if not isinstance(p, dict):
            return None
        return ProposalOut(
            rating=int(p["rating"]), value=_plain(p.get("value", ""), 200),
            effort=str(p.get("effort", "")), risk=str(p.get("risk", "")),
            fit=_plain(p.get("fit", ""), 40), why=_plain(p.get("why", ""), 600),
            links=[x for x in p.get("links") or [] if scout._link(x)],
            lands=_plain(p.get("lands", ""), 200),
            brief=str(p.get("brief", ""))[:4000],
            study_url=scout._link(st.get("url")) if isinstance(st, dict) else None,
        )  # fmt: skip
    except (KeyError, TypeError, ValueError):
        return None


def _study_out(r: sqlite3.Row) -> StudyOut:
    return StudyOut(
        id=r["id"], url=r["url"], kind=r["kind"], source=r["source"],
        state=r["state"], reason=r["reason"], report=r["report"],
        created_at=datetime.fromisoformat(r["created_at"]),
        studied_at=datetime.fromisoformat(r["studied_at"]) if r["studied_at"] else None,
    )  # fmt: skip


# end 032 Task 4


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
            proposal=_proposal_out(r),  # 032 Task 4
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
            studies=[_study_out(r) for r in study_store.rows(core.conn)],  # 032
        )

    # 032 Task 2: "Study a link" (the same queue as chat's queue_study)
    @router.post(
        "/studies",
        response_model=StudyQueuedOut,
        responses={422: {"description": "not a link the Research Scout studies"}},
    )
    async def queue_study(body: StudyIn) -> StudyQueuedOut:
        try:
            got = study.queue(core, body.url, source="chat")
        except study.StudyRefused as exc:
            raise HTTPException(422, str(exc)) from exc
        return StudyQueuedOut(id=got.id, url=got.url, kind=got.kind, queued=got.created)

    # end 032 Task 2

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
