"""087 T8: the doc pages API and the page route (spec §4 R23, R24; §8 R37).

- `GET /api/doc-pages?task_id=` | `?jam_id=` | `?doc_id=`: the docs (newest
  version first) and their pages: state, reason, findings by kind and
  location, and the export allowance with Core's share line.
- `GET /api/doc-pages/{page_id}`: a redirect (307) to the page's own name,
  `/api/doc-pages/{page_id}/{page}.html`, so the pages' relative links
  (`spec.html`, `review.html#d3`) land on the sibling route below.
- `GET /api/doc-pages/{page_id}/{name}.html`: the page named `name` of the
  same doc version as `page_id`. `name` only picks a page kind; the file is
  the sibling row's own (`store.read_verified`: the row's directory, no
  symlink, one link, the sha256 re-checked). Never a path from the request.
- `GET /api/doc-pages/{page_id}/questions.md`: a questions brief's Markdown,
  checked against its own sha256 (`handoff.brief`).
- `POST /api/doc-pages/make {source_kind, source_id, version}`: queue a doc
  version's pages: `failed` and `skipped` rows go back to `queued`, and a
  version with no rows is asked of the job (`handoff.request_make_tx`). 409
  when a page is ready or running, 429 past the day's cap.

Mounted inside `api_router` (its Tailscale login guard), with
`check_same_origin` on every route (a Telegram link is `Sec-Fetch-Site:
none`, allowed). A page is served with the mockups `HEADERS` (a CSP sandbox,
nothing loaded but inline style and data: images and fonts) plus
`base-uri 'none'; form-action 'none'`. 404 for an unknown or unready page (a
withheld page has no file), 410 for a stored copy that changed. With
`doc_pages.enabled` false every route is a 404 (R24), checked per request.
"""

import re
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from switchboard.config import Config, repo_doc_pages
from switchboard.core import plan_keep
from switchboard.core.service import Core
from switchboard.docpages import handoff, leak_scan, render, store
from switchboard.docpages.job import (  # 087 T9
    PAUSED_KEY,
    day_spend,
    version_label,
)
from switchboard.docpages.store import DocPage
from switchboard.web.auth import check_same_origin
from switchboard.web.mockups_api import CSP as MOCKUP_CSP
from switchboard.web.mockups_api import HEADERS as MOCKUP_HEADERS

CSP = f"{MOCKUP_CSP}; base-uri 'none'; form-action 'none'"
HEADERS = {**MOCKUP_HEADERS, "Content-Security-Policy": CSP}
PAGE_ID = r"^dp_[0-9a-f]{12}$"
OFF = "Doc pages are off."
NOT_READY = "No such page, or it is not ready."

PageKind = Literal["briefing", "spec", "review", "questions"]
PageState = Literal["queued", "running", "ready", "failed", "skipped", "withheld"]


class DocPageFindingOut(BaseModel):
    kind: str
    location: str


class DocPageOut(BaseModel):
    id: str
    page: PageKind
    state: PageState
    reason: str | None
    findings: list[DocPageFindingOut]
    finding_kinds: list[str]
    # R36/R37: whether `switchboard doc-pages export` takes it, and why not
    export: bool
    export_refused: str | None
    share: str | None
    share_command: str | None
    url: str | None
    markdown_url: str | None
    ready_at: str | None
    # 087 T9: Core's banner over a soft-flagged brief (kind and place only)
    banner: str | None = None
    # end 087 T9


class DocOut(BaseModel):
    doc_id: str
    source_kind: Literal["plan", "jam"]
    source_id: str
    version: str
    doc_kind: str
    repo: str
    title: str
    created_at: str
    latest: bool
    usd: float
    pages: list[DocPageOut]
    # 087 T9: whether `make` would take this version now (the latest version,
    # nothing ready or running, a failed page or a cap skip to put back)
    makeable: bool = False
    label: str = ""  # "plan v2", "spec v3": the notice's words
    # end 087 T9
    # 087 final fix: the version's spend reached `doc_pages.per_version_usd`;
    # `make` cannot put a page back until the operator raises it
    cap_spent: bool = False


class DocPagesOut(BaseModel):
    docs: list[DocOut]
    # 087 T9: why the job waits (kv `doc_pages.paused`, the Diagrammer
    # persona archived or missing), and whether the source's repo opted in
    paused: str | None = None
    repo_enabled: bool | None = None
    # end 087 T9


