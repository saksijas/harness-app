"""Typed API responses: the OpenAPI schema the dashboard's client is built from.

Field names match the core dataclasses (`Model(**asdict(row))`), so the JSON
of the M1 endpoints is unchanged by typing them.
"""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class MeOut(BaseModel):
    email: str  # the Tailscale-User-Login header (Tailscale is the only lock)
    auth_enabled: bool  # always False: there is no sign-in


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


class EventOut(BaseModel):
    id: int
    at: str
    subject_type: str
    subject_id: str
    kind: str
    data: dict[str, Any]


class MessageOut(BaseModel):
    id: str
    direction: str
    channel: str
    text: str
    question_id: str | None
    created_at: str


class InboxOut(BaseModel):
    questions: list[QuestionOut]
    runs: list[RunOut]


class CreatedTaskOut(TaskOut):
    # Set when "start now" queued the task instead (no free slot, or every
    # account of its runtime disabled or cooling down): why it waits.
    note: str | None = None


class TaskDetailOut(TaskOut):
    runs: list[RunOut]
    events: list[dict[str, Any]]


class RunDetailOut(RunOut):
    events: list[dict[str, Any]]
    persona: "PersonaSnapshotOut"  # the legacy snapshot for a pre-M3b run
    setup: "SetupOut | None" = None  # None: the run started before M3b


class SentOut(BaseModel):
    status: Literal["sent", "queued"]


class ActiveRunOut(RunOut):
    title: str
    latest: EventOut | None  # newest assistant text or tool call
    pending_question_id: str | None


class OverviewOut(BaseModel):
    queue: list[TaskOut]
    drafts: list[TaskOut]
    runs: list[ActiveRunOut]
    pending_questions: int
    last_event_id: int  # the live stream continues after this id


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
    usage: list[UsageOut] = []
    usage_at: str | None = None
    # True while a "Check now" probe of this account is still running.
    checking: bool = False
    # end M3c Task 10


class CapacityOut(BaseModel):
    accounts: list[AccountOut]
    max_concurrent_runs: int
    active_runs: int


class RepoOut(BaseModel):
    alias: str
    default_branch: str
    roles: dict[str, str]
    allow_mcp: bool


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


RunDetailOut.model_rebuild()
