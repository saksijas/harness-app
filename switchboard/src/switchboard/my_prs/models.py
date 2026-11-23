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
    # 090 final fix: the newest CHANGES_REQUESTED review's submittedAt (Run is
    # refused while a re-request is newer than it)
    changes_at: str | None = None
    # end 090 final fix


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


# 090 Task 5: Ping
class PingIn(BaseModel):
    slack_user_ids: list[str] = Field(min_length=1, max_length=10)
    note: str | None = Field(default=None, max_length=500)
    confirm: bool = False
    # GitHub login -> Slack id, the pick the picker made for an unmapped login
    remember: dict[str, str] = Field(default_factory=dict)


class PingResult(BaseModel):
    slack_user_id: str
    ok: bool
    error: str | None = None
    ts: str | None = None


# end 090 Task 5
