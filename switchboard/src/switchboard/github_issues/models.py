"""Value types for GitHub issues (P2b Task 2). Frozen; built only by api.py."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class GhIssue:
    node_id: str
    slug: str
    number: int
    url: str
    title: str
    body: str
    state: Literal["open", "closed"]
    state_reason: str | None
    labels: tuple[str, ...]
    assignees: tuple[str, ...]
    updated_at: str
    repository_url: str
    # Pair Task 22: set only by `list_updated(include_prs=True)`
    is_pr: bool = False
    # end Pair Task 22


@dataclass(frozen=True)
class GhComment:
    id: int
    author: str
    association: str
    body: str
    created_at: str


@dataclass(frozen=True)
class GhLabelEvent:
    id: int
    label: str
    actor: str
    event: Literal["labeled", "unlabeled"]
    created_at: str


@dataclass(frozen=True)
class RepoMeta:
    default_branch: str
    has_issues: bool
    can_push: bool
