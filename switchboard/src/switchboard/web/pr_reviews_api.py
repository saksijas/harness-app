"""077 Task 11: the PR reviews page's read-only API.

- `GET /pr-reviews?state=&limit=` -> `PrReviewsOut`: `{enabled, items}`, newest
  first. `{"enabled": false, "items": []}` when `pr-review.yaml` is missing,
  invalid or has `enabled: false`.
- `GET /pr-reviews/{id}` -> `PrReviewDetailOut`: the item plus its runs. 404
  when the reviewer is off or the id is unknown.

Nothing here writes. Only request and run columns are shown: no config value,
no Slack token and no model output beyond counts and the review link.
"""

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from switchboard.core.service import Core
from switchboard.pr_review.config import PrReviewConfigError, load_pr_review_config
from switchboard.pr_review.store import PrReviewStore

DETAIL_MAX = 300


class PrReviewRunOut(BaseModel):
    run_id: str
    head_sha: str
    outcome: str
    status: str | None
    findings: int
    blocking: int
    accounts: list[str]
    review_url: str | None
    error: str | None
    started_at: str
    finished_at: str


class PrReviewOut(BaseModel):
    id: str
    repo: str
    pr_number: int
    requester_name: str | None
    state: str
    status: str | None
    findings: int
    blocking: int
    profile_id: str | None
    accounts: list[str]
    review_url: str | None
    detail: str | None
    created_at: str


class PrReviewDetailOut(PrReviewOut):
    runs: list[PrReviewRunOut]


class PrReviewsOut(BaseModel):
    enabled: bool
    items: list[PrReviewOut]


def _loads(text: str | None, default: Any) -> Any:
    try:
        return json.loads(text or "")
    except ValueError:
        return default


def _accounts(run: dict[str, Any]) -> list[str]:
    calls = _loads(run.get("calls_json"), [])
    seen: dict[str, None] = {}
    for call in calls if isinstance(calls, list) else []:
        account = call.get("account") if isinstance(call, dict) else None
        if isinstance(account, str) and account:
            seen[account] = None
    return list(seen)


def _cap(text: str | None) -> str | None:
    return text[:DETAIL_MAX] if text else text


def _run_out(run: dict[str, Any]) -> PrReviewRunOut:
    findings = _loads(run.get("findings_json"), [])
    findings = (
        [f for f in findings if isinstance(f, dict)]
        if isinstance(findings, list)
        else []
    )
    return PrReviewRunOut(
        run_id=run["run_id"],
        head_sha=run["head_sha"],
        outcome=run["outcome"],
        status=run["final_status"],
        findings=len(findings),
        blocking=sum(1 for f in findings if f.get("severity") == "blocking"),
        accounts=_accounts(run),
        review_url=run["github_review_url"],
        error=_cap(run["error"]),
        started_at=run["started_at"],
        finished_at=run["finished_at"],
    )


def _item(
    request: dict[str, Any], runs: list[PrReviewRunOut], latest: dict[str, Any] | None
) -> dict[str, Any]:
    last = runs[-1] if runs else None
    return {
        "id": request["request_id"],
        "repo": request["repo"],
        "pr_number": request["pr_number"],
        "requester_name": request["requester_name"],
        "state": request["state"],
        "status": last.status if last else None,
        "findings": last.findings if last else 0,
        "blocking": last.blocking if last else 0,
        "profile_id": request["profile_id"] or (latest or {}).get("profile_id"),
        "accounts": last.accounts if last else [],
        "review_url": next(
            (r.review_url for r in reversed(runs) if r.review_url), None
        ),
        "detail": _cap(request["detail"]),
        "created_at": request["created_at"],
    }


def pr_reviews_router(core: Core, config_dir: Path | None) -> APIRouter:
    router = APIRouter()
    store = PrReviewStore(core)

    def enabled() -> bool:
        if config_dir is None:
            return False
        try:
            config = load_pr_review_config(config_dir)
        except PrReviewConfigError:
            return False
        return config is not None and config.enabled

    def build(request: dict[str, Any]) -> tuple[dict[str, Any], list[PrReviewRunOut]]:
        raw = store.runs_for(request["request_id"])
        runs = [_run_out(r) for r in raw]
        return _item(request, runs, raw[-1] if raw else None), runs

    @router.get("/pr-reviews")
    async def list_reviews(
        state: str | None = None, limit: int = Query(50, ge=1, le=200)
    ) -> PrReviewsOut:
        if not enabled():
            return PrReviewsOut(enabled=False, items=[])
        items = [
            PrReviewOut(**build(r)[0])
            for r in store.list_requests(state=state or None, limit=limit)
        ]
        return PrReviewsOut(enabled=True, items=items)

    @router.get("/pr-reviews/{request_id}")
    async def one_review(request_id: str) -> PrReviewDetailOut:
        if not enabled():
            raise HTTPException(404, "PR review from Slack is not set up.")
        row = core.conn.execute(
            "SELECT * FROM pr_review_requests WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(404, "No such PR review.")
        item, runs = build(dict(row))
        return PrReviewDetailOut(**item, runs=runs)

    return router