class MakePagesIn(BaseModel):
    source_kind: Literal["plan", "jam"]
    source_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    version: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class MakePagesOut(BaseModel):
    doc_id: str
    # the pages put back in the queue; empty with `requested` (no rows yet:
    # the job enqueues them on its next tick)
    queued: list[str]
    requested: bool


def page_out(row: DocPage) -> DocPageOut:
    refused = handoff.export_refusal(row)
    ready = row.state == "ready"
    findings = [
        DocPageFindingOut(
            kind=str(f.get("kind", "")), location=str(f.get("location", ""))
        )
        for f in row.findings
        if isinstance(f, dict)
    ]
    return DocPageOut(
        id=row.id,
        page=row.page,  # type: ignore[arg-type]
        state=row.state,  # type: ignore[arg-type]
        reason=row.reason,
        findings=findings,
        finding_kinds=handoff.finding_kinds(row),
        export=refused is None,
        export_refused=refused,
        share=render.SHARE.format(page_id=row.id) if refused is None else None,
        share_command=render.SHARE_CMD.format(page_id=row.id)
        if refused is None
        else None,
        url=f"/api/doc-pages/{row.id}/{row.page}.html" if ready else None,
        markdown_url=(
            f"/api/doc-pages/{row.id}/questions.md"
            if ready and row.page == "questions"
            else None
        ),
        ready_at=row.ready_at,
        # 087 T9
        banner=_banner(row) if ready and row.page == "questions" else None,
        # end 087 T9
    )


# 087 T9
def _banner(row: DocPage) -> str | None:
    found = [
        leak_scan.Finding(
            kind=str(f.get("kind", "")),
            location=str(f.get("location", "")),
            hard=bool(f.get("hard", False)),
        )
        for f in row.findings
        if isinstance(f, dict)
    ]
    return leak_scan.banner(found) if found else None


def _makeable(g: list[DocPage], latest: bool, cap_spent: bool) -> bool:
    # 087 final fix: a spent version cap answers make with 429, so the
    # button would only fail (usd never goes down)
    if not latest or cap_spent or any(p.state in ("ready", "running") for p in g):
        return False
    return any(handoff.requeueable(p) for p in g)


# end 087 T9


def docs_out(
    conn: sqlite3.Connection, rows: list[DocPage], per_version_usd: float
) -> DocPagesOut:
    groups: dict[str, list[DocPage]] = {}
    for r in rows:
        groups.setdefault(r.doc_id, []).append(r)
    ordered = sorted(
        groups.values(),
        key=lambda g: (min(p.created_at for p in g), g[0].version),
        reverse=True,
    )
    docs = []
    for n, g in enumerate(ordered):
        first = g[0]
        usd = store.version_usd(conn, first)
        cap_spent = usd >= per_version_usd  # 087 final fix
        docs.append(
            DocOut(
                doc_id=first.doc_id,
                source_kind=first.source_kind,  # type: ignore[arg-type]
                source_id=first.source_id,
                version=first.version,
                doc_kind=first.doc_kind,
                repo=first.repo,
                title=first.title,
                created_at=min(p.created_at for p in g),
                latest=n == 0,
                usd=round(usd, 6),
                pages=[
                    page_out(p)
                    for p in sorted(g, key=lambda p: store.PAGES.index(p.page))
                ],
                makeable=_makeable(g, n == 0, cap_spent),  # 087 T9
                cap_spent=cap_spent,  # 087 final fix
            )
        )
    return DocPagesOut(docs=docs)


