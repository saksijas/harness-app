"""The stack-review API (M4b spec §2, §8, §10; plan Task 12).

Mounted inside `api_router` (its Tailscale + same-origin guards). Every
route is `async def`: SQLite is read and written on the event loop only;
GitHub is reached only by the intake (Task 11, read-only) and by
`freshness.refresh` (`gh pr view`), awaited on the loop.

- Refusals are `StackRefused.to_detail()` (`kind`, `reason`, `fix`,
  `suggested_order`): 409 for `CONFLICT_KINDS` (`not_draft`, `running`),
  404 for `not_found`, 422 for every other kind. A malformed body is the
  app's trimmed 422.
- A read refreshes the snapshot's freshness first (Task 10: cached
  `freshness_cache_seconds`, never while the review runs); "Check now"
  forces it (still spaced `check_min_seconds`). One refresh per snapshot at
  a time, so two concurrent reads make at most one round of `gh pr view`.
  A `?snapshot=` of another review is a 404 before anything reaches GitHub.
- Responses are built from rows (no git at request time). Untrusted text
  (PR titles, findings, notes) is returned as data, never as markup; every
  URL is built here with Task 8's builders (`https://github.com/<slug>/...`
  from the validated slug, an integer or a SHA), never taken from GitHub or
  an agent.
- The export is Task 8's `render_markdown` as `text/markdown`.
"""

import asyncio
from collections.abc import Callable, Coroutine
from datetime import timedelta
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute

from switchboard.core.service import Core, NotFound
from switchboard.core.store import iso
from switchboard.web import workflow_api as wapi
from switchboard.web.auth import check_same_origin
from switchboard.web.models import StackReviewItemOut, StackSnapshotSummaryOut
from switchboard.web.stack_models import (
    NewStackReviewIn,
    StackCombinedOut,
    StackCommitOut,
    StackFileOut,
    StackFindingDetailsOut,
    StackFindingOut,
    StackPrOut,
    StackPrRefOut,
    StackRefusedOut,
    StackReviewOut,
    StackSnapshotOut,
)
from switchboard.workflow import records
from switchboard.workflow.graph import observe  # M5 Task 9
from switchboard.workflow.stack import export, freshness
from switchboard.workflow.stack import records as srec
from switchboard.workflow.stack.types import (
    CONFLICT_KINDS,
    FindingRow,
    SnapshotPrRow,
    SnapshotRow,
    StackRefused,
    StackReviewRow,
    StackView,
)

if TYPE_CHECKING:
    from switchboard.core.runs import RunManager
    from switchboard.workflow.engine import DeliveryEngine

LIST_MAX = 200
INBOX_DAYS = 7
OFF = "stack reviews are not running"
_WAITING = ("active", "waiting_operator")  # waiting_reason only then (M4)

_REFUSED: dict[int | str, dict[str, Any]] = {
    404: {"model": StackRefusedOut, "description": "no such stack review"},
    409: {
        "model": StackRefusedOut,
        "description": "not a draft or a review is running (detail: the "
        "refusal); stack reviews off (detail: a string)",
    },
    422: {
        "model": StackRefusedOut,
        "description": "refused: kind, reason, fix, suggested_order (a malformed "
        "body: the request-validation list)",
    },
}
_NOT_FOUND = {
    404: {"model": StackRefusedOut, "description": "no such stack review or snapshot"}
}


def refused(exc: StackRefused) -> HTTPException:
    if exc.kind in CONFLICT_KINDS:
        status = 409
    elif exc.kind == "not_found":
        status = 404
    else:
        status = 422
    return HTTPException(status, exc.to_detail())


# M4b final fix 9: every stack API error is `{detail: {kind, reason, fix,
# suggested_order}}`, so the dashboard shows the reason and the way out.
def error(
    status: int, kind: str, reason: str, fix: str, headers: dict | None = None
) -> HTTPException:
    detail = {"kind": kind, "reason": reason, "fix": fix, "suggested_order": None}
    return HTTPException(status, detail, headers=headers)


def not_found(what: str) -> HTTPException:
    return error(
        404,
        "not_found",
        f"not found: {what}",
        "open the stack review list and pick one",
    )


MAX_REASON = 1000


