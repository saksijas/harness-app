"""The stack-review API's models (M4b Task 12, spec §10.1).

Their own module (the plan put them in `web/models.py`; the M4L fix round
edits that file in parallel). The two models the inbox needs
(`StackSnapshotSummaryOut`, `StackReviewItemOut`) live in `web/models.py`
(fenced `# M4b Task 12`) because `InboxOut` refers to them.

Untrusted text (PR titles, authors, branch names, file paths, findings,
notes, verdict summaries) is data: the dashboard renders it as text (ruling
S6). Every `url`, `*_url` and `permalink` field is built by Switchboard from
the validated slug, an integer or a SHA (`workflow/stack/export.py`'s
builders, `https://github.com/` only) or is null; none is a URL GitHub or an
agent supplied.
"""

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from switchboard.web.models import (
    ExecutorOut,  # M5 Task 9
    PersonaRefOut,
    StackSnapshotSummaryOut,
)


class StackFindingDetailsOut(BaseModel):
    """A packet's technical part (null / empty for a note)."""

    evidence: str | None
    acceptance_criterion: str | None
    required_correction: str | None
    required_tests: list[str]


class StackFindingOut(BaseModel):
    id: str
    ref: str
    kind: str  # packet | note
    scope: str  # pr | stack
    pr_number: int | None
    prs: list[int]
    commit_sha: str | None
    reviewed_sha: str
    severity: str | None  # Critical | Important; None for a note
    file: str | None
    line_start: int | None
    line_end: int | None
    summary_plain: str  # a packet's summary or a note's text
    details: StackFindingDetailsOut
    permalink: str | None  # the file at `reviewed_sha` (Switchboard-built)
    commit_url: str | None


class StackPrRefOut(BaseModel):
    number: int
    url: str | None  # https://github.com/<slug>/pull/<number>


class StackCommitOut(BaseModel):
    sha: str
    subject: str
    url: str | None


class StackFileOut(BaseModel):
    path: str
    added: int | None  # None: binary
    deleted: int | None


class StackPrOut(BaseModel):
    position: int  # 1 = bottom
    number: int
    url: str | None
    title: str
    author: str
    state: str
    is_draft: bool
    is_cross_repo: bool
    base_ref: str
    base_sha: str
    head_ref: str
    head_sha: str
    diff_base_sha: str
    compare_url: str | None
    commits: list[StackCommitOut]
    commits_total: int
    files: list[StackFileOut]
    files_total: int
    insertions: int
    deletions: int
    agent_config_paths: list[str]
    # The step's state (pending | waiting_capacity | running | succeeded |
    # failed | cancelled | ...); None: not reached yet.
    step_state: str | None
    verdict: str | None  # approved | corrections_required
    summary_plain: str | None
    findings: list[StackFindingOut]
    notes: list[StackFindingOut]


class StackCombinedOut(BaseModel):
    step_state: str | None
    verdict: str | None
    summary_plain: str | None
    findings: list[StackFindingOut]
    notes: list[StackFindingOut]


class StackSnapshotOut(BaseModel):
    id: str
    seq: int
    task_id: str
    workflow_id: str
    workflow_status: str
    digest: str
    taken_at: str
    base_ref: str
    base_sha: str
    combined_base_sha: str
    top_head_sha: str
    agent_config_paths: list[str]
    freshness: str  # current | stale | unknown
    # [{pr, field: head|base|state, was, now}] or [{field: error|github, now}]
    changes: list[dict[str, Any]]
    checked_at: str | None
    superseded_by: str | None
    waiting_reason: str | None
    question_id: str | None  # the pending gate or failure question
    # M4b final fix 8: the run of the step that is running now (its live
    # activity), else None.
    run_id: str | None = None
    prs: list[StackPrOut]
    combined: StackCombinedOut | None  # None for a single-PR review
    # M5 Task 9: the executor of this snapshot's workflow (a stack task's
    # TaskDetailOut.delivery is None, so it is carried here).
    executor: ExecutorOut | None = None
    # end M5 Task 9


class StackReviewOut(BaseModel):
    id: str
    repo: str
    repo_slug: str
    prs: list[StackPrRefOut]  # in the operator's order
    personas: dict[str, PersonaRefOut]  # {"pr", "stack"}
    draft_task_id: str | None  # set until the draft is started
    created_at: str
    snapshot: StackSnapshotOut | None  # None: a draft
    history: list[StackSnapshotSummaryOut]  # newest first


class StackPersonasIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pr: str | None = None
    stack: str | None = None


class NewStackReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prs: list[Annotated[str, Field(min_length=1, max_length=2000)]] = Field(
        min_length=1, max_length=40
    )
    repo: str | None = None
    personas: StackPersonasIn | None = None
    start: bool = True


class StackRefusalOut(BaseModel):
    """The `detail` of a refused stack request (`StackRefused.to_detail()`)."""

    kind: str
    reason: str
    fix: str
    suggested_order: list[int] | None


class StackRefusedOut(BaseModel):
    """The body of every stack API error (M4b final fix 9): a refused
    create, start or rerun, an unknown review or snapshot (`not_found`),
    stack reviews off (`not_running`), a running review's or a too early
    "Check now" (`running`, `too_soon`), a malformed request
    (`bad_request`)."""

    detail: StackRefusalOut
