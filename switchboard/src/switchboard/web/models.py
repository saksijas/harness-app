"""Typed API responses: the OpenAPI schema the dashboard's client is built from.

Field names match the core dataclasses (`Model(**asdict(row))`), so the JSON
of the M1 endpoints is unchanged by typing them.
"""

from typing import Any, Literal

# repolish Task 3
from pydantic import (  # M4 Task 17: Field; Wave 3 review B: field_validator
    AwareDatetime,  # repolish Task 14
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
)

from switchboard.core.models import short_title as _short_title

# end repolish Task 3


class MeOut(BaseModel):
    email: str  # the Tailscale-User-Login header (Tailscale is the only lock)
    auth_enabled: bool  # always False: there is no sign-in


# P2e Task 3: a task's pipeline stage and its one next action (read from
# rows that already exist; sb/web/task_stage.py computes both).
StageState = Literal["done", "current", "waiting", "failed", "skipped"]
StageReason = Literal[
    "draft", "queued", "capacity", "waiting",
    "plan_gate", "question", "cap", "budget",
    "stalled", "error",
    "planning", "building", "fixing_checks", "fixing_review", "checking",
    "reviewing", "publishing", "running",
    "idle", "watching", "pr_open", "checks_failing", "reviewed",
    "merged", "closed", "done", "manual", "cancelled",
    "waiting_config",  # Pair Task 18
]  # fmt: skip


class StageOut(BaseModel):
    """`delivery`: plan, build, check, review, pr. `manual`: the one stage of
    the task's mode, `current` None. `stack`: `pr:<number>` per PR, then
    `stack`. `states` keeps that order. `round`/`round_cap`: a delivery's
    correction cycles used and its cap (None otherwise). `reason`: why the
    task is where it is, one word the dashboard turns into its status and
    sentence (web/lib/status.ts)."""

    kind: Literal["delivery", "manual", "stack"]
    current: str | None
    states: dict[str, StageState]
    round: int | None = None
    round_cap: int | None = None
    reason: StageReason


class NextActionOut(BaseModel):
    kind: Literal["approve_plan", "answer", "open_run", "open_pr", "retry", "none"]
    label: str  # "" for none
    href: str  # a dashboard path, or the PR's GitHub URL for open_pr


# end P2e Task 3


class TaskOut(BaseModel):
    id: str
    title: str
    body: str
    repo: str
    linear_id: str | None
    parent_id: str | None
    status: str
    queue_pos: int | None
    phase: str
    default_runtime: str
    worktree: str | None
    branch: str | None
    created_at: str
    mode: str
    persona_id: str | None
    origin: str | None = None  # repolish Task 24
    # 031 Task 10: tasks.workflow (core/models.WORKFLOW_KINDS: manual,
    # deliver, review_stack, composed), from task_out's asdict(task)
    workflow: str = "manual"
    # end 031 Task 10
    # P2e Task 3: always set (sb/web/task_stage.task_out builds every TaskOut)
    stage: StageOut
    next_action: NextActionOut
    # end P2e Task 3

    # repolish Task 3
    @computed_field
    @property
    def short_title(self) -> str:
        return _short_title(self.title)

    # end repolish Task 3


class RunOut(BaseModel):
    id: str
    task_id: str
    runtime: str
    role: str
    account: str | None
    worktree: str | None
    branch: str | None
    session_id: str | None
    status: str
    last_activity_at: str
    created_at: str


class QuestionOut(BaseModel):
    id: str
    # M4 Task 9: None for a workflow question (plan gate, workflow failures).
    run_id: str | None
    kind: str
    body: dict[str, Any]
    status: str
    answer: dict[str, Any] | None
    answered_by: str | None
    answered_via: str | None
    answered_at: str | None
    created_at: str
    # M4 Task 9: set for workflow questions.
    workflow_id: str | None = None
    step_id: str | None = None
    task_id: str | None = None
    task_title: str | None = None
    # end M4 Task 9
    # M4b final fix 6: the workflow's kind (`deliver`, `review_stack`) for a
    # workflow question; None for a run question.
    workflow_kind: str | None = None
    # mockups Task 4: the design mockups the question (or a plan gate's plan)
    # names; [] for every other question.
    mockups: list["MockupOut"] = []
    # 075c: Core would answer it with its default at the deadline (auto-answer
    # on and outside the exclusion list; workflow/deadlines.eligible)
    auto_answer_eligible: bool = False


