"""077 Task 11: the PR reviews page's read-only API.

- `GET /pr-reviews?state=&limit=` -> `PrReviewsOut`: `{enabled, configured,
  service, items}`, newest first. `configured`: `pr-review.yaml` exists; the
  list is read whenever it does (a CLI dry run shows while the reviewer is
  off), and is empty with `configured: false` ("not set up") when it does
  not. `service` (077 F2): the daemon's reviewer, `running`, its Slack
  socket `connected` and `last_event_at` (any Socket Mode message);
  `enabled` is `service.running`.
- `GET /pr-reviews/{id}` -> `PrReviewDetailOut`: the item plus its runs. 404
  when pr-review.yaml is missing or the id is unknown.

Nothing here writes. Only request and run columns are shown: no config value,
no Slack token and no model output beyond counts and the review link.
"""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from switchboard.core.service import Core
from switchboard.pr_review.config import config_path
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


class PrReviewServiceOut(BaseModel):
    running: bool
    connected: bool
    last_event_at: str | None


class PrReviewsOut(BaseModel):
    enabled: bool
    configured: bool
    service: PrReviewServiceOut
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


def service_out(reviewer: Any) -> PrReviewServiceOut:
    """The daemon's reviewer (`PrReviewService`, or None when it is off)."""

    if reviewer is None:
        return PrReviewServiceOut(running=False, connected=False, last_event_at=None)
    last = getattr(reviewer, "last_event_at", None)
    return PrReviewServiceOut(
        running=bool(getattr(reviewer, "running", False)),
        connected=bool(getattr(reviewer, "connected", False)),
        last_event_at=(
            datetime.fromtimestamp(last, UTC).isoformat(timespec="seconds")
            if isinstance(last, (int, float))
            else None
        ),
    )


def pr_reviews_router(
    core: Core,
    config_dir: Path | None,
    reviewer: Callable[[], Any] | None = None,
) -> APIRouter:
    router = APIRouter()
    store = PrReviewStore(core)

    def configured() -> bool:
        return config_dir is not None and config_path(config_dir).is_file()

    def build(request: dict[str, Any]) -> tuple[dict[str, Any], list[PrReviewRunOut]]:
        raw = store.runs_for(request["request_id"])
        runs = [_run_out(r) for r in raw]
        return _item(request, runs, raw[-1] if raw else None), runs

    @router.get("/pr-reviews")
    async def list_reviews(
        state: str | None = None, limit: int = Query(50, ge=1, le=200)
    ) -> PrReviewsOut:
        service = service_out(reviewer() if reviewer is not None else None)
        if not configured():
            return PrReviewsOut(
                enabled=False, configured=False, service=service, items=[]
            )
        items = [
            PrReviewOut(**build(r)[0])
            for r in store.list_requests(state=state or None, limit=limit)
        ]
        return PrReviewsOut(
            enabled=service.running, configured=True, service=service, items=items
        )

    @router.get("/pr-reviews/{request_id}")
    async def one_review(request_id: str) -> PrReviewDetailOut:
        if not configured():
            raise HTTPException(404, "PR review from Slack is not set up.")
        row = core.conn.execute(
            "SELECT * FROM pr_review_requests WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(404, "No such PR review.")
        item, runs = build(dict(row))
        return PrReviewDetailOut(**item, runs=runs)

    return router