def doc_pages_router(
    core: Core, config: Callable[[], Config], root: Callable[[], Path]
) -> APIRouter:
    def enabled() -> None:
        if not config().settings.doc_pages.enabled:
            raise HTTPException(404, OFF)

    router = APIRouter(dependencies=[Depends(enabled), Depends(check_same_origin)])

    def ready_row(page_id: str) -> DocPage:
        row = store.get(core.conn, page_id)
        if row is None or row.state != "ready":
            raise HTTPException(404, NOT_READY)
        return row

    def sibling(page_id: str, name: str) -> DocPage:
        row = store.get(core.conn, page_id)
        if row is None or name not in store.PAGES:
            raise HTTPException(404, NOT_READY)
        for s in store.siblings(core.conn, row):
            if s.page == name and s.state == "ready":
                return s
        raise HTTPException(404, NOT_READY)

    def served(data: bytes, media: str, filename: str) -> Response:
        return Response(
            content=data,
            media_type=media,
            headers={
                **HEADERS,
                "Content-Disposition": f'inline; filename="{filename}"',
            },
        )

    @router.get("/doc-pages", responses={404: {"description": "doc pages are off"}})
    async def list_doc_pages(
        task_id: str | None = Query(default=None, max_length=128),
        jam_id: str | None = Query(default=None, max_length=128),
        doc_id: str | None = Query(default=None, max_length=256),
    ) -> DocPagesOut:
        given = [v for v in (task_id, jam_id, doc_id) if v is not None]
        if len(given) != 1:
            raise HTTPException(422, "give exactly one of task_id, jam_id, doc_id")
        conn = core.conn
        if task_id is not None:
            rows = store.for_task(conn, task_id)
            repo = _repo_of(conn, "task", task_id)  # 087 T9
        elif jam_id is not None:
            rows = store.for_jam(conn, jam_id)
            repo = _repo_of(conn, "jam", jam_id)  # 087 T9
        else:
            m = handoff.DOC_ID.fullmatch(doc_id or "")
            if m is None:
                raise HTTPException(422, "not a doc id")
            # every version of that source, so the page can list them
            rows = _rows(
                core, "source_kind = ? AND source_id = ?", (m.group(1), m.group(2))
            )
            # 087 T9
            repo = (
                rows[0].repo
                if rows
                else _repo_of(
                    conn, "task" if m.group(1) == "plan" else "output", m.group(2)
                )
            )
            # end 087 T9
        out = docs_out(conn, rows, config().settings.doc_pages.per_version_usd)
        # 087 T9
        for d in out.docs:
            first = next(r for r in rows if r.doc_id == d.doc_id)
            d.label = version_label(core, first)
        out.paused = core.get_kv(PAUSED_KEY)
        out.repo_enabled = None if repo is None else repo_doc_pages(config(), repo)
        # end 087 T9
        return out

    @router.get(
        "/doc-pages/{page_id}",
        response_class=RedirectResponse,
        status_code=307,
        responses={404: {"description": "unknown, not ready, or doc pages are off"}},
    )
    async def open_doc_page(page_id: str = Depends(_page_id)) -> RedirectResponse:
        row = ready_row(page_id)
        # relative to /api/doc-pages/<id>, built from the row alone
        return RedirectResponse(f"{row.id}/{row.page}.html", status_code=307)

    @router.get(
        "/doc-pages/{page_id}/questions.md",
        response_class=Response,
        responses={
            200: {"content": {"text/markdown": {}}},
            404: {"description": "unknown, not a ready brief, or doc pages are off"},
            410: {"description": "the stored copy is missing or changed"},
        },
    )
    async def doc_page_markdown(page_id: str = Depends(_page_id)) -> Response:
        row = sibling(page_id, "questions")
        meta = handoff.brief(core.conn, row.id)
        if meta is None:
            raise HTTPException(410, "this brief has no stored Markdown")
        try:
            data = store.read_verified(
                core.conn, root(), row, "questions.md", sha256=meta.md_sha256
            )
        except store.Unverified as exc:
            raise HTTPException(410, str(exc)) from exc
        return served(data, "text/markdown; charset=utf-8", "questions.md")

    @router.get(
        "/doc-pages/{page_id}/{name}.html",
        response_class=Response,
        responses={
            200: {"content": {"text/html": {}}},
            404: {"description": "unknown, not ready, or doc pages are off"},
            410: {"description": "the stored copy is missing or changed"},
        },
    )
    async def doc_page(name: str, page_id: str = Depends(_page_id)) -> Response:
        row = sibling(page_id, name)
        try:
            data = store.read_verified(core.conn, root(), row)
        except store.Unverified as exc:
            raise HTTPException(410, str(exc)) from exc
        return served(data, "text/html; charset=utf-8", f"{row.page}.html")

    @router.post(
        "/doc-pages/make",
        status_code=202,
        responses={
            404: {"description": "unknown source version, or doc pages are off"},
            409: {"description": "a page is ready or running, or the repo is off"},
            429: {"description": "past the day's cap"},
        },
    )
    async def make_doc_pages(body: MakePagesIn) -> MakePagesOut:
        cfg = config()
        conn = core.conn
        doc_id = f"{body.source_kind}:{body.source_id}:{body.version}"
        rows = _rows(
            core,
            "source_kind = ? AND source_id = ? AND version = ?",
            (body.source_kind, body.source_id, body.version),
        )
        # a version with rows names its repo; one without must exist
        repo = rows[0].repo if rows else _source_repo(core, cfg, body)
        if repo is None:
            raise HTTPException(404, f"no such {body.source_kind} version")
        if not repo_doc_pages(cfg, repo):
            raise HTTPException(409, f"doc pages are off for the repo {repo}")
        busy = sorted({r.state for r in rows} & {"ready", "running"})
        if busy:
            raise HTTPException(409, f"this version has pages {' and '.join(busy)}")
        if rows:
            source = _rows(
                core,
                "source_kind = ? AND source_id = ?",
                (body.source_kind, body.source_id),
            )
            newest = max(source, key=lambda r: (r.created_at, r.version))
            if newest.version != body.version:
                raise HTTPException(409, "a newer version of this doc has pages")
        now = core.clock()
        # M1: the job's day spend, unmetered estimates included
        if day_spend(core, now) >= cfg.settings.doc_pages.daily_usd:
            raise HTTPException(
                429,
                "today's doc pages cap is spent; pages wait until midnight UTC",
            )
        if (
            rows
            and store.version_usd(conn, rows[0])
            >= cfg.settings.doc_pages.per_version_usd
        ):
            raise HTTPException(429, "this version's doc pages cap is spent")
        with core.tx() as tx:
            if rows:
                return MakePagesOut(
                    doc_id=doc_id, queued=handoff.requeue_tx(tx, rows), requested=False
                )
            handoff.request_make_tx(tx, doc_id, now)
        return MakePagesOut(doc_id=doc_id, queued=[], requested=True)

    return router