# mockups Task 4
class MockupOut(BaseModel):
    """A design mockup Core copied when the question was raised or the plan
    accepted; its bytes are GET /api/mockups/{id}. `question`/`option`: the
    decision question and option it belongs to (null: the whole question or
    plan). With a `problem` it was never read, and has no bytes."""

    id: str
    name: str
    kind: Literal["svg", "png", "html"] | None
    question: int | None
    option: int | None
    problem: str | None


# end mockups Task 4


# repolish Task 8
class EventStepOut(BaseModel):
    """The plain-English step of a run event (switchboard.steps)."""

    kind: str
    icon: str
    text: str
    group: str | None
    resets_at: int | None = None


# end repolish Task 8


class EventOut(BaseModel):
    id: int
    at: str
    subject_type: str
    subject_id: str
    kind: str
    data: dict[str, Any]
    step: EventStepOut | None = None  # repolish Task 8: None for non-run subjects


class MessageOut(BaseModel):
    id: str
    direction: str
    channel: str
    text: str
    question_id: str | None
    created_at: str
    kind: str | None = None  # repolish Task 18: "notice" or null (chat)
    attachments: list["AttachmentOut"] = []  # attachments Task 1
    chat_session_id: str | None = None  # 051 Task 3


# attachments Task 1
class AttachmentOut(BaseModel):
    """A chat attachment; its bytes are GET /api/attachments/{id}."""

    id: str
    name: str
    media_type: str
    kind: Literal["image", "pdf", "text", "binary"]
    size: int


# end attachments Task 1


class InboxOut(BaseModel):
    questions: list[QuestionOut]
    runs: list[RunOut]
    # M4 Task 17: the most recent delivered workflows with their PR.
    delivered: list["DeliveredOut"] = []
    # end M4 Task 17
    # M4b Task 12: completed stack reviews of the last 7 days, newest first.
    stack_reviews: list["StackReviewItemOut"] = []
    # end M4b Task 12


# M4b Task 12: the inbox's and the stack-review list's summary models (the
# rest of the stack-review models are in `web/stack_models.py`).
class StackSnapshotSummaryOut(BaseModel):
    id: str
    seq: int
    taken_at: str
    freshness: str  # current | stale | unknown
    workflow_status: str
    findings: int  # packets (notes not counted)
    critical: int


class StackReviewItemOut(BaseModel):
    id: str
    repo_slug: str
    numbers: list[int]  # bottom first, as the operator gave them
    created_at: str
    latest: StackSnapshotSummaryOut | None  # None: a draft


# end M4b Task 12


class CreatedTaskOut(TaskOut):
    # Set when "start now" queued the task instead (no free slot, or every
    # account of its runtime disabled or cooling down): why it waits.
    note: str | None = None
    # M4 Task 17: a delivery created but whose start was refused (spec
    # §11.5): the task exists; start it with POST /tasks/{id}/start-delivery,
    # never create it again.
    refused: "RefusedStartOut | None" = None
    # end M4 Task 17


class TaskDetailOut(TaskOut):
    runs: list[RunOut]
    events: list[dict[str, Any]]
    # M4 Task 17 (plan review I8): named `delivery`, never `workflow` (that
    # is the tasks.workflow column). None for a manual task.
    delivery: "DeliveryOut | None" = None
    # end M4 Task 17
    # M4L Task 11: the Linear issue of a Linear delivery. Left out of the
    # JSON when None, so a manual task's (and a form delivery's) detail keeps
    # its exact M4 shape (tests/test_api_workflow.py pins the keys).
    linear: "LinearLinkOut | None" = Field(default=None, exclude_if=lambda v: v is None)
    # end M4L Task 11
    # M4b Task 12: the stack review a review_stack task belongs to (draft or
    # started). Left out of the JSON when None, like `linear`, so a manual
    # task's detail keeps its exact shape.
    stack_review_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    # end M4b Task 12
    # P2 Task 4: the PR watch of a delivery's PR (one line on the task card).
    pr_watch: "PrWatchLineOut | None" = Field(
        default=None, exclude_if=lambda v: v is None
    )
    # end P2 Task 4
    # stacked PRs Task 5: a composed task's PRs (left out of the JSON when it
    # has none, so every other task's detail keeps its shape)
    pr_stack: "list[PrStackRowOut] | None" = Field(
        default=None, exclude_if=lambda v: not v
    )
    # end stacked PRs Task 5
    # P2b Task 9: the GitHub issue of a GitHub delivery. Left out of the JSON
    # when None, like `linear`. (Not the task's own `github_issue` label.)
    github_issue: "GitHubIssueLinkOut | None" = Field(
        default=None, exclude_if=lambda v: v is None
    )
    # end P2b Task 9
    # P2c Task 7: this task's helper requests, and whose helper this task is
    # (both left out of the JSON when empty, so other tasks keep their shape).
    helpers: "list[HelperOut]" = Field(
        default_factory=list, exclude_if=lambda v: not v
    )
    helper_of: "HelperOfOut | None" = Field(
        default=None, exclude_if=lambda v: v is None
    )
    # end P2c Task 7
    # Plan docs PR: the docs PR of a plan-mode task (left out when None).
    docs_pr: "DocsPrOut | None" = Field(default=None, exclude_if=lambda v: v is None)
    # end Plan docs PR


