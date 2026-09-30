"""Shared immutable domain records."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class IssueState(StrEnum):
    """Private issue lifecycle states."""

    QUEUED = "queued"
    IN_DEVELOPMENT = "in_development"
    REVIEW = "review"
    QA = "qa"
    # INFRA-198 J1: merged, held short of Done until the configured
    # acceptance predicates are satisfied. Deliberately outside every
    # dispatchable filter: ``list_ranked`` selects only queued/blocked,
    # so a gated issue is never re-seated as new development work.
    POST_MERGE_ACCEPTANCE = "post_merge_acceptance"
    DONE = "done"
    PAUSED = "paused"
    BLOCKED = "blocked"


@dataclass(frozen=True, slots=True)
class AdmissionRequest:
    """An operator's explicit request to add one issue to the private queue."""

    issue_id: str
    project_key: str
    linear_priority: int
    admitted_by: str
    instruction_id: str
    dependency_ready: bool = True
    overlap_risk: int = 0
    #: INFRA-399: who asked for this admission, when a delegating caller
    #: (the Coordinator) named one. ``admitted_by`` is unchanged and
    #: stays the fixed authority marker ``_validate_admission`` requires
    #: ("operator"); this is the separate, optional "who asked" handle,
    #: recorded only on the ``issue.admitted`` (or, for a reopened
    #: ``done`` issue, ``issue.reactivated``) event payload. ``None``
    #: keeps that payload byte-identical to today's.
    requested_by: str | None = None


@dataclass(frozen=True, slots=True)
class QueuedIssue:
    """The durable queue representation of an admitted issue."""

    issue_id: str
    project_key: str
    linear_priority: int
    state: IssueState
    instruction_id: str
    dependency_ready: bool
    overlap_risk: int
    admitted_at: datetime
    updated_at: datetime
