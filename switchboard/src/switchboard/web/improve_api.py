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
    ladder,  # 033 Task 4
    prefs_store,  # 033 Task 4
    proposals,
    rerank,  # 033 Task 4
    scout,
    signals,  # 033 Task 4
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
    score: float | None = None  # 033 Task 4: the stars adjusted for its kind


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


# 033 Task 4: what Switchboard learned (plain text; sources are row ids)
class PrefOut(BaseModel):
    id: str
    section: str  # rules | facts | patterns | inbox
    text: str
    provenance: str  # operator | core | untrusted
    sources: list[str]  # "kind:ref", e.g. "finding:imp_1"
    core_owned: bool  # Core keeps it up to date until you edit it


class PrefIn(BaseModel):
    section: str = "rules"
    text: str


class PrefEditIn(BaseModel):
    text: str | None = None
    section: str | None = None


class LadderOut(BaseModel):
    category: str  # a proposal kind
    rung: int  # 1 remember | 2 re-rank | 3 propose | 4 earned
    rung_name: str
    decisions: int
    clean: int  # of the decisions in the current window
    earned: bool


# end 033 Task 4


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
    # 033 Task 4
    prefs: list[PrefOut] = []
    prefs_cap: int = 0
    prefs_chars: int = 0
    ladder: list[LadderOut] = []
    auto_start: bool = False
    # end 033 Task 4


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
def _proposal_out(
    r: sqlite3.Row, rates: dict[str, rerank.Rate] | None = None  # 033 Task 4
) -> ProposalOut | None:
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
            score=rerank.row_score(r, rates or {}),  # 033 Task 4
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


# 033 Task 4
def _pref_out(p: prefs_store.Pref) -> PrefOut:
    return PrefOut(
        id=p.id, section=p.section, text=_plain(p.text, prefs_store.LINE_MAX),
        provenance=p.provenance,
        sources=[
            _plain(f"{x.get('kind')}:{x.get('ref')}", 80)
            for x in p.sources if isinstance(x, dict)
        ],
        core_owned=p.key is not None,
    )  # fmt: skip


def _ladder_out(settings: object, sigs: list[signals.Signal]) -> list[LadderOut]:
    window = settings.auto_start_window  # type: ignore[attr-defined]
    needed = settings.auto_start_needed  # type: ignore[attr-defined]
    out = []
    for category, ds in sorted(ladder.decisions(sigs).items()):
        n = ladder.rung(ds, window=window, needed=needed)
        tail = ladder.window_of(ds, window)
        row = LadderOut(
            category=category, rung=n, rung_name=ladder.RUNGS[n],
            decisions=len(ds), clean=sum(d.outcome == "clean" for d in tail),
            earned=n == 4,
        )  # fmt: skip
        out.append(row)
    return out


# end 033 Task 4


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

    def finding_out(
        r: sqlite3.Row, rates: dict[str, rerank.Rate] | None = None  # 033
    ) -> FindingOut:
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
            proposal=_proposal_out(r, rates),  # 032 Task 4; 033 Task 4: rates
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
        # 033 Task 4: ranked for the operator; what was learned and earned
        s = config.settings.improve
        sigs = signals.collect(core.conn, now)
        rates = rerank.kind_rates(sigs)
        # end 033 Task 4
        return ImproveOut(
            findings=[finding_out(r, rates) for r in rows],
            spend=SpendOut(
                week_usd=round(store.week_spend(core.conn, store.week_of(now)), 4),
                cap_usd=config.settings.improve.max_usd_per_week,
            ),
            helpers=helpers,
            enabled=config.settings.improve.enabled,
            studies=[_study_out(r) for r in study_store.rows(core.conn)],  # 032
            # 033 Task 4
            prefs=[_pref_out(p) for p in prefs_store.rows(core.conn)],
            prefs_cap=s.prefs_max_chars,
            prefs_chars=prefs_store.total_chars(core.conn),
            ladder=_ladder_out(s, sigs),
            auto_start=s.auto_start,
            # end 033 Task 4
        )

    # 033 Task 4: the operator sees and edits the preferences memory. A
    # refusal (the guard, the cap, an empty or long line) is a 422 with its
    # reason and writes nothing.
    def _pref_write(fn: object) -> PrefOut:
        try:
            with core.tx():
                got = fn()  # type: ignore[operator]
        except prefs_store.PrefRefused as exc:
            code = 404 if str(exc).startswith("no preference") else 422
            raise HTTPException(code, str(exc)) from exc
        return _pref_out(got)

    @router.post(
        "/prefs",
        response_model=PrefOut,
        responses={422: {"description": "refused: the reason"}},
    )
    async def add_pref(body: PrefIn) -> PrefOut:
        cap = config.settings.improve.prefs_max_chars

        def write() -> prefs_store.Pref:
            pid = prefs_store.add_tx(
                core.conn, section=body.section, text=body.text, cap=cap,
                now=core.clock(),
            )  # fmt: skip
            got = prefs_store.get(core.conn, pid)
            assert got is not None
            return got

        return _pref_write(write)

    @router.put(
        "/prefs/{pref_id}",
        response_model=PrefOut,
        responses={
            404: {"description": "no such line"},
            422: {"description": "refused: the reason"},
        },
    )
    async def edit_pref(pref_id: str, body: PrefEditIn) -> PrefOut:
        cap = config.settings.improve.prefs_max_chars

        def write() -> prefs_store.Pref:
            return prefs_store.edit_tx(
                core.conn, pref_id, text=body.text, section=body.section, cap=cap,
                now=core.clock(),
            )  # fmt: skip

        return _pref_write(write)

    @router.post(
        "/prefs/{pref_id}/keep",
        response_model=PrefOut,
        responses={
            404: {"description": "no such line"},
            422: {"description": "not an Inbox line, or refused"},
        },
    )
    async def keep_pref(pref_id: str) -> PrefOut:
        cap = config.settings.improve.prefs_max_chars
        return _pref_write(
            lambda: prefs_store.keep_tx(core.conn, pref_id, cap=cap, now=core.clock())
        )

    @router.delete("/prefs/{pref_id}", responses={404: {"description": "no such line"}})
    async def delete_pref(pref_id: str) -> dict[str, bool]:
        with core.tx():
            gone = prefs_store.delete_tx(core.conn, pref_id, now=core.clock())
        if not gone:
            raise HTTPException(404, f"no preference {pref_id!r}")
        return {"ok": True}

    # end 033 Task 4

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