class RunDetailOut(RunOut):
    events: list[dict[str, Any]]
    persona: "PersonaSnapshotOut"  # the legacy snapshot for a pre-M3b run
    setup: "SetupOut | None" = None  # None: the run started before M3b
    # M4R Task 13: the run page's heartbeat line (None: no snapshot, no stall).
    heartbeat: "RunHeartbeatOut | None" = None
    # end M4R Task 13
    plan: "list[PlanItemOut] | None" = None  # repolish Task 9


# repolish Task 9
class PlanItemOut(BaseModel):
    text: str
    state: Literal["pending", "active", "done"]


# end repolish Task 9


class SentOut(BaseModel):
    status: Literal["sent", "queued"]


class ActiveRunOut(RunOut):
    title: str
    latest: EventOut | None  # newest assistant text or tool call
    pending_question_id: str | None
    # repolish Task 16: the heartbeat's silence, for "Quiet for N min".
    minutes_since_output: int | None = None
    # end repolish Task 16

    # repolish Task 3
    @computed_field
    @property
    def short_title(self) -> str:
        return _short_title(self.title)

    # end repolish Task 3


class OverviewOut(BaseModel):
    queue: list[TaskOut]
    drafts: list[TaskOut]
    runs: list[ActiveRunOut]
    pending_questions: int
    last_event_id: int  # the live stream continues after this id
    # repolish Task 14: Needs-you inbox items not snoozed (the tab badge).
    needs_you: int = 0
    # end repolish Task 14


class ActivityPage(BaseModel):
    events: list[EventOut]  # oldest first
    next_before: int | None  # pass as `before` for older events


class ConversationPage(BaseModel):
    messages: list[MessageOut]  # oldest first
    next_before: str | None
    orchestrator_on: bool


class FileChangeOut(BaseModel):
    path: str
    added: int | None
    deleted: int | None
    untracked: bool
    # 086 T3: not named by the approved plan (advisory); None: no approved plan
    outside_plan: bool | None = None
    # end 086 T3


class FilesOut(BaseModel):
    base: str | None
    files: list[FileChangeOut]
    total: int
    error: str | None


# M3c Task 10
class UsageOut(BaseModel):
    kind: str  # session | weekly
    used_percent: int | None
    resets_at: str | None  # UTC ISO


# end M3c Task 10


class AccountOut(BaseModel):
    alias: str
    provider: str
    max_runs: int
    cooldown_until: str | None
    # M3c Task 10: switched on (not disabled, logged out or a flagged login).
    # A cooling-down or full account is still usable. `status` says cooling;
    # full is `active_runs >= max_runs` (M3c Task 10 fixes: not a status, the
    # same as `switchboard account list`).
    usable: bool
    active_runs: int
    # M3c Task 10 (additive, defaulted). Never config_dir; the fingerprint
    # is cut to 8 characters.
    # core.account_status label: ready, disabled, needs login, duplicate
    # login, login changed, cooling (<kind>) until <time>, probe error.
    status: str = ""
    fix: str | None = None  # a ready-to-run command, None when ready
    # M3c Task 10 fixes: set when `fix` is only an optional override (e.g.
    # `--clear-cooldown`), saying what it costs; show it with the command.
    fix_warning: str | None = None
    health: str = "unknown"
    health_detail: str | None = None
    health_at: str | None = None
    disabled: bool = False
    cooldown_kind: str | None = None
    cooldown_reason: str | None = None
    fingerprint: str | None = None
    # account emails: the login's email as the last ok probe gave it
    email: str | None = None
    usage: list[UsageOut] = []
    usage_at: str | None = None
    # True while a "Check now" probe of this account is still running.
    checking: bool = False
    # end M3c Task 10


# P1 Task 5: the one capacity view (core/capacity_view.py).
class CapacityWindowOut(UsageOut):
    age_s: int | None = None  # seconds since this window was measured


class AccountCapacityOut(BaseModel):
    alias: str
    runtime: str
    state: str
    windows: list[CapacityWindowOut]
    usage_age_s: int | None  # seconds since the usage reading; None: none yet
    cooldown_until: str | None  # UTC ISO, only while in the future