class StackRoute(APIRoute):
    """A malformed stack request (body or query) is the refusal shape too
    (`bad_request`), trimmed like the app's own 422 (no input echoed)."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Any]]:
        handler = super().get_route_handler()

        async def route(request: Request) -> Any:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                parts = []
                for e in exc.errors()[:5]:
                    where = ".".join(str(x) for x in e.get("loc", ())[1:]) or "request"
                    parts.append(f"{where}: {str(e.get('msg', ''))[:200]}")
                detail = {
                    "kind": "bad_request",
                    "reason": "; ".join(parts)[:MAX_REASON] or "a malformed request",
                    "fix": "send at most 40 GitHub pull request links, bottom first",
                    "suggested_order": None,
                }
                return JSONResponse({"detail": detail}, status_code=422)

        return route


# --- shaping ------------------------------------------------------------------


def _details(f: FindingRow) -> StackFindingDetailsOut:
    b = f.body if f.kind == "packet" and isinstance(f.body, dict) else {}

    def text(key: str) -> str | None:
        v = b.get(key)
        return str(v) if v is not None else None

    return StackFindingDetailsOut(
        evidence=text("evidence"),
        acceptance_criterion=text("acceptance_criterion"),
        required_correction=text("required_correction"),
        required_tests=[str(t) for t in b.get("required_tests") or []],
    )


def finding_out(slug: str, f: FindingRow) -> StackFindingOut:
    return StackFindingOut(
        id=f.id,
        ref=f.ref,
        kind=f.kind,
        scope=f.scope,
        pr_number=f.pr_number,
        prs=[int(n) for n in f.prs],
        commit_sha=f.commit_sha,
        reviewed_sha=f.reviewed_sha,
        severity=f.severity,
        file=f.file,
        line_start=f.line_start,
        line_end=f.line_end,
        summary_plain=f.summary_plain,
        details=_details(f),
        permalink=export.finding_permalink(slug, f),
        commit_url=export.commit_link(slug, f.commit_sha) if f.commit_sha else None,
    )


def _pr_out(
    slug: str,
    p: SnapshotPrRow,
    view: StackView,
    found: list[StackFindingOut],
    notes: list[StackFindingOut],
) -> StackPrOut:
    verdict = next(
        (
            v
            for v in reversed(view.verdicts)
            if v.scope == "pr" and v.pr_number == p.number
        ),
        None,
    )
    return StackPrOut(
        position=p.position,
        number=p.number,
        url=export.pull_link(slug, p.number),
        title=p.title,
        author=p.author,
        state=p.state,
        is_draft=p.is_draft,
        is_cross_repo=p.is_cross_repo,
        base_ref=p.base_ref,
        base_sha=p.base_sha,
        head_ref=p.head_ref,
        head_sha=p.head_sha,
        diff_base_sha=p.diff_base_sha,
        compare_url=export.compare_link(slug, p.diff_base_sha, p.head_sha),
        commits=[
            StackCommitOut(
                sha=c.sha, subject=c.subject, url=export.commit_link(slug, c.sha)
            )
            for c in p.commits
        ],
        commits_total=p.commits_total,
        files=[
            StackFileOut(
                path=str(f.get("path", "")),
                added=f.get("added"),
                deleted=f.get("deleted"),
            )
            for f in p.files
        ],
        files_total=p.files_total,
        insertions=p.insertions,
        deletions=p.deletions,
        agent_config_paths=list(p.agent_config_paths),
        step_state=view.step_states.get(f"pr:{p.number}"),
        verdict=verdict.verdict if verdict else None,
        summary_plain=verdict.summary_plain if verdict else None,
        findings=found,
        notes=notes,
    )


def _snapshot_out(
    core: Core, engine: "DeliveryEngine | None", view: StackView
) -> StackSnapshotOut:
    snap = view.snapshot
    assert snap is not None
    slug = view.review.repo_slug
    status = view.workflow_status or ""
    single = len(view.prs) <= 1
    pr_found: dict[int, list[StackFindingOut]] = {p.number: [] for p in view.prs}
    pr_notes: dict[int, list[StackFindingOut]] = {p.number: [] for p in view.prs}
    stack_found: list[StackFindingOut] = []
    stack_notes: list[StackFindingOut] = []
    for f in view.findings:
        out = finding_out(slug, f)
        n = f.pr_number
        if f.kind == "note":
            if n in pr_notes:
                pr_notes[n].append(out)
            elif single and view.prs:  # no combined block to hold it
                pr_notes[view.prs[0].number].append(out)
            else:
                stack_notes.append(out)
        elif f.scope == "pr" and n in pr_found:
            pr_found[n].append(out)
        else:
            stack_found.append(out)
    combined = None
    if not single:
        verdict = next((v for v in reversed(view.verdicts) if v.scope == "stack"), None)
        combined = StackCombinedOut(
            step_state=view.step_states.get("stack"),
            verdict=verdict.verdict if verdict else None,
            summary_plain=verdict.summary_plain if verdict else None,
            findings=stack_found,
            notes=stack_notes,
        )
    waiting = None
    if engine is not None and status in _WAITING:
        waiting = engine.waiting_reason(snap.workflow_id)
    question = records.pending_question(core, snap.workflow_id)
    run_id = None  # M4b final fix 8: the running step's run
    if status in _WAITING:
        row = core.conn.execute(
            "SELECT run_id FROM workflow_steps WHERE workflow_id = ?"
            " AND state = 'running' AND run_id IS NOT NULL"
            " ORDER BY seq DESC LIMIT 1",
            (snap.workflow_id,),
        ).fetchone()
        run_id = row[0] if row else None
    return StackSnapshotOut(
        run_id=run_id,
        id=snap.id,
        seq=snap.seq,
        task_id=snap.task_id,
        workflow_id=snap.workflow_id,
        workflow_status=status,
        digest=snap.digest,
        taken_at=snap.taken_at,
        base_ref=snap.base_ref,
        base_sha=snap.base_sha,
        combined_base_sha=snap.combined_base_sha,
        top_head_sha=snap.top_head_sha,
        agent_config_paths=list(snap.agent_config_paths),
        freshness=snap.freshness,
        changes=[dict(c) for c in snap.changes],
        checked_at=snap.checked_at,
        superseded_by=snap.superseded_by,
        waiting_reason=waiting,
        question_id=question.id if question else None,
        prs=[
            _pr_out(slug, p, view, pr_found[p.number], pr_notes[p.number])
            for p in view.prs
        ],
        combined=combined,
        # M5 Task 9
        executor=observe.executor_out(
            engine, records.get_workflow(core, snap.workflow_id), core=core
        ),
        # end M5 Task 9
    )


def summaries(
    core: Core, snaps: list[SnapshotRow]
) -> dict[str, StackSnapshotSummaryOut]:
    """Snapshot id -> its summary; two queries for any number of snapshots."""
    if not snaps:
        return {}
    marks = ",".join("?" * len(snaps))
    statuses = {
        r["id"]: r["status"]
        for r in core.conn.execute(
            f"SELECT id, status FROM workflows WHERE id IN ({marks})",
            [s.workflow_id for s in snaps],
        )
    }
    found = {
        r["snapshot_id"]: (r["n"], r["crit"] or 0)
        for r in core.conn.execute(
            "SELECT snapshot_id, COUNT(*) AS n,"
            " SUM(severity = 'Critical') AS crit FROM stack_findings"
            f" WHERE kind = 'packet' AND snapshot_id IN ({marks})"
            " GROUP BY snapshot_id",
            [s.id for s in snaps],
        )
    }
    return {
        s.id: StackSnapshotSummaryOut(
            id=s.id,
            seq=s.seq,
            taken_at=s.taken_at,
            freshness=s.freshness,
            workflow_status=statuses.get(s.workflow_id, ""),
            findings=found.get(s.id, (0, 0))[0],
            critical=found.get(s.id, (0, 0))[1],
        )
        for s in snaps
    }


def review_out(
    core: Core, engine: "DeliveryEngine | None", view: StackView
) -> StackReviewOut:
    rv, slug = view.review, view.review.repo_slug
    sums = summaries(core, list(view.history))
    return StackReviewOut(
        id=rv.id,
        repo=rv.repo,
        repo_slug=slug,
        prs=[_ref_out(slug, p) for p in rv.prs],
        personas={
            key: wapi._persona_ref(core, pid)
            for key, pid in sorted(rv.personas.items())
        },
        draft_task_id=rv.draft_task_id,
        created_at=rv.created_at,
        snapshot=(
            _snapshot_out(core, engine, view) if view.snapshot is not None else None
        ),
        history=[sums[s.id] for s in view.history],
    )


def _ref_out(slug: str, p: dict[str, Any]) -> StackPrRefOut:
    n = int(p["number"])
    return StackPrRefOut(number=n, url=export.pull_link(slug, n))


def _numbers(rv: StackReviewRow) -> list[int]:
    return [int(p["number"]) for p in rv.prs]


def items_out(
    core: Core, pairs: list[tuple[StackReviewRow, SnapshotRow | None]]
) -> list[StackReviewItemOut]:
    sums = summaries(core, [s for _, s in pairs if s is not None])
    return [
        StackReviewItemOut(
            id=rv.id,
            repo_slug=rv.repo_slug,
            numbers=_numbers(rv),
            created_at=rv.created_at,
            latest=sums[s.id] if s is not None else None,
        )
        for rv, s in pairs
    ]


def _latest_of(core: Core, review_ids: list[str]) -> dict[str, SnapshotRow]:
    if not review_ids:
        return {}
    marks = ",".join("?" * len(review_ids))
    rows = core.conn.execute(
        f"SELECT s.* FROM stack_snapshots s WHERE s.review_id IN ({marks})"
        " AND s.seq = (SELECT MAX(seq) FROM stack_snapshots x"
        "              WHERE x.review_id = s.review_id)",
        review_ids,
    )
    return {r["review_id"]: srec.snapshot_row(r) for r in rows}


def inbox_since(core: Core) -> str:
    return iso(core.clock() - timedelta(days=INBOX_DAYS))


def inbox_items(core: Core) -> list[StackReviewItemOut]:
    """Completed reviews whose latest snapshot is of the last 7 days."""
    return items_out(core, list(srec.ready_reviews(core, since=inbox_since(core))))


# --- the router -----------------------------------------------------------------


def stack_router(manager: "RunManager", engine: "DeliveryEngine | None") -> APIRouter:
    from switchboard.workflow.stack import intake as si

    core = manager.core
    router = APIRouter(route_class=StackRoute)  # M4b final fix 9
    # One refresh per snapshot at a time (a second reader waits, then reads
    # the row the first one wrote: the cache answers it).
    locks: dict[str, asyncio.Lock] = {}

    def running() -> "DeliveryEngine":
        if engine is None:
            raise error(
                409,
                "not_running",
                OFF,
                "check `switchboard doctor`; deliveries must be on",
            )
        return engine

    def target(review_id: str, snapshot: str | None) -> SnapshotRow | None:
        """The snapshot a read is about (the latest when not named); 404 for
        an unknown review, or a snapshot that is not this review's."""
        try:
            srec.get_review(core, review_id)
        except NotFound as exc:
            raise not_found(review_id) from exc
        if snapshot is None:
            return srec.latest_snapshot(core, review_id)
        try:
            ss = srec.get_snapshot(core, snapshot)
        except NotFound as exc:
            raise not_found(snapshot) from exc
        if ss.review_id != review_id:  # never leaked
            raise not_found(snapshot)
        return ss

    async def refresh(ss: SnapshotRow | None, *, force: bool = False) -> None:
        if engine is None or ss is None:
            return
        lock = locks.setdefault(ss.id, asyncio.Lock())
        async with lock:
            await freshness.refresh(engine, ss.id, force=force)

    def view_of(review_id: str, snapshot: str | None = None) -> StackView:
        try:
            return srec.load_stack_view(core, review_id, snapshot)
        except NotFound as exc:
            raise not_found(review_id) from exc

    def out(review_id: str, snapshot: str | None = None) -> StackReviewOut:
        return review_out(core, engine, view_of(review_id, snapshot))

    @router.post("/stack-reviews", status_code=201, responses=_REFUSED)
    async def create_stack_review(body: NewStackReviewIn) -> StackReviewOut:
        """Admit a stack (bottom first); with `start` (the default) take its
        snapshot and start the review, else create a draft."""
        eng = running()
        chosen = body.personas
        try:
            made = await si.create_stack_review(
                eng,
                list(body.prs),
                repo=body.repo,
                personas=si.StackPersonas(
                    pr=chosen.pr if chosen else None,
                    stack=chosen.stack if chosen else None,
                ),
                by="operator",
                via="api",
                start=body.start,
            )
        except StackRefused as exc:
            raise refused(exc) from exc
        return out(made.review_id)

    @router.get("/stack-reviews")
    async def list_stack_reviews(
        limit: Annotated[int, Query(ge=1, le=LIST_MAX)] = 50,
    ) -> list[StackReviewItemOut]:
        """Newest first, each with its latest snapshot's summary."""
        reviews = srec.reviews_page(core, limit)
        latest = _latest_of(core, [rv.id for rv in reviews])
        return items_out(core, [(rv, latest.get(rv.id)) for rv in reviews])

    # M4b final fix M1: these reads refresh freshness (`gh pr view`), so a
    # cross-site page must not be able to trigger them through the
    # operator's browser.
    @router.get(
        "/stack-reviews/{review_id}",
        responses=_NOT_FOUND,
        dependencies=[Depends(check_same_origin)],
    )
    async def get_stack_review(
        review_id: str, snapshot: str | None = None
    ) -> StackReviewOut:
        """The latest snapshot (or `?snapshot=`), its freshness refreshed
        first (cached; a running review is not checked)."""
        await refresh(target(review_id, snapshot))
        return out(review_id, snapshot)

    @router.post("/stack-reviews/{review_id}/start", responses=_REFUSED)
    async def start_stack_review(review_id: str) -> StackReviewOut:
        """Snapshot and start a draft."""
        eng = running()
        try:
            await si.start_stack_review(eng, review_id, by="operator", via="api")
        except StackRefused as exc:
            raise refused(exc) from exc
        return out(review_id)

    @router.post("/stack-reviews/{review_id}/rerun", responses=_REFUSED)
    async def rerun_stack_review(review_id: str) -> StackReviewOut:
        """A new snapshot and review; the previous one is superseded."""
        eng = running()
        try:
            await si.rerun_stack_review(eng, review_id, by="operator", via="api")
        except StackRefused as exc:
            raise refused(exc) from exc
        return out(review_id)

    @router.post(
        "/stack-reviews/{review_id}/check",
        responses={
            **_NOT_FOUND,
            409: {"model": StackRefusedOut, "description": "running, or off"},
            429: {"model": StackRefusedOut, "description": "checked moments ago"},
        },
    )
    async def check_stack_review(
        review_id: str, snapshot: str | None = None
    ) -> StackReviewOut:
        """ "Check now": the freshness of the snapshot shown (`?snapshot=`,
        else the latest) from GitHub. M4b final fix 10: a running review is
        a 409 `running` (its finish checks it) and a check within
        `check_min_seconds` of the last one a 429 `too_soon` (Retry-After),
        so the page says why nothing was checked."""
        ss = target(review_id, snapshot)
        eng = running()
        if ss is not None:
            wf = records.get_workflow(core, ss.workflow_id)
            if wf.status not in records.TERMINAL:
                raise error(
                    409,
                    "running",
                    "this review is running; it is checked when it finishes",
                    "wait for the review to finish",
                )
            wait = freshness.check_wait(eng, ss)
            if wait > 0:
                raise error(
                    429,
                    "too_soon",
                    "GitHub was checked moments ago",
                    f"try again in {wait} s",
                    headers={"Retry-After": str(wait)},
                )
        await refresh(ss, force=True)
        return out(review_id, snapshot)

    @router.get(
        "/stack-reviews/{review_id}/export.md",
        response_class=Response,
        dependencies=[Depends(check_same_origin)],  # M4b final fix M1
        responses={
            200: {"content": {"text/markdown": {"schema": {"type": "string"}}}},
            **_NOT_FOUND,
        },
    )
    async def export_stack_review(
        review_id: str, snapshot: str | None = None, pr: int | None = None
    ) -> Response:
        """The review as Markdown to paste into GitHub by hand (`pr`: that
        PR's section only)."""
        await refresh(target(review_id, snapshot))
        view = view_of(review_id, snapshot)
        if pr is not None and pr not in {p.number for p in view.prs}:
            raise error(
                404,
                "not_found",
                f"PR #{pr} is not in this snapshot",
                "export the whole stack, or pick a PR it lists",
            )
        # M4S final fix A: withheld when the scan flags a possible leak.
        text, _scan = export.gate(
            export.render_markdown(
                view, pr=pr, linear_keys=export.linear_keys(manager.config)
            )
        )
        # end M4S final fix A
        return Response(
            text,
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'inline; filename="stack-review-{view.review.id}.md"'
                ),
                "X-Content-Type-Options": "nosniff",  # M4b final fix M2
            },
        )

    return router
