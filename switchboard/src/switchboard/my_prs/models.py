"""090: the shapes of the My PRs page. `PrRow` is what GitHub says; `PrCard`
adds what Switchboard knows locally (the task a Run opened, the re-request,
the pings), filled by later tasks."""

from typing import Literal

from pydantic import BaseModel, Field

Bucket = Literal["changes_requested", "review_needed", "approved", "no_review", "draft"]
Kind = Literal["code", "spec", "docs"]
RerequestState = Literal["running", "done", "no_push", "failed", "skipped"]


class PrRow(BaseModel):
    number: int
    title: str
    url: str
    draft: bool
    head: str
    base: str
    head_sha: str
    bucket: Bucket
    kind: Kind
    review: str  # changes_requested | approved | review_needed | none
    ci: str  # green | failing | running | not_run
    merge: str  # mergeable | conflicts | behind | stacked:#n
    requested: list[str]  # logins asked to review
    changes_by: list[str]  # logins whose latest review asks for changes


class RerequestOut(BaseModel):
    task_id: str
    at: str | None
    logins: list[str]
    error: str | None
    state: RerequestState


class PingOut(BaseModel):
    slack_user_id: str
    name: str
    at: str
    ok: bool


class PrCard(PrRow):
    task_id: str | None = None
    task_status: str | None = None
    rerequest: RerequestOut | None = None
    pings: list[PingOut] = Field(default_factory=list)