# end P1 Task 5


class CapacityOut(BaseModel):
    accounts: list[AccountOut]
    capacity: list[AccountCapacityOut] = []  # P1 Task 5
    max_concurrent_runs: int
    active_runs: int
    # orchestrator failover: the account the orchestrator uses now (None
    # while the orchestrator is off).
    orchestrator_account: str | None = None


class RepoOut(BaseModel):
    alias: str
    default_branch: str
    roles: dict[str, str]
    allow_mcp: bool
    # M4 Task 17: per-repo delivery settings (repos.yaml). `validation` None:
    # no `validation:` block (a delivery is refused until one exists).
    github: str | None = None
    validation: "list[ValidationCommandOut] | None" = None
    macos_network: bool = False
    checklist: str | None = None
    publish_draft: bool = False
    # end M4 Task 17
    # M4L final fixes (8): the repo -> Linear team mapping (repos.yaml),
    # shown as plain text on the Settings Linear card.
    linear_team: str | None = None
    linear_project: str | None = None


class QueueOut(BaseModel):
    queue: list[TaskOut]


# --- M3b personas ------------------------------------------------------------


class PersonaOut(BaseModel):
    """A persona as the dashboard edits it: no seed_key (only `preset`)."""

    id: str
    name: str
    description: str
    role: str
    runtime: str
    model: str | None
    effort: str | None
    instructions: str
    skills: list[str]
    plugins: list[str]
    capability: str
    preferred_accounts: list[str]
    archived: bool
    preset: bool
    # P5a final: Scout, started by Core on spare quota (Improve) only: never a
    # task's or a delivery's persona choice in the dashboard.
    improve_only: bool = False
    # Pair Task 8: the Pair seeds serve a pair workflow only (not a task's
    # persona choice in the dashboard).
    pair_only: bool = False
    created_at: str
    updated_at: str
    available: bool
    unavailable_reason: str | None
    warnings: list[str]


class PersonaPatch(BaseModel):
    """A merge patch: only the fields sent change. id, created_at, seed_key,
    updated_at and unknown keys are refused (422) before any handler code."""

    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    description: str | None = None
    role: str | None = None
    runtime: str | None = None
    model: str | None = None
    effort: str | None = None
    instructions: str | None = None
    skills: list[str] | None = None
    plugins: list[str] | None = None
    capability: str | None = None
    preferred_accounts: list[str] | None = None
    archived: bool | None = None


class PluginOut(BaseModel):
    name: str  # never the path
    usable: bool
    problems: list[str]


class PersonaSnapshotOut(BaseModel):
    persona_id: str | None
    name: str
    role: str
    runtime: str
    model: str | None
    effort: str | None
    instructions: str
    skills: list[str]
    plugins: list[str]
    capability: str
    preferred_accounts: list[str]
    mode: str


class DroppedPluginOut(BaseModel):
    name: str
    reason: str


class HookOut(BaseModel):
    source: str
    event: str
    matcher: str | None
    command: str
    binary: str
    exists: bool | None


class RepoSetupOut(BaseModel):
    claude_md: bool
    agents_md: bool
    claude_skills: list[str]
    agents_skills: list[str]
    claude_agents: list[str]
    hooks: list[HookOut]
    mcp_claude: list[str]
    mcp_codex: list[str]
    enabled_plugins: dict[str, bool]
    problems: list[str]


# M4S Task 11
class RunEgressOut(BaseModel):
    """The egress a run's session last opened with (spec §13)."""

    mode: str  # netns (server) | laptop (best effort) | off (laptop opt-out)
    ns: str | None  # the network namespace; None on a laptop
    hosts_sha256: str  # of the hosts its namespace proxy (or sandbox) allows


# end M4S Task 11


class SetupOut(BaseModel):
    role: str
    runtime: str
    mapped_skill: str | None
    mapped_skill_found: bool
    listed_skills: list[str]
    plugins: list[str]  # names only, never paths
    plugins_dropped: list[DroppedPluginOut]
    allow_mcp: bool
    disable_mcp: list[str]
    warnings: list[str]
    instructions: str
    repo: RepoSetupOut
    # M4S Task 11 (the plan's `RunSetupOut`): the run's Claude tool profile,
    # frozen in its persona snapshot (Codex has no per-tool list), and the
    # egress its runtime opened it with (None: not recorded, a pre-M4S run).
    tools: list[str] = Field(default_factory=list)
    egress: RunEgressOut | None = None
    # end M4S Task 11


class RoleMapOut(BaseModel):
    role: str
    skill: str
    found_claude: bool
    found_codex: bool