def _rows(core: Core, where: str, args: tuple[str, ...]) -> list[DocPage]:
    got = core.conn.execute(f"SELECT id FROM doc_pages WHERE {where}", args).fetchall()
    rows = (store.get(core.conn, str(r["id"])) for r in got)
    return [r for r in rows if r is not None]


# 087 T9
def _repo_of(conn: sqlite3.Connection, kind: str, source_id: str) -> str | None:
    """The repo of a task, a jam or a jam output; None when it is unknown."""
    sql = {
        "task": "SELECT repo FROM tasks WHERE id = ?",
        "jam": "SELECT repo FROM jams WHERE jam_id = ?",
        "output": "SELECT j.repo FROM jam_outputs o JOIN jams j ON j.jam_id = o.jam_id"
        " WHERE o.output_id = ? LIMIT 1",
    }[kind]
    r = conn.execute(sql, (source_id,)).fetchone()
    return None if r is None else str(r["repo"])


# end 087 T9


def _page_id(page_id: str) -> str:
    """The page id in the path, or a 404 (no other text reaches a lookup)."""
    if not re.fullmatch(PAGE_ID, page_id):
        raise HTTPException(404, NOT_READY)
    return page_id


def _source_repo(core: Core, cfg: Config, body: MakePagesIn) -> str | None:
    """The repo of the source version the operator named, or None when that
    version does not exist (a plan's kept copy, a jam output version)."""
    conn = core.conn
    if body.source_kind == "plan":
        t = conn.execute(
            "SELECT repo FROM tasks WHERE id = ?", (body.source_id,)
        ).fetchone()
        if t is None:
            return None
        names = {
            p.name
            for p in plan_keep.list_plans(cfg.settings.db_path.parent, body.source_id)
        }
        return str(t["repo"]) if f"plan-{body.version}.md" in names else None
    if not body.version.isdigit():
        return None
    r = conn.execute(
        "SELECT j.repo FROM jam_outputs o JOIN jams j ON j.jam_id = o.jam_id"
        " WHERE o.output_id = ? AND o.version = ?",
        (body.source_id, int(body.version)),
    ).fetchone()
    return None if r is None else str(r["repo"])
