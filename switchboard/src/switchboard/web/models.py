"""Typed API responses: the OpenAPI schema the dashboard's client is built from.

Field names match the core dataclasses (`Model(**asdict(row))`), so the JSON
of the M1 endpoints is unchanged by typing them.
"""

from typing import Any, Literal

from pydantic import BaseModel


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
    run_id: str
    kind: str
    body: dict[str, Any]
    status: str
    answer: dict[str, Any] | None
    answered_by: str | None
    answered_via: str | None
    answered_at: str | None
    created_at: str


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


class TaskDetailOut(TaskOut):
    runs: list[RunOut]
    events: list[dict[str, Any]]


class RunDetailOut(RunOut):
    events: list[dict[str, Any]]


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


class AccountOut(BaseModel):
    alias: str
    provider: str
    max_runs: int
    cooldown_until: str | None
    usable: bool
    active_runs: int


class CapacityOut(BaseModel):
    accounts: list[AccountOut]
    max_concurrent_runs: int
    active_runs: int


class RepoOut(BaseModel):
    alias: str
    default_branch: str


class QueueOut(BaseModel):
    queue: list[TaskOut]