class RepoSetupReport(BaseModel):
    alias: str
    allow_mcp: bool
    roles: list[RoleMapOut]
    setup: RepoSetupOut


# M4 Task 17: delivery read models (the task page's timeline, the plan page,
# the inbox's delivered list and the repo settings).


class ValidationCommandOut(BaseModel):
    name: str
    run: list[str]  # argv, never a shell string
    cwd: str
    required: bool
    network: bool
    timeout_seconds: int


class PersonaRefOut(BaseModel):
    id: str
    name: str
    runtime: str


class StepOut(BaseModel):
    id: str
    seq: int
    kind: str
    purpose: str
    state: str  # stored state; "waiting" when its run waits on a question
    run_id: str | None
    candidate_id: str | None
    output_id: str | None
    error: str | None
    created_at: str
    started_at: str | None
    finished_at: str | None


class PrOut(BaseModel):
    number: int
    url: str
    draft: bool
    not_approved: bool
    adopted: bool
    head_sha: str


class PlanVersionOut(BaseModel):
    """One accepted plan version (agent or operator); the text is at
    GET /workflows/{wf}/outputs/{id}."""

    id: str
    step_id: str
    version: int | None
    author: str  # agent | operator
    sha256: str
    summary_plain: str
    created_at: str
    # mockups Task 4: an operator's edit shows the newest agent version's
    mockups: list[MockupOut] = []


class DeliveryOut(BaseModel):  # plan review I8: was WorkflowOut
    id: str
    status: str
    cycles_used: int
    cycle_cap: int
    personas: dict[str, PersonaRefOut]
    branch: str
    base_ref: str
    repo_slug: str
    start_sha: str | None
    approved_plan_id: str | None
    latest_plan_id: str | None
    open_step: StepOut | None
    # Why it is not moving (capacity names each account and its reset time).
    waiting_reason: str | None
    question_id: str | None  # the pending workflow question, if any
    steps: list[StepOut]
    pr: PrOut | None
    plans: list[PlanVersionOut] = []
    # Workflow questions (any status) and the step runs' own questions.
    questions: list[QuestionOut] = []
    admitted_by: str | None = None
    admitted_via: str | None = None
    source: str | None = None  # the brief's intake source (form, conversation)
    # M4 final product: the task detail's `events` (the delivery's timeline)
    # keep only the newest TASK_EVENTS_LIMIT; True when older ones exist.
    events_truncated: bool = False
    # M5 Task 9: which executor runs this delivery (defaulted, so the M4 shape
    # stays valid); the graph position of a LangGraph one.
    executor: "ExecutorOut | None" = None
    # end M5 Task 9


class OutputOut(BaseModel):
    id: str
    step_id: str
    kind: str
    schema_id: str
    author: str
    status: str
    version: int | None
    body: dict[str, Any] | None
    text: str | None  # plan Markdown; rendered without raw HTML by the dashboard
    sha256: str
    problems: list[str]
    created_at: str


class ReceiptOut(BaseModel):
    seq: int
    name: str
    argv: list[str]
    cwd: str
    required: bool
    network: bool
    status: str
    exit_code: int | None
    timed_out: bool
    duration_ms: int | None
    output_sha256: str | None
    output_bytes: int | None
    output_tail: str | None  # redacted, newline-normalised; never a log path
    receipt_sha256: str | None


class ValidationOut(BaseModel):
    id: str
    attempt: int
    status: str
    evidence_digest: str | None
    started_at: str | None = None
    finished_at: str | None = None
    receipts: list[ReceiptOut]


class VerdictRowOut(BaseModel):  # not workflow.schemas.VerdictOut
    id: str
    verdict: str
    status: str
    runtime: str
    account: str | None
    persona_id: str | None
    reviewed_sha: str
    summary_plain: str
    # Each packet carries its plain-language summary and its technical part.
    packets: list[dict[str, Any]]
    resolved: list[dict[str, Any]]
    notes: list[dict[str, Any]]
    base_sha: str | None = None
    evidence_digest: str | None = None
    step_id: str | None = None
    created_at: str | None = None


class CandidateOut(BaseModel):
    id: str
    seq: int
    status: str
    head_sha: str
    base_sha: str
    target_sha: str
    files_changed: int
    insertions: int | None
    deletions: int | None
    changed: list[dict[str, Any]]
    agent_config_paths: list[str]
    validations: list[ValidationOut]
    verdicts: list[VerdictRowOut]
    tree_sha: str | None = None
    step_id: str | None = None
    correction_of: str | None = None
    created_at: str | None = None


