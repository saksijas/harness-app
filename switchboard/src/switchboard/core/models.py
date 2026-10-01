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
