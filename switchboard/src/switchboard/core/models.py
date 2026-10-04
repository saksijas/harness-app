import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Self

ACTIVE_RUN_STATUSES = ("starting", "running", "waiting")
USER_ONLY_KINDS = ("permission", "approval", "decision", "failure")


@dataclass(frozen=True)
class Task:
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
    # M3b (migration 2), defaulted and last so positional constructors still work.
    mode: str = "code"
    persona_id: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


@dataclass(frozen=True)
class Run:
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
    # M3b (migration 2): frozen PersonaSnapshot / effective setup, NULL before M3b.
    persona_json: str | None = None
    setup_json: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


@dataclass(frozen=True)
class Question:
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

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        d = dict(row)
        d["body"] = json.loads(d.pop("body_json"))
        raw = d.pop("answer_json")
        d["answer"] = json.loads(raw) if raw else None
        return cls(**d)


MESSAGE_DIRECTIONS = ("user_to_orch", "orch_to_user", "core_to_user")


@dataclass(frozen=True)
class Message:
    id: str
    direction: str
    channel: str
    text: str
    question_id: str | None
    external_id: str | None
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


@dataclass(frozen=True)
class Event:
    id: int
    at: str
    subject_type: str
    subject_id: str
    kind: str
    data: dict[str, Any]

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        d = dict(row)
        d["data"] = json.loads(d.pop("data_json"))
        return cls(**d)


@dataclass(frozen=True)
class Account:
    """An account as the dashboard shows it: no config_dir."""

    alias: str
    provider: str
    max_runs: int
    cooldown_until: str | None
    usable: bool
    active_runs: int


@dataclass(frozen=True)
class Session:
    email: str
    created_at: str
    expires_at: str


@dataclass(frozen=True)
class PushSubscription:
    id: str
    endpoint: str
    p256dh: str
    auth: str
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


@dataclass(frozen=True)
class Reservation:
    id: str
    task_id: str
    run_id: str | None
    holder: str
    claimed_at: str
    released_at: str | None
    release_reason: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


@dataclass(frozen=True)
class Persona:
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
    seed_key: str | None
    archived: bool
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        d = dict(row)
        return cls(
            skills=json.loads(d.pop("skills_json")),
            plugins=json.loads(d.pop("plugins_json")),
            preferred_accounts=json.loads(d.pop("accounts_json")),
            archived=bool(d.pop("archived")),
            **d,
        )