class PublicationOpOut(BaseModel):
    id: str
    kind: str
    op_key: str
    state: str
    attempts: int
    receipt: dict[str, Any] | None  # pr: number, url, draft, ...; push: sha
    error: str | None
    updated_at: str
    candidate_id: str | None = None


class DeliveredOut(BaseModel):
    task_id: str
    title: str
    pr: PrOut
    workflow_id: str | None = None
    delivered_at: str | None = None
    # repolish Task 19: the chat's delivery card ("PR ready: {short title}",
    # "Closed" once the task is done or cancelled).
    task_status: str | None = None

    @computed_field
    @property
    def short_title(self) -> str:
        return _short_title(self.title)

    # end repolish Task 19


class RefusedStartOut(BaseModel):
    """`intake.Admitted.refused_reply()`: created, start refused."""

    task_id: str
    status: str
    error: str
    note: str


class DeliveryPersonasIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan: str | None = None
    build: str | None = None
    review: str | None = None


# 031 Task 14: PlanEditIn (the plan gate's edit) went with Deliver.


# end M4 Task 17


# M4L Task 11: the Linear API. Linear-supplied text (titles, state and
# project names, the viewer's name) is data; the dashboard renders it as
# text. No Linear-supplied URL is served: issue URLs are rebuilt from the
# workspace and the identifier (None when that is not possible). Nothing
# here can hold the key or its fingerprint.
class LinearStatusOut(BaseModel):
    # M4L final fixes (9): Linear is on (linear_config_dir is set and the
    # daemon runs the intake); the dashboard no longer guesses from max_open.
    on: bool
    configured: bool  # linear_config_dir is set and a poll has looked
    signed_in: bool
    viewer: str | None
    workspace: str | None
    last_poll_at: str | None
    last_error: str | None
    backoff_until: str | None
    open: int  # open Linear deliveries (slots used)
    max_open: int
    truncated: bool  # the last poll did not read every discovery page
    skipped: list[str]  # issues the last poll could not check, with why
    problem: str | None
    fix: str | None
    # M4L final fixes (17, 18): issues waiting for a free slot (passive: not
    # in Needs you), and when the daemon polls next (None: off, paused on a
    # rejected key, or no poll yet).
    waiting: int = 0
    next_poll_at: str | None = None
    # 082 fix round 1: linear.ticket_judge, so the New task form shows Check
    # Linear only while the judge is on
    ticket_judge: bool = False


class LinearOpOut(BaseModel):
    """A write-back op; never its request or receipt."""

    id: str
    kind: str
    milestone: str
    state: str
    attempts: int
    next_attempt_at: str | None
    error: str | None
    adopted: bool
    updated_at: str


class LinearIssueOut(BaseModel):
    issue_id: str
    identifier: str
    url: str | None
    title: str
    team_key: str
    project_name: str | None
    state_name: str
    repo: str | None
    intake: str
    reason: str | None
    fix: str | None
    task_id: str | None
    workflow_status: str | None
    pr_url: str | None
    changed_at: str | None
    changes: list[str]
    detached: str | None
    first_seen_at: str


# P2 Task 4
# stacked PRs Task 5: a composed task's PR stack, bottom first
class PrStackRowOut(BaseModel):
    position: int
    number: int | None
    url: str
    head: str
    base: str
    draft: bool
    watch_state: str | None  # None: not watched (yet)


# end stacked PRs Task 5


# 071: a watch's latest Merge press (prwatch/merge_lane.view)
class MergeOut(BaseModel):
    id: str
    state: str
    blocked: bool
    reason: str | None
    detail: str | None
    cancellable: bool


# end 071


class PrWatchLineOut(BaseModel):
    id: str
    state: str
    checks: str
    open_comments: int
    judge_error: str | None = None
    slug: str
    number: int
    url: str
    # P2e Task 4: the PR row (web/prwatch_api.check_counts)
    stop_reason: str | None = None
    pr_state: str | None = None
    checks_passed: int = 0
    checks_failing: int = 0
    checks_total: int = 0
    # end P2e Task 4
    # 071: the merge lane
    head_sha: str | None = None
    merge_allowed: bool = False
    merge: MergeOut | None = None
    # end 071


# end P2 Task 4


class LinearLinkOut(BaseModel):
    identifier: str
    intake: str  # M4L final fixes (18): the row's intake state
    url: str | None
    changed_at: str | None
    changes: list[str]
    detached: str | None
    ops: list[LinearOpOut]


# P2b Task 9
class GitHubIssueOpOut(BaseModel):
    """A comment op; never its request or receipt."""

    id: str
    kind: str
    milestone: str
    state: str
    attempts: int
    next_attempt_at: str | None
    error: str | None
    adopted: bool
    updated_at: str


class GitHubIssueLinkOut(BaseModel):
    ref: str  # owner/repo#N
    intake: str
    url: str
    changed_at: str | None
    changes: list[str]
    detached: str | None
    ops: list[GitHubIssueOpOut]


# end P2b Task 9


class LinearDeliverIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issue: str = Field(min_length=1, max_length=300)
    start: bool = True


# end M4L Task 11


# M4R Task 13: a task's Health (spec §12, R25) and a run's heartbeat. Every
# value is Core's: numbers, identifiers, Core-written stall details and the
# hooks' operator-given names. A hook's output tail is the stored one
# (normalised and redacted by Task 7); the dashboard renders it as text.
class BudgetPartOut(BaseModel):
    used: int | float  # minutes of agent time, tokens, dollars
    cap: int | float | None  # in force (the setting + extensions); None: off
    extended: int | float  # what Extend added to the cap so far


class TaskBudgetOut(BaseModel):
    minutes: BudgetPartOut
    tokens: BudgetPartOut
    cost_usd: BudgetPartOut
    cost_complete: bool  # False: some usage had no price (Codex unpriced)
    cost_note: str | None  # what the cost misses, when incomplete
    extend_percent: int  # what Extend adds to a reached cap
    cap_question_id: str | None  # the task's cap question while it waits


class TopRunOut(BaseModel):
    run_id: str
    step_kind: str | None  # None: a manual run
    runtime: str
    account: str | None
    tokens: int
    cost_usd: float | None  # None: none of it was priced


class StallOut(BaseModel):
    id: str
    run_id: str
    step_id: str | None  # None: a manual run
    lineage: str
    seq: int
    cause: str
    underlying: str | None  # the heartbeat's cause under a usage limit
    detail: str  # Core-written
    recommended: str
    outcome: str  # restarted | asked | restart_refused
    question_id: str | None
    restart_step_id: str | None
    created_at: str


class HookRunOut(BaseModel):
    id: str
    hook: str
    phase: str  # a workspace phase, or event:<event>
    fatal: bool
    outcome: str  # ok | failed | timeout | refused | infra
    exit_code: int | None
    duration_ms: int | None
    output_tail: str | None  # builder-influenced: text, never HTML
    step_id: str | None
    run_id: str | None
    started_at: str
    finished_at: str | None


class TaskHealthOut(BaseModel):
    task_id: str
    budget: TaskBudgetOut
    top_runs: list[TopRunOut]  # by tokens, at most 3
    stalls: list[StallOut]  # oldest first
    hook_runs: list[HookRunOut]  # the newest HOOK_RUNS_SHOWN, oldest first
    hook_runs_total: int


# keep-plans: a saved copy of a plan-mode run's .switchboard/plan.md.
class SavedPlanOut(BaseModel):
    name: str
    bytes: int


# Plan docs PR
class LivePlanOut(BaseModel):
    text: str  # agent-written: shown as text, never interpreted
    sha256: str
    bytes: int


class DocsPrIn(BaseModel):
    """Publish the plan the operator read (`sha256`); `allow_findings` is the
    digest of the commit scan's findings they confirmed."""

    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    allow_findings: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class DocsPrOut(BaseModel):
    """The docs PR Core opened from a plan-mode task's plan."""

    number: int
    url: str
    draft: bool
    branch: str
    path: str
    title: str
    committed: bool  # False: the plan was already there (nothing pushed)


# end Plan docs PR


class SavedPlanTextOut(BaseModel):
    name: str
    text: str  # agent-written: shown as text, never interpreted


class OpenToolOut(BaseModel):
    name: str  # a plain tool name (heartbeat.tool_label), else "tool"
    minutes: int


class RunHeartbeatOut(BaseModel):
    last_output_at: str | None
    last_tool_at: str | None
    last_git_change_at: str | None
    minutes_since_output: int | None  # against Core's clock
    minutes_since_tool: int | None
    minutes_since_git_change: int | None
    open_tool: OpenToolOut | None  # the oldest open tool call
    open_tools: int
    cpu: Literal["advancing", "flat", "unknown"]
    git_probe: str | None  # ok | failed | skipped
    stalls: int  # stall rows of this run
    updated_at: str | None  # when the snapshot was written


# end M4R Task 13


# M5 Task 9: the executor and the graph position (spec §10). Core's rows only
# (graph_threads, the workflow.admitted event): graph state is ids, and these
# models carry ids and names, never a save's contents.
class WaitingOnOut(BaseModel):
    reason: str
    step_id: str | None = None
    question_id: str | None = None


class ExecutorOut(BaseModel):
    name: Literal["python", "langgraph"]
    version: str | None = None  # "deliver/1"
    reason: str | None = None  # from workflow.admitted: why this executor
    available: bool = True  # False: it cannot run now (waiting_on says why)
    thread_id: str | None = None
    node: str | None = None  # "__end__" for a terminal workflow (X3)
    next: list[str] = []
    waiting_on: WaitingOnOut | None = None
    invocations: int = 0
    diverged: int = 0
    updated_at: str | None = None


class GraphNodeOut(BaseModel):
    name: str
    kind: Literal["phase", "await", "failure", "finish", "close"]
    # The declared edges (the recipe's for a phase; every other node for the
    # await node, which an answer can leave for any step). Routing is Core's.
    edges: list[str]


class GraphPointOut(BaseModel):
    node: str | None
    step_id: str | None
    save_id: str | None
    next: list[str]


class GraphOut(BaseModel):
    graph: str  # "deliver/1"; "python" for a Python workflow
    nodes: list[GraphNodeOut]
    position: ExecutorOut
    history: list[GraphPointOut]  # newest first, at most 50


class AcceptanceCheckOut(BaseModel):
    name: str
    ok: bool
    detail: str
    fix: str = ""


class ExecutorStatusOut(BaseModel):
    setting: Literal["python", "langgraph"]
    new_admissions: Literal["python", "langgraph"]
    reason: str
    acceptance: list[AcceptanceCheckOut]  # empty: not started
    saves_bytes: int | None = None


# P2c Task 7
class HelperOut(BaseModel):
    """One helper request. Never the brief or the result: both are text an
    agent wrote (`HelperTextOut`, fetched on request, shown as plain text)."""

    id: str
    kind: Literal["review", "research", "test", "implement"]
    state: str
    reason: str | None
    child_task_id: str | None
    child_title: str | None
    seen_sha7: str | None
    created_at: str
    # 028 Task 4: a `test` request's failed required checks per class
    # (regression, inherited, flaky, broken, unclassified); None otherwise
    classes: dict[str, int] | None = None
    # end 028 Task 4


class HelperOfOut(BaseModel):
    parent_id: str
    parent_title: str
    kind: Literal["review", "research", "test", "implement"]


class HelperTextOut(BaseModel):
    """Untrusted: the parent's brief and the helper's result (capped)."""

    id: str
    brief: str
    result: str | None


class HelperActedOut(BaseModel):
    note: str
    state: str


# end P2c Task 7


DeliveryOut.model_rebuild()
# end M5 Task 9


RunDetailOut.model_rebuild()
# M4 Task 17
InboxOut.model_rebuild()
CreatedTaskOut.model_rebuild()
TaskDetailOut.model_rebuild()
RepoOut.model_rebuild()
# end M4 Task 17


# repolish Task 14: the one Inbox (spec §12.2).
class InboxItemOut(BaseModel):
    key: str
    kind: Literal[
        "approval",
        "question",
        "stuck",
        "delivery",
        "stack_review",
        "finished",
        "paused",
        "proposal",  # P2c Task 7
        "push_ci",  # Orchestrator push_branch
    ]
    section: Literal["needs_you", "ready", "heads_up"]
    title: str
    detail: str
    at: str
    role: str | None
    href: str
    primary: str | None
    run_id: str | None
    question_id: str | None
    task_id: str | None


class InboxItemsOut(BaseModel):
    items: list[InboxItemOut]
    needs_you: int


class SnoozeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    until: AwareDatetime  # a zoneless time is 422


class SnoozedOut(BaseModel):
    until: str


class InboxOkOut(BaseModel):
    ok: bool


# end repolish Task 14


# workspace Task 2: the transcript read API (web/transcript_api.py)
class TranscriptEntryOut(BaseModel):
    seq: int  # the row's seq (a legacy run's: its event id)
    at: str
    kind: Literal["user", "assistant", "tool_use", "tool_result", "system"]
    source: str | None  # user: operator | orchestrator | core | step
    tool: str | None
    tool_id: str | None
    is_error: bool | None
    # a tool body over 16 KiB: its first 16 KiB (`preview`), the rest at
    # `body_url`; text (user, assistant, system) always comes whole
    body: str
    body_bytes: int  # the size before any cap, as recorded
    preview: bool
    body_url: str | None


class TranscriptPage(BaseModel):
    entries: list[TranscriptEntryOut]  # oldest first
    next_before: int | None  # pass as `before` for older entries
    legacy: bool  # a run from before the transcript: its events, mapped


# end workspace Task 2
