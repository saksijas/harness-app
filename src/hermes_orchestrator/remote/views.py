"""Phone-safe status read models with explicit safe fields (INFRA-174,
reworked for INFRA-284).

Every view field is constructed explicitly by name from a narrow input
contract — database rows and internal dataclasses never reach a view. Each
field is classified once, in :data:`_VERBATIM_FIELDS`: an explicit *safe*
field (a curated alias/slug, a closed-vocabulary state, a formatted
timestamp — the identifiers and status text this console exists to show)
is rendered exactly as given, with no vocabulary scan at all, because an
ordinary business name can legitimately contain a word like "environment"
without being a leak. Every other field — free text a real secret could
plausibly land in by accident, such as a stall summary or a pause reason —
is scanned against known secret vocabulary as a last-line guard: a hit
redacts only that one value to a static placeholder and journals a
``redaction_applied`` event (view, field, and matched term, never the
value) — the rest of the summary still renders, so one suspect word never
takes the whole dashboard down.

``review.pr_url`` is the one field with its own, stronger provenance check
(the byte-exact configured-repository match in ``_guard_pr_url``): that
check runs first and is the genuine access-control gate for review links
(``RedactionError`` / ``redaction_failure`` stays reserved for this kind of
un-renderable case), with the vocabulary scan applied only afterwards, as an
additional per-value guard over an already-proven-authentic URL.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, NoReturn, Protocol
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import (
    CURSOR_LIFETIME_SECONDS,
    EVENTS_COLUMNS,
    EventInput,
    canonical_event_digest,
    read_witness,
    witness_database_file,
    witness_lock,
    witness_path,
    write_witness_atomic,
)
from hermes_orchestrator.execution_occupancy import (
    ACTIVE_PACKET_STATES,
    BUILDER_CLAIM_ROLE,
    SessionWorkers,
    active_workers,
)
from hermes_orchestrator.explain import completion_times
from hermes_orchestrator.project_work_graph import (
    CancellationRecord,
    WorkGraph,
    WorkNode,
    cancellation_records,
    issue_node_id,
)
from hermes_orchestrator.scheduler import graph_snapshot
from hermes_orchestrator.task_edits import read_project_plans

logger = logging.getLogger(__name__)

# The only host a review link may ever point at. The templates render
# ``pr_url`` as a clickable anchor, so provenance is proven structurally
# before the value enters a renderable view: anything but the exact
# configured pull request URL fails the whole summary closed.
APPROVED_PR_HOST = "github.com"

_PULL_NUMBER = re.compile(r"[1-9][0-9]*")


class ResourceBand(StrEnum):
    """Closed phone-safe resource pressure vocabulary."""

    UNKNOWN = "unknown"
    GREEN = "green"
    YELLOW = "yellow"
    RED = "red"


class ContextBand(StrEnum):
    """Closed phone-safe context pressure vocabulary."""

    UNKNOWN = "unknown"
    OK = "ok"
    PREPARE = "prepare"
    ROTATE = "rotate"


# Known secret vocabulary; matching is case-insensitive substring. Applied
# only to fields NOT in ``_VERBATIM_FIELDS`` (INFRA-284): a hit there
# redacts that one value rather than failing the whole page (see
# ``_guard``). The first six terms are the plan-mandated floor; the rest
# cover credential vocabulary and the real Keychain service names this
# host uses.
FORBIDDEN_VALUE_TERMS: tuple[str, ...] = (
    "email",
    "phone",
    "token",
    "secret",
    "raw_output",
    "environment",
    "cookie",
    "credential",
    "password",
    "passwd",
    "authorization",
    "api_key",
    "apikey",
    "keychain",
    "signing",
    "private_key",
    "bearer",
    "argv",
    "env_var",
    "hermes-orchestrator-remote",
    "hermes-orchestrator-linear",
    "hermes-orchestrator-github",
    "hermes-orchestrator-circleci",
)


# The static text a redacted value renders as. Never a secret-shaped
# string itself, so it can never itself trip a downstream leakage sweep.
REDACTED_PLACEHOLDER = "[redacted]"

# The explicit safe-field allowlist (INFRA-284): (view, field) pairs that
# render verbatim, with no vocabulary scan at all. These are exactly the
# fields whose value space is a curated alias/slug, a closed enum, or a
# formatted timestamp -- all drawn from internal naming or configuration,
# never from arbitrary text a pasted secret could hide inside. An ordinary
# business name like "environment-alpha" is a completely normal alias, so
# scanning these at all only produces false positives (the INFRA-284
# defect).
#
# Every other string field -- the operator/system-authored free text
# (``stall_summary``, the ``reason``/``actor`` fields) where a real leak
# could plausibly land by accident, and ``review.pr_url``, a URL that could
# carry embedded credentials -- still passes through the vocabulary scan in
# ``_guard`` as a last-line guard; a hit there redacts just that value
# instead of failing the whole page. ``review.pr_url`` additionally has its
# own stronger, byte-exact provenance check (see ``_guard_pr_url``), which
# is the real access-control gate for review links and runs first.
_VERBATIM_FIELDS: frozenset[tuple[str, str]] = frozenset(
    {
        ("project", "project_alias"),
        ("project", "state"),
        ("worker", "worker_alias"),
        ("worker", "profile_alias"),
        ("worker", "project_alias"),
        ("worker", "state"),
        ("queue_item", "issue_alias"),
        ("queue_item", "project_alias"),
        ("queue_item", "state"),
        ("review", "issue_alias"),
        ("review", "project_alias"),
        ("review", "state"),
        ("review", "ci_status"),
        ("stall", "worker_alias"),
        ("stall", "project_alias"),
        ("system_state", "intent"),
        ("system_state", "phase"),
        ("project_pause", "project_alias"),
        ("project_pause", "paused_at"),
        # INFRA-350: ProjectionViewService's live dashboard projection.
        # Every entry below is a curated durable identifier (a work-graph
        # node/task id, a closed kind/state vocabulary word, a session or
        # cell id, a formatted timestamp) assembled by this codebase's own
        # naming, never arbitrary text a pasted secret could hide inside.
        # The genuinely free-text fields -- ``title``, ``readiness_reason``,
        # ``owner_role``, ``claims``, ``graph_wait_reason``, ``milestones`` -- are
        # deliberately left OUT of this set so they still go through the
        # vocabulary scan in ``_scan_and_redact`` below.
        ("projection_task", "task_id"),
        ("projection_task", "aliases"),
        ("projection_task", "issue_id"),
        ("projection_task", "kind"),
        ("projection_task", "state"),
        ("projection_task", "parent_task_id"),
        ("projection_task", "parent_task_ids"),
        ("projection_task", "parentage"),
        ("projection_task", "prerequisites"),
        ("projection_task", "owner_session"),
        ("projection_task", "linear_issue_id"),
        # Constructed by this service ONLY from the configured
        # ``linear_base_url`` plus ``linear_issue_id`` -- never from
        # externally supplied text -- so it carries no provenance risk
        # comparable to ``review.pr_url``.
        ("projection_task", "linear_url"),
        ("projection_worker", "session_id"),
        ("projection_worker", "cell_id"),
        ("projection_worker", "issue_ids"),
        ("projection_edge", "from_task_id"),
        ("projection_edge", "to_task_id"),
        ("projection_edge", "kind"),
        ("projection_project", "project_key"),
        ("projection_project", "graph_as_of"),
        ("projection_project", "selected_task_ids"),
        # Typed diagnostic codes only (e.g. "graph_error:RuntimeError",
        # "workers_unavailable", "unknown_project") -- never a raw
        # exception message or other free text.
        ("projection_project", "unavailable"),
        ("projection_snapshot", "generated_at"),
        ("projection_snapshot", "unavailable"),
        ("projection_changes", "changed_project_keys"),
        ("projection_changes", "changed_task_ids"),
    }
)


class RedactionError(RuntimeError):
    """A value failed a genuine provenance check; the view was not
    rendered. Reserved for cases like an unverifiable ``pr_url`` -- an
    ordinary vocabulary hit on a non-safe field redacts that value instead
    (see ``_guard``) and never raises this."""


class AuditEventSink(Protocol):
    """Destination for audit events, bound to the event store by the wiring."""

    def append(self, event: EventInput) -> None: ...


class _StrictView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProjectView(_StrictView):
    project_alias: str
    state: str
    age_seconds: int


class WorkerView(_StrictView):
    worker_alias: str
    profile_alias: str
    project_alias: str
    state: str
    age_seconds: int
    context_band: ContextBand


class QueueItemView(_StrictView):
    issue_alias: str
    project_alias: str
    state: str
    age_seconds: int


class ResourceView(_StrictView):
    band: ResourceBand
    available_memory_gib: float
    total_memory_gib: float
    load_one: float
    logical_cpus: int
    disk_free_gib: float


class ReviewView(_StrictView):
    issue_alias: str
    project_alias: str
    state: str
    pr_url: str
    ci_status: str
    age_seconds: int


class StallView(_StrictView):
    worker_alias: str
    project_alias: str
    stall_summary: str
    age_seconds: int
    checkpoint_eligible: bool


class SystemOperatingStateView(_StrictView):
    """The durable system_operating_state (INFRA-330), sanitized for the
    console. ``execution_allowed`` is exactly ``intent == "on" and phase
    == "on"``; any other combination is a held/wind-down state the
    console must surface, never silently paper over."""

    intent: str
    phase: str
    reason: str
    execution_allowed: bool


class ProjectPauseView(_StrictView):
    """One durable operator pause (``project_pauses``), sanitized."""

    project_alias: str
    reason: str
    actor: str
    paused_at: str


class OperationsSummary(_StrictView):
    projects: tuple[ProjectView, ...]
    workers: tuple[WorkerView, ...]
    queue: tuple[QueueItemView, ...]
    resources: ResourceView | None
    reviews: tuple[ReviewView, ...]
    stalls: tuple[StallView, ...]
    system_state: SystemOperatingStateView
    project_pauses: tuple[ProjectPauseView, ...]


@dataclass(frozen=True, slots=True)
class ProjectStatusInput:
    project_alias: str
    state: str
    age_seconds: int


@dataclass(frozen=True, slots=True)
class WorkerStatusInput:
    worker_alias: str
    profile_alias: str
    project_alias: str
    state: str
    age_seconds: int
    context_band: ContextBand


@dataclass(frozen=True, slots=True)
class QueueItemInput:
    issue_alias: str
    project_alias: str
    state: str
    age_seconds: int


@dataclass(frozen=True, slots=True)
class ResourceInput:
    band: ResourceBand
    available_memory_gib: float
    total_memory_gib: float
    load_one: float
    logical_cpus: int
    disk_free_gib: float


@dataclass(frozen=True, slots=True)
class ReviewInput:
    issue_alias: str
    project_alias: str
    state: str
    pr_url: str
    ci_status: str
    age_seconds: int


@dataclass(frozen=True, slots=True)
class StallInput:
    worker_alias: str
    project_alias: str
    stall_summary: str
    age_seconds: int
    checkpoint_eligible: bool


@dataclass(frozen=True, slots=True)
class SystemOperatingStateInput:
    intent: str
    phase: str
    reason: str
    execution_allowed: bool


@dataclass(frozen=True, slots=True)
class ProjectPauseInput:
    project_alias: str
    reason: str
    actor: str
    paused_at: str


class StatusSource(Protocol):
    """Narrow input contract the wiring adapts real stores onto."""

    def projects(self) -> Sequence[ProjectStatusInput]: ...

    def workers(self) -> Sequence[WorkerStatusInput]: ...

    def queue_items(self) -> Sequence[QueueItemInput]: ...

    def resources(self) -> ResourceInput | None: ...

    def reviews(self) -> Sequence[ReviewInput]: ...

    def stalls(self) -> Sequence[StallInput]: ...

    def system_state(self) -> SystemOperatingStateInput: ...

    def project_pauses(self) -> Sequence[ProjectPauseInput]: ...


class StatusViewService:
    """Assemble the phone-safe operations summary field by field."""

    def __init__(
        self,
        source: StatusSource,
        audit: AuditEventSink,
        *,
        github_repos: Mapping[str, str],
    ) -> None:
        self._source = source
        self._audit = audit
        # project_alias -> "owner/repo", the shape project configuration
        # already validates; threaded in by the wiring so no repository is
        # hard-coded here. Copied into a read-only view at construction so
        # later caller-side mutation cannot redirect provenance checks.
        self._github_repos: Mapping[str, tuple[str, str]] = MappingProxyType(
            {
                alias: tuple(repo.split("/", 1))
                for alias, repo in github_repos.items()
            }
        )

    def summary(self) -> OperationsSummary:
        return OperationsSummary(
            projects=tuple(
                ProjectView(
                    project_alias=self._guard(
                        "project", "project_alias", item.project_alias
                    ),
                    state=self._guard("project", "state", item.state),
                    age_seconds=item.age_seconds,
                )
                for item in self._source.projects()
            ),
            workers=tuple(
                WorkerView(
                    worker_alias=self._guard(
                        "worker", "worker_alias", item.worker_alias
                    ),
                    profile_alias=self._guard(
                        "worker", "profile_alias", item.profile_alias
                    ),
                    project_alias=self._guard(
                        "worker", "project_alias", item.project_alias
                    ),
                    state=self._guard("worker", "state", item.state),
                    age_seconds=item.age_seconds,
                    context_band=item.context_band,
                )
                for item in self._source.workers()
            ),
            queue=tuple(
                QueueItemView(
                    issue_alias=self._guard(
                        "queue_item", "issue_alias", item.issue_alias
                    ),
                    project_alias=self._guard(
                        "queue_item", "project_alias", item.project_alias
                    ),
                    state=self._guard("queue_item", "state", item.state),
                    age_seconds=item.age_seconds,
                )
                for item in self._source.queue_items()
            ),
            resources=self._resource_view(self._source.resources()),
            reviews=tuple(
                ReviewView(
                    issue_alias=self._guard("review", "issue_alias", item.issue_alias),
                    project_alias=self._guard(
                        "review", "project_alias", item.project_alias
                    ),
                    state=self._guard("review", "state", item.state),
                    pr_url=self._guard_pr_url(item.project_alias, item.pr_url),
                    ci_status=self._guard("review", "ci_status", item.ci_status),
                    age_seconds=item.age_seconds,
                )
                for item in self._source.reviews()
            ),
            stalls=tuple(
                StallView(
                    worker_alias=self._guard(
                        "stall", "worker_alias", item.worker_alias
                    ),
                    project_alias=self._guard(
                        "stall", "project_alias", item.project_alias
                    ),
                    stall_summary=self._guard(
                        "stall", "stall_summary", item.stall_summary
                    ),
                    age_seconds=item.age_seconds,
                    checkpoint_eligible=item.checkpoint_eligible,
                )
                for item in self._source.stalls()
            ),
            system_state=self._system_state_view(self._source.system_state()),
            project_pauses=tuple(
                ProjectPauseView(
                    project_alias=self._guard(
                        "project_pause", "project_alias", item.project_alias
                    ),
                    reason=self._guard("project_pause", "reason", item.reason),
                    actor=self._guard("project_pause", "actor", item.actor),
                    paused_at=self._guard(
                        "project_pause", "paused_at", item.paused_at
                    ),
                )
                for item in self._source.project_pauses()
            ),
        )

    def _system_state_view(
        self, item: SystemOperatingStateInput
    ) -> SystemOperatingStateView:
        return SystemOperatingStateView(
            intent=self._guard("system_state", "intent", item.intent),
            phase=self._guard("system_state", "phase", item.phase),
            reason=self._guard("system_state", "reason", item.reason),
            execution_allowed=item.execution_allowed,
        )

    def _resource_view(self, item: ResourceInput | None) -> ResourceView | None:
        if item is None:
            return None
        return ResourceView(
            band=item.band,
            available_memory_gib=item.available_memory_gib,
            total_memory_gib=item.total_memory_gib,
            load_one=item.load_one,
            logical_cpus=item.logical_cpus,
            disk_free_gib=item.disk_free_gib,
        )

    def _guard_pr_url(self, project_alias: str, value: str) -> str:
        # The repository is selected by the review's OWN project alias: a
        # link that is canonical for a different configured project is still
        # unprovable here, and an unmapped alias has no approved repository
        # at all — both fail the whole summary closed. This provenance
        # check runs BEFORE the vocabulary scan and is the real access
        # gate for review links; a value that fails it is never rendered,
        # redacted, or otherwise passed through.
        configured = self._github_repos.get(project_alias)
        if configured is None:
            self._reject_pr_url("unmapped_project")
        if not self._is_configured_pull_request(value, *configured):
            self._reject_pr_url("unverified_pr_link")
        # Only a proven-authentic link reaches the generic last-line guard,
        # so an unusual word in it (an unusually named repository, say)
        # redacts the link rather than failing the whole page.
        return self._guard("review", "pr_url", value)

    def _reject_pr_url(self, reason: str) -> NoReturn:
        # ``reason`` is closed static vocabulary; neither the URL nor the
        # project alias may appear in the payload or the exception text.
        self._audit.append(
            EventInput(
                event_type="redaction_failure",
                aggregate_type="remote_view",
                aggregate_id="review",
                payload={
                    "view": "review",
                    "field": "pr_url",
                    "reason": reason,
                },
                actor="remote",
            )
        )
        raise RedactionError(
            "review.pr_url is not the configured GitHub pull request "
            "URL for its project; view not rendered"
        )

    def _is_configured_pull_request(
        self, value: str, configured_owner: str, configured_repo: str
    ) -> bool:
        if not value.isascii():
            return False
        try:
            split = urlsplit(value)
        except ValueError:
            return False
        # The netloc equality is byte-exact, so credentials, ports, case
        # tricks, and lookalike hosts all fail here.
        if split.scheme != "https" or split.netloc != APPROVED_PR_HOST:
            return False
        segments = split.path.split("/")
        if len(segments) != 5 or segments[0] != "":
            return False
        owner, repo, literal, number = segments[1:]
        if (owner, repo, literal) != (configured_owner, configured_repo, "pull"):
            return False
        if _PULL_NUMBER.fullmatch(number) is None:
            return False
        # Exact reconstruction: any component the checks above did not
        # consume (query, fragment, encoding tricks) breaks this equality.
        return value == (
            f"https://{APPROVED_PR_HOST}/{owner}/{repo}/pull/{number}"
        )

    def _guard(self, view: str, field_name: str, value: str) -> str:
        """Render ``value`` verbatim for an explicit safe field (see
        :data:`_VERBATIM_FIELDS`) with no scan at all. Every other field is
        scanned as a last-line guard: a hit redacts only this one value to
        :data:`REDACTED_PLACEHOLDER` and journals ``redaction_applied`` —
        the summary still renders; a single suspect word never takes down
        the whole page."""

        if (view, field_name) in _VERBATIM_FIELDS:
            return value
        return _scan_and_redact(self._record_redaction, view, field_name, value)

    def _record_redaction(self, details: dict[str, str]) -> None:
        self._audit.append(
            EventInput(
                event_type="redaction_applied",
                aggregate_type="remote_view",
                aggregate_id=details["view"],
                payload=details,
                actor="remote",
            )
        )


def _scan_and_redact(
    record: Callable[[dict[str, str]], None], view: str, field_name: str, value: str
) -> str:
    """The shared last-line vocabulary scan every service's own
    ``_guard`` (:meth:`StatusViewService._guard`,
    :meth:`ProjectionViewService._guard`) falls through to for a field
    NOT in that service's own verbatim allowlist: a hit redacts only this
    one value to :data:`REDACTED_PLACEHOLDER` and calls ``record`` with
    the redaction facts (view, field and matched term, never the value)
    -- so one suspect word never takes the whole page down. Factored out
    (INFRA-350) so every service reuses exactly this mechanism rather
    than a second copy.

    ``record`` is a plain observation callback (P3): it is never trusted
    to succeed or to have any durable effect of its own -- a raising
    callback still redacts the value and never blocks or fails
    rendering. ``StatusViewService`` wires a closure that journals
    ``redaction_applied`` through its own audit sink (byte-identical to
    the pre-P3 behaviour); ``ProjectionViewService`` wires its optional
    ``observe`` hook (or a no-op) and appends nothing to the event
    journal -- rendering a projection is a pure read (P3)."""

    lowered = value.lower()
    for term in FORBIDDEN_VALUE_TERMS:
        if term in lowered:
            details = {"view": view, "field": field_name, "matched_term": term}
            # Diagnostic-only: the caller's observation of a redaction
            # must never prevent the redaction itself.
            with suppress(Exception):
                record(details)
            return REDACTED_PLACEHOLDER
    return value


#: INFRA-352: the free-text planning fields of a task plan. Each goes
#: through the same vocabulary scan as ``title``; a redacted field is
#: listed in ``redacted_fields`` so the dashboard shows it read-only and
#: can never save the placeholder back over the real text.
_PLAN_TEXT_FIELDS: tuple[str, ...] = ("title", "scope", "acceptance", "milestone")


def sanitize_plan(
    plan: Mapping[str, Any], record: Callable[[dict[str, str]], None]
) -> dict[str, Any]:
    """A copy of one task plan safe to hand a browser."""

    sanitized = dict(plan)
    redacted: list[str] = []
    for field_name in _PLAN_TEXT_FIELDS:
        value = sanitized.get(field_name)
        if isinstance(value, str):
            guarded = _scan_and_redact(record, "projection_plan", field_name, value)
            if guarded != value:
                redacted.append(field_name)
            sanitized[field_name] = guarded
    sanitized["redacted_fields"] = redacted
    return sanitized


# ---------------------------------------------------------------------------
# INFRA-350 slice A1: one live dashboard projection of projects, tasks and
# worker activity.
#
# Entry point: A2's GET routes (``remote/api.py``) and future CLI/console
# consumers -- this module is the sanitized read surface every one of them
# calls through, never a route reading ``project_work_graph``/
# ``execution_occupancy``/``events`` directly.
#
# State change: NONE. Every method here is a pure read; nothing in this
# section ever opens a write transaction or appends a domain event, except
# the SAME redaction-audit trail (``redaction_applied``) every other view
# in this module already uses via :func:`_scan_and_redact`.
#
# Identity and revision checks: ``ProjectionSnapshotView.revision`` is the
# events table's own ``max(sequence)`` read at the SAME committed
# ``Database.read_snapshot()`` cut as every graph/worker fact in that
# snapshot (see :class:`DatabaseProjectionSource`) -- never a wall-clock
# timestamp. A task's identity is its execution node
# (``WorkNode.execution_node or node_id``): a roadmap alias and the
# issue/packet it is bound to collapse into ONE task, never two.
#
# Recovery: an expired (``cursor`` beyond the current revision) or
# truncated (more than ``max_events`` rows available) cursor asks the
# caller to fall back to a fresh :meth:`ProjectionViewService.snapshot`
# rather than silently under-reporting; sequences are the events table's
# own durable autoincrement, so they survive a daemon restart unchanged.
#
# Refusal: a fact that could not be read (an unknown project key, a graph
# build failure, an unreadable worker count) becomes a typed entry in the
# relevant ``unavailable`` tuple with empty/zero data for that one fact --
# never a raised error, never a guessed value, and never silently omitted.
# ---------------------------------------------------------------------------


class TaskProjectionView(_StrictView):
    """One consolidated unit of work -- an issue, a packet, or an unbound
    roadmap node -- as the live dashboard projection reports it.

    ``task_id`` is the execution identity (``WorkNode.execution_node or
    node_id``); ``aliases`` lists EVERY node id (including the executor's
    own) that resolves to this same ``task_id`` -- a roadmap node bound to
    an issue and that issue's own node collapse into one
    ``TaskProjectionView`` whose ``aliases`` names both. ``parent_task_id``
    comes from the durable ``kind='parent'`` graph edge
    (``WorkNode.parent_node_id``), mapped through the same alias dedupe --
    deliberately independent of ``prerequisites`` (the durable
    ``kind='prerequisite'`` edges): a packet's parent issue is never one of
    its prerequisites, and a prerequisite is never treated as parentage.
    ``readiness_reason`` is the graph's own ``parked_reason`` verbatim (the
    exact wording ``project_work_graph.build_graph`` already computes --
    "waiting on ...", "already leased", "blocked", "missing execution
    binding", ...), or ``None`` exactly when ``dispatch_eligible`` is
    ``True``.

    ``parent_task_ids``/``parentage`` (P5): every canonical parent named
    by ANY node in this task's alias group, deduplicated and sorted --
    never just the first one found, since two legal aliases bound to the
    same execution identity can carry distinct durable parents.
    ``parentage`` is ``"none"`` (no node in the group names a parent),
    ``"exact"`` (every parent resolves to the same one canonical id), or
    ``"ambiguous"`` (more than one distinct canonical parent).
    ``parent_task_id`` is set ONLY when ``parentage == "exact"`` -- never
    a guessed "first" parent.
    """

    task_id: str
    aliases: tuple[str, ...]
    issue_id: str | None
    title: str
    kind: str
    state: str
    parent_task_id: str | None
    parent_task_ids: tuple[str, ...]
    parentage: str
    prerequisites: tuple[str, ...]
    dependency_ready: bool
    dispatch_eligible: bool
    readiness_reason: str | None
    authorized: bool
    optional: bool
    owner_role: str | None
    owner_session: str | None
    claims: tuple[str, ...]
    priority: int | None
    linear_issue_id: str | None
    linear_url: str | None
    #: INFRA-352: the task's editable plan -- present only when exactly one
    #: ``roadmap:`` alias carries it (see :func:`task_edits.read_plan_in`):
    #: ``node_id``/``revision`` for the compare-and-set, the planning
    #: fields, and ``linear`` synchronization facts (local-only, link
    #: validation, pending/retrying/applied/failed sync) kept separate
    #: from the committed local values. ``None`` for an issue or packet
    #: task with no roadmap plan: its text is owned elsewhere.
    plan: dict[str, Any] | None = None
    #: INFRA-565: when this task finished -- ``explain.completion_times``
    #: for the task's own node, else any alias's (the merge/settlement
    #: time the board's merged window uses) -- set only for a ``done``
    #: task, ``None`` for unfinished work and for finished work with no
    #: recorded time. The console's History timeline orders by it.
    completed_at: str | None = None
    #: INFRA-609: why and when a ``cancelled`` task was cancelled, and
    #: what replaced it -- the console's Cancelled section reads it.
    #: ``reason`` is ``obsolete``/``duplicate``/``superseded``
    #: (``reason_recorded`` is ``False`` when it was inferred from a legacy
    #: row's note); ``replaced_by`` is the replacement's task id (through
    #: the same alias dedupe as ``prerequisites``); ``cancelled_at`` is a
    #: stored timestamp; ``note`` the free-text reason. ``None`` for a
    #: live task. A cancelled task with no roadmap record (a failed or
    #: rejected packet, unstarted work on a closed issue) reads as
    #: ``obsolete`` with ``reason_recorded`` ``False``, its parked reason
    #: as ``note`` and ``cancelled_at`` ``None``. ``None`` again when the
    #: cancellation records could not be read.
    cancellation: dict[str, Any] | None = None


class WorkerProjectionView(_StrictView):
    """One active Builder session's worker accounting
    (:func:`hermes_orchestrator.execution_occupancy.active_workers`),
    sanitized. ``issue_ids`` is best-effort REPORTING for this one
    session/cell only -- never re-derive ``workers`` from its length."""

    session_id: str
    cell_id: str
    live_executions: int
    reserved_packets: int
    workers: int
    issue_ids: tuple[str, ...]


class EdgeProjectionView(_StrictView):
    """One durable prerequisite edge, re-keyed onto task ids (after alias
    dedupe) and deduplicated -- never a raw ``work_edges`` row."""

    from_task_id: str
    to_task_id: str
    kind: str


class ProjectProjectionView(_StrictView):
    """One project's live projection as of one bounded read.

    ``milestones``/``milestones_available`` (INFRA-350 slice A1): no
    milestone facts exist durably yet, so ``milestones`` is always empty
    and ``milestones_available`` is always ``False`` -- never inferred
    from ``tasks``. ``selected_task_ids`` is
    ``scheduler.select_dispatch``'s own selection, mapped through the same
    alias dedupe. ``unavailable`` names, per this ONE project, every fact
    that could not be read (e.g. ``"unknown_project"``,
    ``"graph_error:RuntimeError"``, ``"workers_unavailable"``) -- when the
    graph itself is unavailable, ``tasks``/``edges``/``selected_task_ids``
    are empty and ``worker_limit`` is ``None``, never guessed.
    """

    project_key: str
    milestones: tuple[str, ...]
    milestones_available: bool
    tasks: tuple[TaskProjectionView, ...]
    edges: tuple[EdgeProjectionView, ...]
    workers: tuple[WorkerProjectionView, ...]
    worker_count: int | None
    worker_limit: int | None
    graph_as_of: str
    graph_wait_reason: str | None
    selected_task_ids: tuple[str, ...]
    unavailable: tuple[str, ...]


class ProjectionSnapshotView(_StrictView):
    """The whole bounded live projection as of one committed read cut.

    ``revision`` is ``events``' own ``max(sequence)`` at the SAME
    ``Database.read_snapshot()`` cut every project's facts were read from.
    ``cursor`` (P1, token v2 -- correction c826b827 (c)) is the OPAQUE
    token naming that same durable position, self-bound as its own
    issuing head (``f"{sequence}:{event_id}:{head_sequence}
    :{head_event_id}"``, anchor and head the same row here -- ``"0:"``
    for an empty journal) -- this, not the bare integer ``revision``, is
    what a caller must pass to :meth:`ProjectionViewService.changes`
    next: BOTH the anchor row and the issuing head row are re-proved
    against this exact durable position on every call (see the module
    comment above :func:`_decode_cursor`), so a cursor from a foreign
    journal, or a clone/restore that shares only ONE row with the true
    journal, is detected even when an integer sequence happens to
    coincide. ``truncated`` is ``True`` when more projects were
    requested or available than the service's bound allowed. ``stale``
    is ``False`` for an ordinary live read; ``DatabaseProjectionSource``
    (correction f73d2036, DESIGN 1) sets it ``True`` when THIS handle's
    open database file no longer matches the identity it captured at
    construction (its path now resolves to a DIFFERENT file) -- the
    projects/tasks/workers above still reflect this handle's own
    internally-consistent (if now orphaned) read, but ``cursor`` is the
    inert genesis sentinel, never a token that could be mistaken for a
    live, trustworthy position. Also reserved, as before, for a caller
    that replays an older stored snapshot rather than reading live.
    """

    revision: int
    cursor: str
    generated_at: str
    projects: tuple[ProjectProjectionView, ...]
    truncated: bool
    stale: bool
    unavailable: tuple[str, ...]


class ProjectionChangesView(_StrictView):
    """The incremental-refresh answer to "what changed since ``cursor``".

    ``cursor`` is the opaque token the caller sent, echoed back;
    ``next_cursor`` (P1, token v2 -- correction c826b827 (c)) is the
    token to pass on the NEXT call -- the last event actually scanned
    here re-bound to THIS CALL's own issuing head, or ``cursor``
    unchanged when nothing new was found. ``expired`` is ``True`` when
    ``cursor`` is malformed (including an old v1 two-part token, which
    carries no head to re-prove), names a sequence whose durable
    ``event_id`` no longer matches, or names an issuing head whose
    durable ``event_id`` no longer matches (a foreign journal, a
    rewind/restore, or a clone/restore that shares only the anchor row
    with the true journal but diverged before the issuing head -- each
    proved by an exact re-read at the SAME snapshot cut, never by
    comparing bare integers), or is a stale sequence beyond what this
    journal now proves. ``truncated`` is ``True`` when more than the
    service's bound of events exist after ``cursor``. Either one sets
    ``snapshot_required`` -- the caller must fall back to
    :meth:`ProjectionViewService.snapshot` rather than trust this partial
    answer; ``snapshot_required`` is ALSO set when a projection-affecting
    event in this batch could not be attributed to an exact project/task
    identity (see :data:`_PROJECTION_AFFECTING_AGGREGATE_TYPES`) -- an
    under-reported change is never silently trusted. Noise events (not in
    that closed set) count toward ``event_count`` but never invent an
    identity. ``changed_project_keys``/``changed_task_ids`` are derived
    only from explicit aggregate/payload/durable-ownership identity --
    never inferred from free text.
    """

    cursor: str
    next_cursor: str
    revision: int
    expired: bool
    snapshot_required: bool
    changed_project_keys: tuple[str, ...]
    changed_task_ids: tuple[str, ...]
    event_count: int
    truncated: bool


class ProjectionSource(Protocol):
    """Narrow input contract :class:`ProjectionViewService` adapts a real
    store onto -- :class:`DatabaseProjectionSource` is the production
    implementation; a test double can implement this directly."""

    def snapshot(
        self, project_keys: Sequence[str] | None, *, max_projects: int
    ) -> ProjectionSnapshotView: ...

    def changes(self, cursor: str, *, limit: int) -> ProjectionChangesView: ...


class ProjectionViewService:
    """The sanitized read surface A2's routes call for the live dashboard
    projection: bounds project/event selection, applies the SAME
    redaction discipline (:data:`_VERBATIM_FIELDS`/:func:`_scan_and_redact`)
    the status views already use to every free-text field
    (``title``, ``readiness_reason``, ``claims``, ``graph_wait_reason``,
    ``milestones``), and -- only when a base URL is actually configured --
    fills in ``linear_url`` from a task's already-derived
    ``linear_issue_id``. Never constructs a Linear URL otherwise.

    P3: rendering a projection is a pure read -- it never appends to the
    event journal on its own initiative. ``audit`` (optional, positional
    for unit-level backward compatibility with the pre-P3 constructor
    shape) and ``observe`` (the new, keyword-only, non-domain observation
    hook) are two ways to LEARN about a redaction, never two ways to
    cause one: when ``audit`` is given, a redaction appends the exact
    same ``redaction_applied`` ``EventInput`` the status views already
    journal through their own sink (byte-identical shape) -- this exists
    so a caller (or a direct unit test) that already holds an
    ``AuditEventSink`` keeps working unchanged. When only ``observe`` is
    given, the redaction facts go to that callback instead, and NOTHING
    is appended to the journal. With neither, redaction is silent
    (still applied, just unobserved).

    PRODUCTION wiring (``remote/serve.py``) passes ONLY ``observe`` --
    never a transactional ``audit`` sink -- so every real GET through
    this service is a genuine zero-write read; that read-only guarantee
    is proved by the production-wiring test in ``tests/remote/
    test_api.py``, not by this service silently ignoring a sink it was
    explicitly constructed with. A caller (or unit test) that passes
    ``audit`` is deliberately opting into the pre-P3, event-appending
    behavior for that one instance.
    """

    def __init__(
        self,
        source: ProjectionSource,
        audit: AuditEventSink | None = None,
        *,
        observe: Callable[[dict[str, str]], None] | None = None,
        max_projects: int = 8,
        max_events: int = 500,
        linear_base_url: str | None = None,
    ) -> None:
        self._source = source
        self._audit = audit
        if audit is not None:
            self._record: Callable[[dict[str, str]], None] = self._record_via_audit
        elif observe is not None:
            self._record = observe
        else:
            self._record = lambda details: None
        self._max_projects = max_projects
        self._max_events = max_events
        self._linear_base_url = linear_base_url

    def _record_via_audit(self, details: dict[str, str]) -> None:
        # Byte-identical to ``StatusViewService._record_redaction`` --
        # the one place both services still agree an ``AuditEventSink``
        # redaction event is shaped.
        assert self._audit is not None
        self._audit.append(
            EventInput(
                event_type="redaction_applied",
                aggregate_type="remote_view",
                aggregate_id=details["view"],
                payload=details,
                actor="remote",
            )
        )

    def snapshot(self, project_keys: Sequence[str] | None) -> ProjectionSnapshotView:
        bounded_keys: Sequence[str] | None
        requested_more_than_bound = False
        if project_keys is not None:
            keys = tuple(project_keys)
            bounded_keys = keys[: self._max_projects]
            requested_more_than_bound = len(keys) > self._max_projects
        else:
            bounded_keys = None

        raw = self._source.snapshot(bounded_keys, max_projects=self._max_projects)
        projects = tuple(self._sanitize_project(project) for project in raw.projects)
        return raw.model_copy(
            update={
                "projects": projects,
                "truncated": raw.truncated or requested_more_than_bound,
                "generated_at": self._guard(
                    "projection_snapshot", "generated_at", raw.generated_at
                ),
                "unavailable": self._guard_seq(
                    "projection_snapshot", "unavailable", raw.unavailable
                ),
            }
        )

    def changes(
        self, cursor: str, *, limit: int | None = None
    ) -> ProjectionChangesView:
        # A caller's explicit ``limit`` may only NARROW the server
        # bound, never widen it -- ``limit=0`` is a genuine zero-event
        # request, not "unset" (the pre-fix ``limit or ...`` treated
        # them identically and widened a 0 up to ``max_events``).
        bounded_limit = (
            self._max_events if limit is None else max(0, min(limit, self._max_events))
        )
        raw = self._source.changes(cursor, limit=bounded_limit)
        return raw.model_copy(
            update={
                "changed_project_keys": self._guard_seq(
                    "projection_changes",
                    "changed_project_keys",
                    raw.changed_project_keys,
                ),
                "changed_task_ids": self._guard_seq(
                    "projection_changes", "changed_task_ids", raw.changed_task_ids
                ),
            }
        )

    def _sanitize_project(
        self, project: ProjectProjectionView
    ) -> ProjectProjectionView:
        return project.model_copy(
            update={
                "project_key": self._guard(
                    "projection_project", "project_key", project.project_key
                ),
                "milestones": self._guard_seq(
                    "projection_project", "milestones", project.milestones
                ),
                "tasks": tuple(self._sanitize_task(task) for task in project.tasks),
                "edges": tuple(self._sanitize_edge(edge) for edge in project.edges),
                "workers": tuple(
                    self._sanitize_worker(worker) for worker in project.workers
                ),
                "graph_as_of": self._guard(
                    "projection_project", "graph_as_of", project.graph_as_of
                ),
                "graph_wait_reason": (
                    self._guard(
                        "projection_project",
                        "graph_wait_reason",
                        project.graph_wait_reason,
                    )
                    if project.graph_wait_reason is not None
                    else None
                ),
                "selected_task_ids": self._guard_seq(
                    "projection_project",
                    "selected_task_ids",
                    project.selected_task_ids,
                ),
                "unavailable": self._guard_seq(
                    "projection_project", "unavailable", project.unavailable
                ),
            }
        )

    def _sanitize_task(self, task: TaskProjectionView) -> TaskProjectionView:
        linear_url = task.linear_url
        if (
            linear_url is None
            and task.linear_issue_id is not None
            and self._linear_base_url
        ):
            linear_url = f"{self._linear_base_url.rstrip('/')}/{task.linear_issue_id}"
        return task.model_copy(
            update={
                "task_id": self._guard("projection_task", "task_id", task.task_id),
                "aliases": self._guard_seq(
                    "projection_task", "aliases", task.aliases
                ),
                "issue_id": self._guard_optional(
                    "projection_task", "issue_id", task.issue_id
                ),
                "title": self._guard("projection_task", "title", task.title),
                "kind": self._guard("projection_task", "kind", task.kind),
                "state": self._guard("projection_task", "state", task.state),
                "parent_task_id": self._guard_optional(
                    "projection_task", "parent_task_id", task.parent_task_id
                ),
                "parent_task_ids": self._guard_seq(
                    "projection_task", "parent_task_ids", task.parent_task_ids
                ),
                "parentage": self._guard(
                    "projection_task", "parentage", task.parentage
                ),
                "prerequisites": self._guard_seq(
                    "projection_task", "prerequisites", task.prerequisites
                ),
                "owner_role": self._guard_optional(
                    "projection_task", "owner_role", task.owner_role
                ),
                "owner_session": self._guard_optional(
                    "projection_task", "owner_session", task.owner_session
                ),
                "claims": self._guard_seq(
                    "projection_task", "claims", task.claims
                ),
                "readiness_reason": self._guard_optional(
                    "projection_task", "readiness_reason", task.readiness_reason
                ),
                "linear_issue_id": self._guard_optional(
                    "projection_task", "linear_issue_id", task.linear_issue_id
                ),
                "linear_url": self._guard_optional(
                    "projection_task", "linear_url", linear_url
                ),
                "plan": (
                    None
                    if task.plan is None
                    else sanitize_plan(task.plan, self._record)
                ),
                "cancellation": (
                    None
                    if task.cancellation is None
                    else {
                        **task.cancellation,
                        "replaced_by": self._guard_optional(
                            "projection_task",
                            "cancellation_replaced_by",
                            task.cancellation["replaced_by"],
                        ),
                        "note": self._guard_optional(
                            "projection_task",
                            "cancellation_note",
                            task.cancellation["note"],
                        ),
                    }
                ),
            }
        )

    def _sanitize_worker(self, worker: WorkerProjectionView) -> WorkerProjectionView:
        return worker.model_copy(
            update={
                "session_id": self._guard(
                    "projection_worker", "session_id", worker.session_id
                ),
                "cell_id": self._guard(
                    "projection_worker", "cell_id", worker.cell_id
                ),
                "issue_ids": self._guard_seq(
                    "projection_worker", "issue_ids", worker.issue_ids
                ),
            }
        )

    def _sanitize_edge(self, edge: EdgeProjectionView) -> EdgeProjectionView:
        return edge.model_copy(
            update={
                "from_task_id": self._guard(
                    "projection_edge", "from_task_id", edge.from_task_id
                ),
                "to_task_id": self._guard(
                    "projection_edge", "to_task_id", edge.to_task_id
                ),
                "kind": self._guard("projection_edge", "kind", edge.kind),
            }
        )

    def _guard(self, view: str, field_name: str, value: str) -> str:
        if (view, field_name) in _VERBATIM_FIELDS:
            return value
        return _scan_and_redact(self._record, view, field_name, value)

    def _guard_optional(
        self, view: str, field_name: str, value: str | None
    ) -> str | None:
        if value is None:
            return None
        return self._guard(view, field_name, value)

    def _guard_seq(
        self, view: str, field_name: str, values: tuple[str, ...]
    ) -> tuple[str, ...]:
        return tuple(self._guard(view, field_name, value) for value in values)


# INFRA-350: an issue id that "looks like a Linear identifier" -- this
# codebase's own convention (e.g. "INFRA-350"): an all-caps team key, a
# hyphen, and a bare number. Never a guess at Linear's real schema, just
# the shape every issue id in this codebase already has.
_LINEAR_ISSUE_ID_RE = re.compile(r"^[A-Z][A-Z0-9]*-[0-9]+$")


def _linear_issue_id(issue_id: str | None) -> str | None:
    if issue_id is not None and _LINEAR_ISSUE_ID_RE.fullmatch(issue_id):
        return issue_id
    return None


def _project_from_graph(
    graph: WorkGraph,
    plans: Mapping[str, dict[str, Any]] | None = None,
    completions: Mapping[str, str] | None = None,
    cancellations: Mapping[str, CancellationRecord] | None = None,
) -> tuple[
    tuple[TaskProjectionView, ...], tuple[EdgeProjectionView, ...], dict[str, str]
]:
    """Derive this project's tasks/edges from an already-built
    :class:`~hermes_orchestrator.project_work_graph.WorkGraph`, deduping
    every roadmap alias onto its executor's task id (see
    :class:`TaskProjectionView`). Returns the task/edge views plus the
    ``node_id -> task_id`` map the caller reuses to project
    ``select_dispatch``'s own selection onto the same task ids.
    """

    nodes_by_id: dict[str, WorkNode] = {node.node_id: node for node in graph.nodes}
    task_id_by_node: dict[str, str] = {}
    groups: dict[str, list[WorkNode]] = {}
    for node in graph.nodes:
        identity = node.execution_node or node.node_id
        task_id_by_node[node.node_id] = identity
        groups.setdefault(identity, []).append(node)

    tasks: list[TaskProjectionView] = []
    for task_id, group_nodes in groups.items():
        # The executor's own node when it exists in this graph (the
        # common case); otherwise fall back to the first alias -- a
        # dangling binding whose target does not resolve still gets a
        # task, never a raised error (see ``build_graph``'s own
        # "execution binding does not resolve" reason on the alias).
        primary = nodes_by_id.get(task_id, group_nodes[0])
        aliases = tuple(sorted(node.node_id for node in group_nodes))

        dispatch_eligible = any(node.dispatch_eligible for node in group_nodes)
        dependency_ready = all(node.dependency_ready for node in group_nodes)
        if dispatch_eligible:
            readiness_reason = None
        else:
            reasons = [node.parked_reason for node in group_nodes if node.parked_reason]
            # The target's own generic "execution represented by ..."
            # bookkeeping reason (set once it has a bound alias) is never
            # the useful reason to surface when an alias in the SAME
            # group carries its own, more specific one.
            specific = [
                reason
                for reason in reasons
                if not reason.startswith("execution represented by")
            ]
            readiness_reason = (
                specific[0] if specific else (reasons[0] if reasons else None)
            )

        prerequisite_task_ids = tuple(
            sorted(
                {
                    task_id_by_node.get(prereq, prereq)
                    for node in group_nodes
                    for prereq in node.prerequisites
                }
            )
        )

        # Parentage (``kind='parent'``) is read-only presentation, never
        # gating -- and it typically lives on the ROADMAP ALIAS's own
        # node, not the executor, so EVERY node in the group is checked
        # and EVERY parent it names is collected (P5): two legal aliases
        # bound to the same execution identity can carry distinct
        # durable parents (``build_graph`` guarantees at most one
        # ``kind='parent'`` row per node, never across the whole group),
        # so picking the first one found depends on iteration order --
        # the defect this replaces. A parent that is itself an alias is
        # resolved through the SAME ``task_id_by_node`` map used
        # everywhere else in this function, so a parent alias that
        # collapses reports its canonical id.
        parent_candidates: set[str] = {
            task_id_by_node.get(node.parent_node_id, node.parent_node_id)
            for node in group_nodes
            if node.parent_node_id is not None
        }
        parent_task_ids = tuple(sorted(parent_candidates))
        if not parent_task_ids:
            parentage = "none"
            parent_task_id: str | None = None
        elif len(parent_task_ids) == 1:
            parentage = "exact"
            parent_task_id = parent_task_ids[0]
        else:
            parentage = "ambiguous"
            parent_task_id = None

        roadmap_aliases = [
            node.node_id for node in group_nodes if node.kind == "roadmap"
        ]
        plan = (
            plans.get(roadmap_aliases[0])
            if plans is not None and len(roadmap_aliases) == 1
            else None
        )
        completed_at: str | None = None
        if primary.state == "done" and completions:
            completed_at = completions.get(primary.node_id) or max(
                (
                    completions[node.node_id]
                    for node in group_nodes
                    if node.node_id in completions
                ),
                default=None,
            )
        cancellation: dict[str, Any] | None = None
        if primary.state == "cancelled" and cancellations is not None:
            record = next(
                (
                    cancellations[node.node_id]
                    for node in group_nodes
                    if node.node_id in cancellations
                ),
                None,
            )
            if record is not None:
                cancellation = {
                    "reason": record.reason,
                    "reason_recorded": record.reason_recorded,
                    "replaced_by": record.replaced_by,
                    "cancelled_at": record.cancelled_at,
                    "note": record.note,
                }
            else:
                # INFRA-609: a group the graph projects as cancelled with no
                # roadmap record (a failed/rejected packet, or unstarted
                # work on a done or unadmitted issue) is no longer needed;
                # its own parked reason says why. The projection carries
                # no timestamp for it, so no date is claimed.
                cancellation = {
                    "reason": "obsolete",
                    "reason_recorded": False,
                    "replaced_by": None,
                    "cancelled_at": None,
                    "note": readiness_reason,
                }
        tasks.append(
            TaskProjectionView(
                plan=plan,
                completed_at=completed_at,
                cancellation=cancellation,
                task_id=task_id,
                aliases=aliases,
                issue_id=primary.issue_id,
                title=primary.title,
                kind=primary.kind,
                state=primary.state,
                parent_task_id=parent_task_id,
                parent_task_ids=parent_task_ids,
                parentage=parentage,
                prerequisites=prerequisite_task_ids,
                dependency_ready=dependency_ready,
                dispatch_eligible=dispatch_eligible,
                readiness_reason=readiness_reason,
                authorized=all(node.authorized for node in group_nodes),
                optional=any(node.optional for node in group_nodes),
                owner_role=primary.owner_role,
                owner_session=primary.owner_session,
                claims=tuple(primary.claims),
                priority=primary.priority,
                linear_issue_id=_linear_issue_id(primary.issue_id),
                linear_url=None,
            )
        )
    # A replacement is named by node id: report the task it belongs to.
    tasks = [
        task.model_copy(
            update={
                "cancellation": {
                    **task.cancellation,
                    "replaced_by": task_id_by_node.get(
                        task.cancellation["replaced_by"],
                        task.cancellation["replaced_by"],
                    ),
                }
            }
        )
        if task.cancellation and task.cancellation["replaced_by"]
        else task
        for task in tasks
    ]
    tasks.sort(key=lambda task: task.task_id)

    edge_set: set[tuple[str, str, str]] = set()
    for edge in graph.edges:
        from_task = task_id_by_node.get(edge.from_node, edge.from_node)
        to_task = task_id_by_node.get(edge.to_node, edge.to_node)
        if from_task == to_task:
            continue
        edge_set.add((from_task, to_task, edge.kind))
    edges = tuple(
        EdgeProjectionView(from_task_id=from_task, to_task_id=to_task, kind=kind)
        for from_task, to_task, kind in sorted(edge_set)
    )

    return tuple(tasks), edges, task_id_by_node


class DatabaseProjectionSource(ProjectionSource):
    """The production :class:`ProjectionSource`: every project's tasks,
    edges and workers, read from ``project_work_graph.build_graph`` /
    ``scheduler.graph_snapshot`` and ``execution_occupancy.active_workers``
    at ONE committed :meth:`~hermes_orchestrator.db.Database.read_snapshot`
    cut, alongside the events table's own ``max(sequence)`` -- so
    ``revision`` and every fact it accompanies are always the same durable
    cut, including after a restart.
    """

    def __init__(
        self,
        database: Database,
        *,
        slot_limit: Callable[[str], int],
        project_keys: Callable[[], Sequence[str]],
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._slot_limit = slot_limit
        self._project_keys = project_keys
        self._now = now or (lambda: datetime.now(UTC))
        # DESIGN 1 (correction f73d2036): the OPEN file's own identity,
        # captured ONCE, here, at construction -- see
        # :func:`_open_file_identity`'s own docstring for exactly why
        # this is the closest available point to ``Database.open()``
        # without a ``db.py`` change, and the tiny, documented window
        # that remains.
        self._open_file_identity = _open_file_identity(database)

    def snapshot(
        self, project_keys: Sequence[str] | None, *, max_projects: int
    ) -> ProjectionSnapshotView:
        known = tuple(self._project_keys())
        requested = tuple(project_keys) if project_keys is not None else known
        bounded = requested[:max_projects]
        truncated = len(requested) > max_projects
        known_set = set(known)
        now = self._now()

        # DESIGN 1 (correction f73d2036): see :meth:`changes`'s own
        # identical guard for the full rationale. A snapshot has no
        # ``expired`` field to signal refusal with, so a mismatch here
        # is surfaced through ``stale`` (documented as reserved for
        # exactly this "do not trust this as fresh" case) plus the same
        # ``projection.file_replaced`` warning, and the returned
        # ``cursor`` is the inert genesis sentinel -- never a token that
        # could be mistaken for a live, trustworthy position.
        current_open_file_identity = _open_file_identity(self._database)
        file_replaced = current_open_file_identity != self._open_file_identity
        if file_replaced:
            logger.warning(
                "projection.file_replaced: this handle's open database "
                "file no longer matches the identity captured at "
                "construction; snapshot marked stale"
            )

        with self._database.read_snapshot() as snap:
            revision = int(
                snap.scalar("SELECT coalesce(max(sequence), 0) FROM events") or 0
            )
            # Read from ``snap`` -- the SAME committed cut every other
            # fact in this snapshot is read from (correction 77c17d9c):
            # the durable per-journal LINEAGE identity plus the
            # per-path instance WITNESS incarnation (correction 26da4f3),
            # combined with this handle's OWN captured open-file identity
            # (correction f73d2036, DESIGN 1), never OS file identity
            # alone or a content fingerprint alone.
            journal_id = _journal_identity(snap)
            signing_key = _journal_signing_key(snap)
            head_digest_for_witness = _digest_at_sequence(snap, revision)
            witness_incarnation = _resolve_incarnation(
                snap,
                self._database,
                journal_id=journal_id,
                revision=revision,
                head_digest=head_digest_for_witness,
            )
            if file_replaced:
                cursor = "0:"
            else:
                incarnation = _token_binding(
                    journal_id=journal_id,
                    open_file_identity=self._open_file_identity,
                    witness_incarnation=witness_incarnation,
                )
                cursor = _cursor_for_sequence(
                    snap,
                    revision,
                    journal_id,
                    incarnation,
                    signing_key=signing_key,
                    issued_at=now,
                )
            projects = tuple(
                self._project_snapshot(snap, key, now=now)
                if key in known_set
                else _unknown_project(key, now=now)
                for key in bounded
            )

        return ProjectionSnapshotView(
            revision=revision,
            cursor=cursor,
            generated_at=now.isoformat(),
            projects=projects,
            truncated=truncated,
            stale=file_replaced,
            unavailable=(),
        )

    def _project_snapshot(
        self, snap: Database, project_key: str, *, now: datetime
    ) -> ProjectProjectionView:
        # P4: the graph/selection facts and the worker/occupancy facts
        # are read INDEPENDENTLY, each in its own try block, on the SAME
        # snapshot -- a failure in one never discards, defaults, or
        # early-returns over the other. Every reachable combination
        # (both fine, either one broken, both broken) merges exact facts
        # for whichever side succeeded with a typed marker for whichever
        # side did not.
        try:
            limit = self._slot_limit(project_key)
            graph, selection = graph_snapshot(
                snap, project_key, now=now, slot_limit=limit
            )
        except Exception as error:
            tasks: tuple[TaskProjectionView, ...] = ()
            edges: tuple[EdgeProjectionView, ...] = ()
            task_id_by_node: dict[str, str] = {}
            selected_task_ids: tuple[str, ...] = ()
            worker_limit: int | None = None
            graph_as_of = now.isoformat()
            graph_wait_reason: str | None = None
            graph_unavailable: tuple[str, ...] = (
                f"graph_error:{type(error).__name__}",
            )
            milestones: tuple[str, ...] = ()
            milestones_available = False
        else:
            # INFRA-352: the editable plans are read on the SAME snapshot
            # cut as the graph they annotate. A plan read failure never
            # hides the graph: the tasks simply carry no plan, and the
            # project names the missing fact.
            plans: dict[str, dict[str, Any]] | None
            try:
                plans = read_project_plans(snap, project_key)
                plans_unavailable: tuple[str, ...] = ()
            except Exception as plan_error:
                plans = None
                plans_unavailable = (f"plans_unavailable:{type(plan_error).__name__}",)
            # INFRA-565: completion times on the SAME cut; a failed read
            # leaves every ``completed_at`` unknown and names the fact
            # under its OWN key, never folded into ``plans_unavailable``
            # -- a plans failure and a completions failure are different
            # facts even when they land in the same snapshot cut.
            completions: dict[str, str] | None
            completions_unavailable: tuple[str, ...] = ()
            try:
                completions = completion_times(snap, project_key)
            except Exception as completion_error:
                completions = None
                completions_unavailable = (
                    "completion_times_unavailable:"
                    f"{type(completion_error).__name__}",
                )
            # INFRA-609: cancellation records on the SAME cut; a failed
            # read leaves every ``cancellation`` unknown under its own key.
            cancellations: dict[str, CancellationRecord] | None
            cancellations_unavailable: tuple[str, ...] = ()
            try:
                cancellations = cancellation_records(snap, project_key)
            except Exception as cancellation_error:
                cancellations = None
                cancellations_unavailable = (
                    "cancellations_unavailable:"
                    f"{type(cancellation_error).__name__}",
                )
            tasks, edges, task_id_by_node = _project_from_graph(
                graph, plans, completions, cancellations
            )
            selected_task_ids = tuple(
                dict.fromkeys(
                    task_id_by_node.get(node_id, node_id)
                    for node_id in selection.selected
                )
            )
            worker_limit = graph.execution_slot_limit
            graph_as_of = graph.as_of
            graph_wait_reason = selection.wait_reason
            graph_unavailable = (
                plans_unavailable
                + completions_unavailable
                + cancellations_unavailable
            )
            milestones = tuple(
                sorted(
                    {
                        str(plan["milestone"])
                        for plan in (plans or {}).values()
                        if plan.get("milestone")
                    }
                )
            )
            milestones_available = plans is not None

        try:
            # P2 correction c826b827: worker-DETAIL construction
            # (``_worker_view``, which itself queries
            # ``subagent_packets``/``work_claims`` through
            # ``_session_issue_ids``) is INSIDE this same try, not in
            # the ``else`` block that used to follow it -- an
            # ``OperationalError`` (or any other failure) from either
            # the occupancy read OR the per-session detail read must
            # yield the SAME worker-side refusal, never escape to the
            # route boundary and discard this project's (or, worse,
            # every OTHER project's in the same snapshot) otherwise
            # valid graph/task facts as a 503.
            occupancy = active_workers(snap, project_key=project_key)
            workers: tuple[WorkerProjectionView, ...] = tuple(
                self._worker_view(snap, session) for session in occupancy.sessions
            )
            worker_count: int | None = occupancy.count
            workers_unavailable: tuple[str, ...] = ()
        except Exception as error:
            # Same refusal discipline: an unreadable worker count never
            # fails the whole project, and never masquerades as "zero
            # workers online" -- ``worker_count`` is ``None`` here,
            # never ``0``.
            workers = ()
            worker_count = None
            workers_unavailable = (f"workers_unavailable:{type(error).__name__}",)

        return ProjectProjectionView(
            project_key=project_key,
            milestones=milestones,
            milestones_available=milestones_available,
            tasks=tasks,
            edges=edges,
            workers=workers,
            worker_count=worker_count,
            worker_limit=worker_limit,
            graph_as_of=graph_as_of,
            graph_wait_reason=graph_wait_reason,
            selected_task_ids=selected_task_ids,
            unavailable=graph_unavailable + workers_unavailable,
        )

    def _worker_view(
        self, snap: Database, session: SessionWorkers
    ) -> WorkerProjectionView:
        return WorkerProjectionView(
            session_id=session.session_id,
            cell_id=session.cell_id,
            live_executions=session.live_executions,
            reserved_packets=session.reserved_packets,
            workers=session.workers,
            issue_ids=self._session_issue_ids(
                snap,
                cell_id=session.cell_id,
                live_executions=session.live_executions,
            ),
        )

    def _session_issue_ids(
        self, snap: Database, *, cell_id: str, live_executions: int
    ) -> tuple[str, ...]:
        """Best-effort per-session REPORTING only (see
        :class:`WorkerProjectionView`'s docstring), mirroring exactly the
        attribution rule ``execution_occupancy.active_workers`` documents:
        a reserved packet always names its issue directly; a live
        execution is attributed only when this cell has EXACTLY ONE active
        ``development`` work claim. Never consulted by any worker COUNT.
        """

        ids: set[str] = set()
        packet_placeholders = ",".join("?" * len(ACTIVE_PACKET_STATES))
        for row in snap.execute(
            "SELECT DISTINCT issue_id FROM subagent_packets "
            f"WHERE cell_id = ? AND state IN ({packet_placeholders})",
            (cell_id, *ACTIVE_PACKET_STATES),
        ).fetchall():
            ids.add(str(row["issue_id"]))
        if live_executions > 0:
            claim_rows = snap.execute(
                "SELECT DISTINCT issue_id FROM work_claims "
                "WHERE cell_id = ? AND role = ? AND state = 'active'",
                (cell_id, BUILDER_CLAIM_ROLE),
            ).fetchall()
            if len(claim_rows) == 1:
                ids.add(str(claim_rows[0]["issue_id"]))
        return tuple(sorted(ids))

    def changes(self, cursor: str, *, limit: int) -> ProjectionChangesView:
        now = self._now()
        # DESIGN 1 (correction f73d2036): re-stat BEFORE anything else.
        # If the file THIS handle was constructed against no longer
        # matches -- the path now resolves to a DIFFERENT file, even
        # though this handle's own connection continues reading its own
        # (now orphaned) open file just fine -- refuse to issue OR
        # validate anything through this handle, permanently, from this
        # call on (the mismatch persists: a replaced file never becomes
        # un-replaced). This is the one case content alone (the witness)
        # cannot catch on its own: two files that AGREE through the
        # whole SHARED prefix a handle has ever observed, with no
        # intervening read of the row where they diverge.
        current_open_file_identity = _open_file_identity(self._database)
        if current_open_file_identity != self._open_file_identity:
            logger.warning(
                "projection.file_replaced: this handle's open database "
                "file no longer matches the identity captured at "
                "construction; refusing to issue or validate any cursor "
                "through it"
            )
            with self._database.read_snapshot() as snap:
                revision = int(
                    snap.scalar("SELECT coalesce(max(sequence), 0) FROM events") or 0
                )
            return ProjectionChangesView(
                cursor=cursor,
                next_cursor="0:",
                revision=revision,
                expired=True,
                snapshot_required=True,
                changed_project_keys=(),
                changed_task_ids=(),
                event_count=0,
                truncated=False,
            )

        with self._database.read_snapshot() as snap:
            revision = int(
                snap.scalar("SELECT coalesce(max(sequence), 0) FROM events") or 0
            )
            # Read from ``snap`` -- the SAME committed read cut
            # everything else in this call reads from (correction
            # 77c17d9c): the durable per-journal LINEAGE identity plus
            # the per-path instance WITNESS incarnation (correction
            # 26da4f3), combined with this handle's OWN captured
            # open-file identity (correction f73d2036, DESIGN 1) into
            # the token's actual ``i`` binding -- never OS file identity
            # alone, never a content fingerprint alone.
            journal_id = _journal_identity(snap)
            signing_key = _journal_signing_key(snap)
            # The head this call's OWN issued tokens (``catchup_cursor``
            # and, below, ``next_cursor``) bind to -- the journal's own
            # ``max(sequence)`` at THIS committed read cut (P1(c)).
            head_digest = _digest_at_sequence(snap, revision)
            witness_incarnation = _resolve_incarnation(
                snap,
                self._database,
                journal_id=journal_id,
                revision=revision,
                head_digest=head_digest,
            )
            incarnation = _token_binding(
                journal_id=journal_id,
                open_file_identity=self._open_file_identity,
                witness_incarnation=witness_incarnation,
            )
            catchup_cursor = (
                "0:"
                if revision <= 0 or not head_digest or not signing_key
                else _encode_cursor(
                    revision,
                    head_digest,
                    revision,
                    head_digest,
                    journal_id,
                    incarnation,
                    signing_key=signing_key,
                    issued_at=now,
                )
            )

            parsed = _decode_cursor(cursor)
            if parsed is None:
                # Malformed token -- including an old v1-v9 token, none
                # of which carry a signature at all, or a v10 token that
                # is not even shaped correctly -- carries no (or a
                # differently-shaped) proof to re-prove -- zero scan,
                # never guessed at.
                return ProjectionChangesView(
                    cursor=cursor,
                    next_cursor=catchup_cursor,
                    revision=revision,
                    expired=True,
                    snapshot_required=True,
                    changed_project_keys=(),
                    changed_task_ids=(),
                    event_count=0,
                    truncated=False,
                )
            (
                sequence,
                anchor_digest,
                token_head_sequence,
                token_head_digest,
                token_journal_id,
                token_incarnation,
                token_expiry,
                token_signature,
            ) = parsed
            # Sequence 0 with an empty anchor digest is the one cursor
            # that names "the beginning" rather than a specific durable
            # row -- accepted unconditionally, subject to the limit
            # below, and needs no proof, signature, or expiry check at
            # all (see the module comment above :func:`_decode_cursor`).
            # Every other token must FIRST verify its SIGNATURE
            # (correction 56b3ed15 DESIGN B, :func:`_verify_cursor_signature`
            # -- constant-time, over every field including the anchor/
            # head digests, so ANY alteration refuses here, before a
            # single database row is consulted) and that it has not
            # EXPIRED (``token_expiry``, before any row check too), and
            # ONLY THEN re-prove the durable journal identity, the
            # file-incarnation binding, its anchor row, AND its issuing
            # head row, on THIS SAME snapshot cut. The anchor/head rows
            # are proven EITHER by exact content digest
            # (:func:`_row_proven_or_receipted`'s content branch -- a
            # foreign journal, a rewind/restore, or an in-place restore
            # that changed a row's content behind an unchanged
            # ``event_id`` all fail this) OR, when the row is now
            # absent, by a durable prune RECEIPT
            # (:func:`_prune_receipted`, an EXACT ``(journal_id,
            # sequence, digest)`` row -- correction f7c7820d finding 2 /
            # correction 56b3ed15's reinstated exact match -- an
            # ordinary DELETE with no receipt, or a suffix rewind
            # deleting the token's own head, both refuse here).
            # Journals that merely share the anchor row but diverged
            # before the issuing head are caught by the head proof even
            # though the anchor proof alone would have passed them; a
            # byte-copy, hard-linked clone, or an atomic restore-by-
            # rename at the SAME path is caught by the incarnation
            # binding alone, even the instant after copying or before
            # any content divergence at all (see the module comment
            # above for the one residual gap this cannot close: an
            # in-place byte overwrite of the SAME inode with zero
            # intervening reads before it, caught only by content
            # divergence at the next read).
            #
            # Additionally, and explicitly (correction f7c7820d's own
            # required belt-and-suspenders, though the receipt check
            # above already refuses this on its own: an absent row with
            # no matching receipt returns ``False`` regardless): fail
            # closed the instant the token's HEAD names a sequence this
            # journal's CURRENT ``max(sequence)`` (``revision``, read
            # from this SAME committed cut) has not even reached yet --
            # a restored-older-backup case -- without spending a receipt
            # lookup on a row that could never have one.
            if not (sequence == 0 and anchor_digest == ""):
                signature_valid = _verify_cursor_signature(
                    sequence=sequence,
                    anchor_digest=anchor_digest,
                    head_sequence=token_head_sequence,
                    head_digest=token_head_digest,
                    journal_id=token_journal_id,
                    incarnation=token_incarnation,
                    expiry=token_expiry,
                    signature=token_signature,
                    signing_key=signing_key,
                )
                not_expired = token_expiry >= now.timestamp()
                if not (signature_valid and not_expired):
                    return ProjectionChangesView(
                        cursor=cursor,
                        next_cursor=catchup_cursor,
                        revision=revision,
                        expired=True,
                        snapshot_required=True,
                        changed_project_keys=(),
                        changed_task_ids=(),
                        event_count=0,
                        truncated=False,
                    )
                journal_matches = bool(token_journal_id) and (
                    token_journal_id == journal_id
                )
                incarnation_matches = bool(token_incarnation) and (
                    token_incarnation == incarnation
                )
                head_within_journal = token_head_sequence <= revision
                anchor_matches = _row_proven_or_receipted(
                    snap,
                    journal_id=journal_id,
                    sequence=sequence,
                    expected_digest=anchor_digest,
                )
                head_matches = False
                if (
                    journal_matches
                    and incarnation_matches
                    and anchor_matches
                    and head_within_journal
                ):
                    head_matches = _row_proven_or_receipted(
                        snap,
                        journal_id=journal_id,
                        sequence=token_head_sequence,
                        expected_digest=token_head_digest,
                    )
                if not (
                    journal_matches
                    and incarnation_matches
                    and anchor_matches
                    and head_within_journal
                    and head_matches
                ):
                    return ProjectionChangesView(
                        cursor=cursor,
                        next_cursor=catchup_cursor,
                        revision=revision,
                        expired=True,
                        snapshot_required=True,
                        changed_project_keys=(),
                        changed_task_ids=(),
                        event_count=0,
                        truncated=False,
                    )

            rows = snap.execute(
                "SELECT sequence, event_id, aggregate_type, aggregate_id, "
                "payload_json FROM events WHERE sequence > ? "
                "ORDER BY sequence LIMIT ?",
                (sequence, limit + 1),
            ).fetchall()

            truncated = len(rows) > limit
            counted_rows = rows[:limit] if truncated else rows
            project_keys: set[str] = set()
            task_ids: set[str] = set()
            identity_gap = False
            for row in counted_rows:
                aggregate_type = str(row["aggregate_type"])
                if aggregate_type not in _PROJECTION_AFFECTING_AGGREGATE_TYPES:
                    # Noise: counted, never attributed an identity.
                    continue
                try:
                    payload = json.loads(str(row["payload_json"]))
                except (TypeError, ValueError):
                    payload = None
                if not isinstance(payload, dict):
                    payload = {}
                project_key, event_task_ids, exact = _attribute_event(
                    snap,
                    aggregate_type=aggregate_type,
                    aggregate_id=str(row["aggregate_id"]),
                    payload=payload,
                )
                if project_key is not None:
                    project_keys.add(project_key)
                task_ids.update(event_task_ids)
                if not exact:
                    identity_gap = True

            # ``next_cursor``'s HEAD is this call's own issuing head
            # (``revision``/``head_digest``, fixed at the top of this
            # snapshot cut) -- never the last-scanned row -- so a client
            # resuming from a truncated/partial batch still binds to the
            # exact moment this token was minted, not to whichever row
            # happened to be scanned last.
            next_cursor = (
                _encode_cursor(
                    int(counted_rows[-1]["sequence"]),
                    _digest_at_sequence(snap, int(counted_rows[-1]["sequence"])),
                    revision,
                    head_digest,
                    journal_id,
                    incarnation,
                    signing_key=signing_key,
                    issued_at=now,
                )
                if counted_rows and signing_key
                else cursor
            )

        return ProjectionChangesView(
            cursor=cursor,
            next_cursor=next_cursor,
            revision=revision,
            expired=False,
            snapshot_required=truncated or identity_gap,
            changed_project_keys=tuple(sorted(project_keys)),
            changed_task_ids=tuple(sorted(task_ids)),
            event_count=len(counted_rows),
            truncated=truncated,
        )


def _unknown_project(key: str, *, now: datetime) -> ProjectProjectionView:
    return ProjectProjectionView(
        project_key=key,
        milestones=(),
        milestones_available=False,
        tasks=(),
        edges=(),
        workers=(),
        worker_count=0,
        worker_limit=None,
        graph_as_of=now.isoformat(),
        graph_wait_reason=None,
        selected_task_ids=(),
        unavailable=("unknown_project",),
    )


_WAKE_AGGREGATE_RE = re.compile(r"^wake:([^:]+):")


# P1: the closed set of aggregate types a projection-affecting mutation
# is actually recorded under in this codebase (see the READ FIRST grep
# of ``event_type=``/``aggregate_type=`` across ``src/``): issue
# lifecycle, work-graph node/binding changes, work-graph EDGE changes,
# subagent packets, lead children, worktree leases, project cells, work
# claims, wake deliveries, lead assignments, reviews and lead
# corrections. Anything else (``channel_registration``, ``remote_view``'s
# own ``redaction_applied``, ``lead_children`` accounting receipts, a bare
# ``control``/``stream``/``subagent`` telemetry row, ...) is noise: it
# still counts toward ``event_count`` (nothing is ever dropped from the
# scan) but never contributes an invented project or task identity.
#
# ``work_edge`` (P1 correction c826b827 (b)): ``WorkGraphStore
# .upsert_edge_in``/``.remove_edge_in`` journal ``work_graph
# .edge_upserted``/``.edge_removed`` under this aggregate type for EVERY
# durable ``work_edges`` mutation -- insert, refresh, or removal, for
# both the 'parent' and 'prerequisite' kinds. Omitting it here let an
# edge change advance the cursor as pure noise even though it changes
# the snapshot's own edge set (a removal) or an endpoint's reported
# parentage/prerequisites (an upsert) -- exactly the Merger's repro.
#
# ``lead_child`` (P1 correction e8ab1af3 packet 1, closing c826b827
# (a)'s own dependency): ``LeadChildTracker.child_started``'s ordinary
# insert of a child's FIRST execution (lead_children.py) now journals
# one ``lead_child.started`` event, in the same transaction as the row
# insert, with the exact durable binding known at that moment -- this
# set and :func:`_attribute_event` attribute it exactly like every
# other ``lead_child.*`` event (its payload carries ``project_key``/
# ``issue_id`` directly when they were exact at write time, so no
# special-casing is needed here at all).
#
# INFRA-409 (closing INFRA-379 finding F1): the SETTLEMENT that frees
# that same slot now journals the mirror event ``lead_child.completed``
# (``LeadChildTracker.child_completed``, in the same transaction as its
# compare-and-swap, same payload shape plus the seat's
# ``outstanding``/``completed`` slot counts). It needed NOTHING here:
# ``lead_child`` was already a member and :func:`_attribute_event`
# already resolves the type, so a freed Builder slot now names its
# project in ``changed_project_keys`` exactly as a started one does.
# Widening this set to ``lead_wake`` instead -- INFRA-313's refill
# directive is journaled as ``lead_wake.committed`` -- would have
# covered only the completions that actually commit a wake, missing the
# unbound, paused and still-outstanding-sibling cases entirely.
_PROJECTION_AFFECTING_AGGREGATE_TYPES: frozenset[str] = frozenset(
    {
        "issue",
        "work_node",
        "work_edge",
        "subagent_packet",
        "lead_child",
        "worktree_lease",
        "project_cell",
        "work_claim",
        "wake_delivery",
        "lead_assignment",
        "review",
        "lead_correction",
    }
)


# Cursor token v10 (correction 56b3ed15, reviewing f73d2036's v9).
#
# v1-v8 history is summarized in this correction's own report; v9
# (correction f73d2036) added DESIGN 1 (an open-file binding), DESIGN 2
# (a commit-safe, single-slot ``pending`` witness), and DESIGN 3 (a
# never-expiring, membership-only pruned-set). v9's TWO remaining
# defects, both reproduced in production (correction 56b3ed15):
#
#   (1) DESIGN 2's ``pending`` was a SINGLE slot. A rolled-back append
#       is NOT inert when an EARLIER, already-committed append is still
#       sitting in that one slot, unpromoted: the rollback's own
#       publication UNCONDITIONALLY overwrote it, permanently losing a
#       genuinely committed witness fact. The single-slot read-modify-
#       write also had no CAS/lock: a reader promoting one entry could
#       race a writer publishing the next, losing whichever write lost
#       the race.
#   (2) DESIGN 3's pruned-set was MEMBERSHIP-only, with no digest bound
#       to it at all, and the v9 token itself was unsigned base64(JSON)
#       -- so after a legitimate prune, ANY caller could substitute an
#       ARBITRARY anchor/head digest into an otherwise-valid-looking
#       token and have it accepted. ``ranges`` also grew unboundedly
#       under an alternating prune pattern (100 alternating events ->
#       100 separate ranges), and ``chain_digest`` was computed but
#       never read or verified by anything -- decorative.
#
# v10 fixes (1) with DESIGN A, a LOSSLESS, LOCKED WITNESS
# (:meth:`~hermes_orchestrator.events.EventStore.append`/
# :func:`_resolve_incarnation`, both now serialized through
# :func:`~hermes_orchestrator.events.witness_lock`, an exclusive
# ``fcntl.flock`` on a SEPARATE ``<sidecar>.lock`` file held across the
# ENTIRE read-decide-write cycle of every mutator): ``pending`` is now a
# MAP, ``{sequence: digest, ...}``, never a single slot -- a reused
# sequence (after a rollback) overwrites ONLY its own entry, never any
# other in-flight or committed-unpromoted one. The writer ALSO promotes,
# under the same lock, any OTHER pending entry it can already see
# committed with the identical digest, so the map stays bounded even
# without a reader ever polling. The reader resolves EVERY entry, in
# ascending sequence order, to exactly one of: PROMOTE (present, exact
# digest match); leave INERT (absent -- uncommitted or rolled back --
# and not yet superseded); drop as STALE (absent AND superseded by an
# already-promoted, later head); or CONTRADICTION (present with a
# DIFFERENT digest -- rotates the incarnation and clears the whole map,
# exactly like a ``head`` mismatch, with NO intervening poll needed).
# The exclusive lock makes a lost update structurally impossible: a
# reader that has read the map but not yet written back can never
# clobber a writer's concurrently published entry, proven with real
# threads and a real lock. Rollback safety (why a legitimate rollback-
# and-retry on a reused sequence can never be mistaken for a
# contradiction) is proven in :func:`_resolve_incarnation`'s own
# docstring and ``tests/test_events.py``.
#
# v10 fixes (2) with DESIGN B, SIGNED CURSORS WITH AN EXPLICIT LIFETIME
# (:func:`_verify_cursor_signature`/:func:`_prune_receipted`, now
# reading ``journal_prune_proofs`` again, migrations/0115_journal_identity.sql):
# every non-genesis token now carries ``x`` (expiry = issuance +
# :data:`~hermes_orchestrator.events.CURSOR_LIFETIME_SECONDS`, 7 days)
# and ``g`` (HMAC-SHA256, keyed by ``journal_identity.signing_key`` --
# minted once by the migration, never by application code -- over
# EVERY other field, including the anchor/head digests). ``g`` is
# verified FIRST, constant-time, on every replay, then ``x`` -- BOTH
# before any database row is ever consulted; either failing refuses
# unconditionally. ``journal_prune_proofs`` reverts to correction
# 26da4f3's original EXACT-MATCH shape: one small, PRIMARY-KEY-indexed
# ``(journal_id, sequence)`` row per pruned event, holding the digest a
# signed anchor/head must match BYTE FOR BYTE -- ``_prune_receipted``
# requires this exact row, never mere range membership. Bounded growth
# comes from the SIGNED token's own lifetime, not from age-deleting a
# proof a still-valid cursor might need: ``ChannelRetention.sweep``
# retires a proof only once ``pruned_at + CURSOR_LIFETIME_SECONDS <
# now`` -- no PROTOCOL-VALID (unexpired, correctly signed) cursor can
# EVER reference a retired proof, because its OWN signature would
# already have expired first (both sides share the SAME constant).
# ``chain_digest`` is REMOVED entirely -- it was never verified by
# anything, so it proved nothing a reader could rely on.
#
# v6's canonical-JSON row digest (:func:`canonical_event_digest`,
# :data:`EVENTS_COLUMNS`, both defined in ``hermes_orchestrator.events``)
# is UNCHANGED and RETAINED by v10 as-is: sorted keys, ``ensure_ascii``,
# no whitespace, explicit ``null``, over EVERY column of ``events``
# including ``actor``/``correlation_id``, asserted against
# ``PRAGMA table_info('events')`` in tests.
#
# Token shape: base64url(JSON), keys ``s``/``a``/``hs``/``h``/``j``/``i``/
# ``x``/``g`` -- ``s``/``hs`` the anchor/head ``sequence`` (integers);
# ``a``/``h`` the anchor/head row's :func:`canonical_event_digest` (64
# hex chars each); ``j`` the durable ``journal_identity.journal_id`` (32
# lowercase hex); ``i`` :func:`_token_binding` (32 lowercase hex,
# unchanged shape, combining the open-file identity with the witness
# incarnation); ``x`` the expiry (unix seconds); ``g`` the signature
# (base64url, 43 characters, NEW in v10). Every real (non-genesis)
# token is a FIXED size regardless of any event field's length --
# measured worst case (max int64 sequences) 444 bytes, under
# ``_MAX_PROJECTION_CURSOR_LENGTH`` (``api.py``, raised to 512 for this
# correction).
#
# THE PROOF MATRIX this design satisfies (see this correction's report
# for the tests proving each row):
#   * same journal, incarnation, open file, valid signature, AND
#     unexpired: reopen at the same path, a PROVEN prune of already-
#     consumed rows (within the cursor lifetime), a concurrent
#     uncommitted append, a rollback that reuses a sequence an earlier
#     committed-unpromoted entry also occupies, pagination, a competing
#     commit landing mid-read -- all ACCEPTED.
#   * a DIFFERENT journal identity, an ALTERED field (including a
#     substituted anchor/head digest after a legitimate prune), or a
#     FORGED/missing signature -- REFUSED, by ``g`` (checked FIRST,
#     before any row read).
#   * an EXPIRED token (``x`` in the past) -- REFUSED, by ``x``, before
#     any row check, regardless of whether its signature is valid.
#   * the SAME journal identity at a DIFFERENT path (a byte-copy or a
#     hard link), RESTORED BY RENAME, or an OLD still-open connection
#     whose file is externally replaced with no divergent write ever
#     made to it -- REFUSED, by ``i`` (open-file binding and/or witness).
#   * the SAME journal identity restored by a SAME-INODE OVERWRITE --
#     REFUSED, by ``i``, PROVIDED some reader has ever promoted the
#     overwritten row to ``head`` first; with ZERO intervening reads,
#     ACCEPTED -- the one documented residual trade-off DESIGN A's
#     commit-safety still carries (see :func:`_resolve_incarnation`).
#   * a ROLLED-BACK append -- even one that reuses a sequence an
#     earlier, already-committed, unpromoted entry ALSO occupies -- the
#     cursor and witness ``head``/``incarnation``, AND that earlier
#     entry, are ALL unchanged and remain valid (DESIGN A).
#   * a concurrent reader promoting one pending entry while a writer
#     publishes a newer one -- the final witness retains BOTH outcomes
#     correctly; no lost update (DESIGN A, real lock, real threads).
#   * an anchor or head row absent WITH an EXACT ``(journal_id,
#     sequence, digest)`` row in ``journal_prune_proofs`` -- ACCEPTED,
#     for as long as the token itself remains unexpired. Absent WITHOUT
#     an exact match (an arbitrary ``DELETE``, a suffix rewind, or a
#     retired/expired proof) -- REFUSED, and REFUSED FAST once the head
#     exceeds the journal's current ``max(sequence)``.
#   * witness file absent or corrupt -- tokens REFUSED, and a fresh
#     witness is written from the current state.
#
# ``"0:"`` remains the one universal GENESIS sentinel -- needs no proof,
# signature, or expiry check at all: reading from row 1 of whichever
# journal answers the call can never name the wrong suffix, because it
# never trusted a prior journal's identity in the first place. Any
# v1-v9 token (NONE of which carry a signature), or anything else not
# shaped like a valid v10 token, is refused as malformed: it was minted
# before (or without) this exact scheme, so no such proof is even
# possible for it, and it is never guessed at or silently upgraded.
_CURSOR_BASE64_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_DIGEST_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_JOURNAL_ID_HEX_RE = re.compile(r"^[0-9a-f]{32}$")
_INCARNATION_HEX_RE = re.compile(r"^[0-9a-f]{32}$")
#: base64url (no padding) of one HMAC-SHA256 digest (32 bytes) --
#: ALWAYS exactly 43 characters (correction 56b3ed15, DESIGN B, token
#: field ``g``).
_SIGNATURE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")

# ``EVENTS_COLUMNS``/``canonical_event_digest``: correction 26da4f3
# moved these to ``hermes_orchestrator.events`` (core, already imported
# everywhere) -- ``EventStore.append`` needs the EXACT same digest
# function, on the SAME row it just wrote, to advance the instance
# witness sidecar (see ``events.py``'s own module docstring section),
# and this ``remote`` package cannot be imported FROM that core module
# without an import cycle. Imported here, never redefined, so there is
# one canonical definition, never a second, possibly-drifting copy.
EVENTS_DIGEST_COLUMNS = ", ".join(EVENTS_COLUMNS)


def _digest_at_sequence(snap: Database, sequence: int) -> str:
    """:func:`canonical_event_digest` of the durable ``events`` row at
    ``sequence``, on ``snap``'s exact committed cut -- ``""`` when
    ``sequence <= 0`` or the row does not currently exist (pruned,
    rewound, forged, or never existed -- the caller distinguishes these
    via :func:`_prune_receipted`). ``""`` is never treated as a match
    for anything but another genuinely-empty ``""`` (see
    :func:`_decode_cursor`'s genesis case) -- a real row's digest is a
    64-character hex string and can never BE ``""``."""

    if sequence <= 0:
        return ""
    row = snap.execute(
        f"SELECT {EVENTS_DIGEST_COLUMNS} FROM events WHERE sequence = ?",
        (sequence,),
    ).fetchone()
    if row is None:
        return ""
    return canonical_event_digest(row)


def _prune_receipted(
    snap: Database, *, journal_id: str, sequence: int, expected_digest: str
) -> bool:
    """Whether an EXACT ``(journal_id, sequence, expected_digest)`` row
    exists in ``journal_prune_proofs`` (migrations/0115_journal_identity.sql)
    -- the durable proof that ``ChannelRetention.sweep``
    (``channel_retention.py``) legitimately deleted THIS exact row, with
    THIS exact digest, in the SAME transaction as the deletion.

    Correction 56b3ed15 (reviewing f73d2036 DESIGN 3's own
    ``journal_prune_set``, a MEMBERSHIP-only range list with no digest
    binding at all): once a row is pruned, its own digest is gone from
    the database -- membership alone let ANY caller substitute an
    ARBITRARY anchor/head digest into an otherwise-shaped token for a
    legitimately-pruned sequence and have it accepted, since the v9
    token was unsigned base64(JSON) and nothing here ever checked
    ``expected_digest`` against anything. This function is reverted, in
    substance, to correction 26da4f3's original exact-match design:
    ``journal_prune_proofs`` is PRIMARY-KEY-indexed on EXACTLY
    ``(journal_id, sequence)`` (a plain indexed equality lookup, never a
    scan), and the stored ``digest`` must match ``expected_digest``
    BYTE FOR BYTE.

    Correction 56b3ed15 DESIGN B additionally SIGNS every non-genesis
    cursor (token field ``g``, :func:`_verify_cursor_signature`, checked
    BEFORE this function is ever reached) over every field including the
    anchor/head digests -- so this exact-digest requirement is now
    reinforced, not substituted, by cryptographic tamper-evidence: EVEN
    a forged signature omitted, this lookup independently refuses an
    altered digest on its own; EVEN a correctly-signed token, an altered
    digest could only originate from a genuinely different, legitimately
    signed cursor, which this lookup also refuses since it never matches
    what was truly pruned. Bounded growth comes from the SIGNED token's
    own explicit lifetime (:data:`CURSOR_LIFETIME_SECONDS`), not from
    ranges or membership: ``ChannelRetention.sweep`` retires a proof row
    only once ``pruned_at + CURSOR_LIFETIME_SECONDS < now`` -- see that
    module's own docstring for why no PROTOCOL-VALID (unexpired,
    correctly signed) cursor can ever reference a retired proof.

    A proof scoped to a DIFFERENT ``journal_id`` proves nothing about
    THIS journal (a restored/foreign journal's own genuine proofs are
    different rows entirely, keyed by their own ``journal_id``)."""

    if not journal_id or not expected_digest:
        return False
    row = snap.execute(
        "SELECT 1 FROM journal_prune_proofs "
        "WHERE journal_id = ? AND sequence = ? AND digest = ? "
        "LIMIT 1",
        (journal_id, sequence, expected_digest),
    ).fetchone()
    return row is not None


def _row_proven_or_receipted(
    snap: Database,
    *,
    journal_id: str,
    sequence: int,
    expected_digest: str,
) -> bool:
    """Whether the ``events`` row at ``sequence`` proves ``expected_digest``
    EXACTLY, or -- when the row is now absent -- is EXPLAINED by a
    durable prune RECEIPT (:func:`_prune_receipted`), never by mere
    absence at or below some historical high-water mark. An arbitrary
    DELETE with no receipt refuses (the receipt lookup fails); a
    suffix rewind (deleting rows at or beyond the token's own head)
    refuses the same way, for the same reason -- no production code
    path ever writes a ``journal.pruned`` receipt for anything but a
    row ``ChannelRetention.sweep`` itself just deleted. A REWIND that
    reintroduces DIFFERENT content at ``sequence`` is still caught: the
    row then EXISTS, so this falls through to the ordinary exact-digest
    compare, which fails on mismatched content, regardless of any
    receipt."""

    if not expected_digest:
        return False
    current_digest = _digest_at_sequence(snap, sequence)
    if current_digest == expected_digest:
        return True
    return current_digest == "" and _prune_receipted(
        snap,
        journal_id=journal_id,
        sequence=sequence,
        expected_digest=expected_digest,
    )


#: Sidecar suffix for the per-path instance WITNESS file (correction
#: 26da4f3): never inside the database itself -- a witness stored IN
#: the database would be copied verbatim by the exact byte-copy it
#: exists to detect. The path/read/write helpers themselves
#: (``witness_database_file``/``witness_path``/``read_witness``/
#: ``write_witness_atomic``) now live in ``hermes_orchestrator.events``
#: (imported above) -- ``EventStore.append`` needs the SAME helpers, on
#: the SAME connection type, to advance this witness from the WRITE
#: side too (closing the gap where it could only contradict what a
#: separate read had happened to observe), and this ``remote`` package
#: cannot be imported from that core module without a cycle.


def _open_file_identity(database: Database) -> tuple[int, int, int | None] | None:
    """The identity -- ``(st_dev, st_ino, st_birthtime_ns-if-available)``
    -- of the file THIS connection's own ``PRAGMA database_list`` names
    as its ``main`` database, ``os.stat``'d fresh at call time.

    Used BOTH to CAPTURE the open-time identity ONCE, at
    :class:`DatabaseProjectionSource` construction (correction
    f73d2036, DESIGN 1), AND to re-check it on every later
    :meth:`~DatabaseProjectionSource.snapshot`/
    :meth:`~DatabaseProjectionSource.changes` call. There is a tiny,
    unavoidable window between the real ``Database.open()`` (``db.py``,
    read READ-ONLY for this correction: it stores only the resolved
    PATH at open time, ``Database.path``, never a stat -- nothing
    closer to the actual open is available without a ``db.py`` change,
    which is out of this claim) and this capture; in production
    ``DatabaseProjectionSource`` is constructed exactly ONCE, at server
    startup, immediately after ``Database.open()`` returns (see
    ``remote/serve.py``), so this window is a handful of statements,
    not a meaningfully exploitable gap -- documented here plainly, not
    claimed to be zero.

    ``None`` when the stat itself fails (the file vanished between
    resolving its path and statting it, or between construction and a
    later check) -- treated as "never trust this handle", identical to
    an explicit later mismatch: ``None != None`` is FALSE in a plain
    equality check, so a construction-time failure would otherwise
    wrongly compare equal to a LATER failure; :meth:`DatabaseProjectionSource.changes`/
    :meth:`~DatabaseProjectionSource.snapshot` compare the two captured
    tuples directly, and a ``None`` captured at construction means
    :func:`_token_binding` always returns ``""`` (never a match for
    anything) regardless of what a later call observes, so this
    distinction does not need special-casing at the comparison site."""

    try:
        database_file = witness_database_file(database)
        stat_result = os.stat(database_file)
    except OSError:
        return None
    return (
        stat_result.st_dev,
        stat_result.st_ino,
        getattr(stat_result, "st_birthtime_ns", None),
    )


def _token_binding(
    *,
    journal_id: str,
    open_file_identity: tuple[int, int, int | None] | None,
    witness_incarnation: str,
) -> str:
    """The token's ``i`` field (correction f73d2036, DESIGN 1): HMAC-
    SHA256, keyed by ``journal_id``, over a canonical JSON encoding of
    the issuing/validating handle's OWN construction-time
    :func:`_open_file_identity` combined with the content-based witness
    incarnation (:func:`_resolve_incarnation`), truncated to 32 hex
    characters -- the same shape token field ``i`` has always had.

    Combining both means a token validates only when BOTH agree: the
    SAME open file instance (device/inode/birthtime unchanged since
    THIS handle was constructed) AND the SAME witnessed content
    lineage. A DIFFERENT handle (a fresh reopen of a replaced path)
    computes a DIFFERENT binding even when the witness incarnation
    portion happens to still agree (the witness sidecar is shared by
    path, so two handles on the same current path see the same
    witness) -- refusing a token minted by an OLD handle regardless of
    whether that OLD handle's OWN per-call re-stat guard (see
    :meth:`DatabaseProjectionSource.changes`) ever independently caught
    the replacement. This is what makes the old-handle TOCTOU repro
    refuse even when issued and replayed with NO divergent content ever
    written to the old file at all: the two handles' OPEN FILE
    identities differ structurally, independent of any row.

    ``""`` (never a match for anything, including another ``""``) when
    ``journal_id`` is empty, ``open_file_identity`` is ``None`` (a
    construction-time or later stat failure), or ``witness_incarnation``
    is empty."""

    if not journal_id or open_file_identity is None or not witness_incarnation:
        return ""
    material = json.dumps(
        {
            "open_file_identity": list(open_file_identity),
            "witness_incarnation": witness_incarnation,
        },
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return hmac.new(
        journal_id.encode("utf-8"), material.encode("utf-8"), hashlib.sha256
    ).hexdigest()[:32]


def _resolve_incarnation(
    snap: Database,
    database: Database,
    *,
    journal_id: str,
    revision: int,
    head_digest: str,
) -> str:
    """The current INSTANCE WITNESS incarnation for ``database`` (32
    lowercase hex), read-modify-written to a sidecar JSON file next to
    the database file itself (correction 26da4f3, DESIGN 1, replacing
    the stat-based :func:`_incarnation` correction f7c7820d added
    and this correction found insufficient).

    WHY a sidecar, not a file fact: no fact INSIDE the database file
    (a stat, a row) can distinguish a copy made the INSTANT after
    issuance from the original -- they are byte-identical by
    construction at that moment. No fact ABOUT the file's path or inode
    survives every legitimate restore mechanism unchanged either (an
    ``os.replace``-based restore keeps the path, changes the inode; a
    same-inode overwrite -- ``shutil.copyfile`` onto the existing
    destination -- changes NEITHER). Only the ORIGINAL's own later
    HISTORY can tell the two apart, so this witness remembers, outside
    the database entirely (a witness stored INSIDE would be copied
    verbatim by the exact byte-copy it exists to detect), the newest
    event row THIS projection instance has itself actually observed on
    THIS path, and re-validates that memory, by CONTENT, on every call.

    Rules, applied on every :meth:`snapshot`/:meth:`changes` call,
    BEFORE issuing or validating any token, against ``witness_path(
    witness_database_file(database))`` (the file this CONNECTION's own
    ``PRAGMA database_list`` names, never re-derived from a fresh path
    stat -- closes the TOCTOU case below). ``EventStore.append``
    (``events.py``, correction 26da4f3, extended) applies these SAME
    rules from the WRITE side too -- advancing this witness the instant
    a row is durably appended, rather than only when a projection read
    happens to observe it:

    (a) NO witness file (or an unreadable/corrupt one, indistinguishable
        from absent): this is the first observation at this path, or an
        untrusted one -- mint a FRESH random incarnation, store it with
        the CURRENTLY observed head (``revision``/``head_digest``), and
        every earlier token (which could only have carried a DIFFERENT,
        now-orphaned incarnation, or none) refuses. An alternate-path
        copy or a hard link therefore gets a NEW incarnation on its
        very first read (no witness ever travels with a copy of just
        the database file), independent of ``journal_id`` matching.
    (b) Witness present, its ``journal_id`` matches, its recorded HEAD
        row STILL PROVES its recorded digest -- directly (the row is
        unchanged) or via a legitimate prune proof
        (:func:`_row_proven_or_receipted`, the SAME lookup
        ``changes()`` itself uses) -- and the database's current
        ``revision`` has not regressed below that recorded head:
        CONTINUITY HOLDS. Keep the existing incarnation; if the
        observed head has moved forward, advance the witness's own
        head to it (same incarnation) so future checks verify against
        the freshest row this instance has seen. BEFORE this check, a
        recorded ``pending`` write (correction f73d2036, DESIGN 2; see
        :func:`~hermes_orchestrator.events.EventStore.append`) is
        resolved to exactly one of THREE outcomes, on THIS reader's own
        committed cut (``snap``): PROMOTED to ``head`` when the row at
        ``pending_sequence`` exists with EXACTLY ``pending_digest``;
        left completely INERT (case (a) below) when that row is
        entirely ABSENT (uncommitted or since rolled back) -- never
        treated as state, so it cannot expire a cursor that is still
        perfectly valid against the last row actually proven committed;
        or treated as a CONTRADICTION (case (b) below) when the row
        EXISTS with a DIFFERENT digest than this instance's own writer
        last recorded there.
    (c) Any mismatch -- absent/corrupt witness (case (a) above), a
        different ``journal_id``, a PENDING CONTRADICTION (this
        instance's own last-recorded pending write proven wrong by a
        row that now exists with different content), the recorded head
        row's digest no longer provable (neither unchanged nor
        receipted), or ``revision`` below the recorded head -- means
        the file this connection is reading DIVERGED from what THIS
        instance previously observed OR last wrote: mint a NEW
        incarnation, store it with the CURRENTLY observed head, and
        every earlier token refuses.

    This refuses: an ``os.replace``/``os.rename`` restore (case (c),
    the restored file's row at the witness's own head sequence proves a
    different digest, or the sequence is now entirely absent with no
    receipt); a SAME-INODE overwrite via ``shutil.copyfile`` onto the
    existing path, in EITHER of two ways -- if at least one reader had
    already promoted the overwritten row to ``head``, the ordinary head
    check catches it exactly like a rename-based restore; if NOT (zero
    intervening polls between the write and the overwrite), the
    PENDING CONTRADICTION rule catches it instead, the FIRST time
    anything reads ``pending`` afterward -- so a same-inode overwrite is
    refused unconditionally, never dependent on an intervening poll;
    the TOCTOU case (an external replace lands while a connection stays
    open on the old file; THAT connection's own next call re-verifies
    against rows it ACTUALLY reads -- the old ones -- and either keeps
    its incarnation faithfully (nothing wrong from ITS point of view)
    or, on a FRESH reopen of the replaced path, finds the witness no
    longer matches what the NEW connection reads and mints a new
    incarnation, orphaning any token issued by the old connection); and
    a byte-copy or hard link at a different path (case (a), no witness
    travels with it). It ACCEPTS an ordinary, unchanged close/reopen at
    the SAME path (the witness's recorded head still proves out against
    the same, untouched file); a ROLLED-BACK append (its stale
    ``pending`` is simply absent, case (a), inert -- see the ROLLBACK
    SAFETY argument below); and a CONCURRENT reader observing an
    in-flight, not-yet-committed append (same reasoning: the row is
    absent from ITS OWN committed cut until the writer actually
    commits).

    ROLLBACK SAFETY -- why a pending contradiction (case (b)) can NEVER
    be triggered by an ordinary rollback-and-retry, only by genuine
    external tampering: ``pending`` is written by ``EventStore.append``
    SYNCHRONOUSLY, immediately after its own ``INSERT``, INSIDE the
    same still-uncommitted transaction. A row can only become PRESENT
    on any reader's committed snapshot once the transaction that
    inserted it has actually committed -- and that is the EXACT SAME
    transaction whose ``append`` call wrote ``pending`` for that
    sequence with THAT row's own digest, unconditionally overwriting
    whatever ``pending`` held before (including a stale entry left by
    an earlier, rolled-back attempt at the SAME reused sequence --
    ``sqlite_sequence`` reverts on rollback, so a later append can
    legitimately reuse the number). The row and the recorded
    ``pending`` digest for it are therefore ALWAYS written by the SAME
    transaction, in the same breath, before either is visible to
    anyone else: a reader can only ever observe them PRESENT-AND-
    MATCHING (case (c), promote) or the row still ABSENT (case (a),
    inert) -- NEVER present-and-mismatched from this path. Case (b) is
    reachable ONLY by a write that did NOT go through this instance's
    own ``append`` at all -- exactly the external-tampering case this
    rule exists to catch, with no residual gap: see
    ``tests/test_events.py``'s
    ``test_rollback_then_reused_sequence_never_triggers_a_false_
    contradiction`` (the rollback/retry/concurrent-reader safety proof)
    and ``test_copy_over_with_no_intervening_poll_is_refused_via_
    pending_contradiction`` (the same-inode overwrite this rule closes).

    ``head`` therefore ONLY ever advances by PROMOTING a ``pending``
    write this reader independently confirms via its OWN committed read
    (see below) -- there is no "blindly trust whatever ``revision`` now
    shows" fallback any more; an unconfirmed gap between ``head`` and
    ``revision`` simply leaves the witness file untouched until some
    read finally confirms (or the incarnation mints fresh some other
    way).

    Database writes: still ZERO -- the witness is a sidecar file, never
    a row. A crash between an ``events`` append and the NEXT witness
    update is harmless: the witness merely lags behind the true head:
    it still proves out against the (older) row it actually recorded,
    so continuity still verifies correctly on the next call, which then
    catches the witness up.

    ``""`` (never a match for anything) when ``journal_id`` is
    unavailable."""

    if not journal_id:
        return ""
    witness_file_path = witness_path(witness_database_file(database))

    # DESIGN A (correction 56b3ed15): the ENTIRE read-decide-write cycle
    # below runs under the SAME exclusive lock
    # :meth:`~hermes_orchestrator.events.EventStore.append` acquires for
    # its own publication -- a reader that has read the map but not yet
    # written back can never clobber a writer's concurrently published
    # entry, and two concurrent readers/writers can never race each
    # other's read-modify-write (see :func:`~hermes_orchestrator.events.witness_lock`).
    with witness_lock(witness_file_path):
        witness = read_witness(witness_file_path)

        def _mint_fresh() -> str:
            incarnation = uuid.uuid4().hex
            write_witness_atomic(
                witness_file_path,
                {
                    "journal_id": journal_id,
                    "incarnation": incarnation,
                    "head_sequence": revision,
                    "head_digest": head_digest,
                    "pending": {},
                },
            )
            return incarnation

        if witness is None or witness["journal_id"] != journal_id:
            return _mint_fresh()

        witness_head_sequence = int(witness["head_sequence"])  # type: ignore[arg-type]
        witness_head_digest = str(witness["head_digest"])
        original_pending = dict(witness["pending"])  # type: ignore[arg-type]
        pending = dict(original_pending)

        # DESIGN 2, extended by DESIGN A (correction f73d2036's own rule
        # fix, then correction 56b3ed15's lossless MAP): ``pending`` is a
        # map, never a single slot -- a reused sequence after a rollback
        # overwrites only ITS OWN entry (see
        # :meth:`~hermes_orchestrator.events.EventStore._advance_witness`),
        # so an earlier, already-committed-but-unpromoted entry is NEVER
        # lost to a later rollback. Every entry is resolved to exactly
        # one of THREE outcomes, in ascending sequence order, on THIS
        # reader's own committed cut:
        #
        #   (a) ABSENT (``_digest_at_sequence`` returns ``""``): the
        #       write is either still uncommitted or was rolled back --
        #       INERT, left in the map UNLESS it is also STALE (its
        #       sequence is below the head this pass has already
        #       promoted to, meaning it was superseded and can never
        #       resolve to anything else) -- never treated as state,
        #       never rotates anything. See the rollback-safety
        #       argument below for why this can NEVER mask real,
        #       diverged content.
        #   (b) PRESENT with a DIFFERENT digest: this reader's own
        #       committed cut proves SOME row now sits at this sequence
        #       -- but not the one this instance's own writer last
        #       recorded there. The row this instance is reading
        #       DIVERGED from what its OWN prior write claimed (a
        #       same-inode overwrite/copy-over, or any other external
        #       rewrite) -- a CONTRADICTION, rotating the incarnation
        #       and clearing the WHOLE map exactly like a ``head``
        #       mismatch, with NO intervening poll required at all.
        #   (c) PRESENT with the EXACT SAME digest: PROMOTE -- head
        #       advances to this sequence (never backward: only when it
        #       exceeds the running head), the entry is removed.
        #
        # ROLLBACK SAFETY (why (b) never fires from an ordinary rollback
        # and retry, only from genuine external tampering): ``pending``
        # entries are written by ``EventStore.append`` SYNCHRONOUSLY,
        # immediately after its own ``INSERT``, INSIDE the same still-
        # uncommitted transaction, under the SAME lock this read holds.
        # A row can only become PRESENT on ANY reader's committed
        # snapshot once the transaction that inserted it has actually
        # committed -- and that is the EXACT SAME transaction whose
        # ``append`` call wrote that row's OWN entry with that row's OWN
        # digest, replacing ONLY that one sequence's slot (never any
        # other's, including one left by an earlier, rolled-back attempt
        # at a DIFFERENT reused sequence -- ``sqlite_sequence`` reverts
        # on rollback, so a later append can legitimately reuse a
        # number, but it only ever overwrites ITS OWN entry). So a row
        # and the entry recorded for it are ALWAYS written by the same
        # transaction, in the same breath, before either is visible to
        # anyone else: a reader can only ever observe them PRESENT-AND-
        # MATCHING (case (c)) or the row still ABSENT (case (a)) --
        # NEVER present-and-mismatched from this path. Case (b) is
        # therefore reachable ONLY by a write that did NOT go through
        # this instance's own ``append`` at all -- exactly the external-
        # tampering case this rule exists to catch. Proven with two real
        # connections in ``tests/test_events.py``'s
        # ``test_rollback_then_reused_sequence_never_triggers_a_false_
        # contradiction``, and the LOST-UPDATE proof (a reader promoting
        # one entry concurrently with a writer publishing a newer one)
        # in ``test_concurrent_promotion_and_publication_never_lose_an_
        # update``.
        for key in sorted(pending, key=int):
            entry_sequence = int(key)
            entry_digest = pending[key]
            current_digest = _digest_at_sequence(snap, entry_sequence)
            if current_digest == entry_digest:
                if entry_sequence > witness_head_sequence:
                    witness_head_sequence = entry_sequence
                    witness_head_digest = entry_digest
                del pending[key]
            elif current_digest == "":
                if entry_sequence < witness_head_sequence:
                    del pending[key]  # superseded and never resolved -- stale
                # else: still genuinely in flight -- leave it.
            else:
                # Case (b): present, but not what this instance's own
                # writer last recorded there -- a genuine contradiction.
                return _mint_fresh()

        continuity_holds = True
        if witness_head_sequence > 0:
            if revision < witness_head_sequence:
                continuity_holds = False
            else:
                continuity_holds = _row_proven_or_receipted(
                    snap,
                    journal_id=journal_id,
                    sequence=witness_head_sequence,
                    expected_digest=witness_head_digest,
                )

        if not continuity_holds:
            return _mint_fresh()

        incarnation = str(witness["incarnation"])
        if (
            witness_head_sequence != int(witness["head_sequence"])  # type: ignore[arg-type]
            or pending != original_pending
        ):
            write_witness_atomic(
                witness_file_path,
                {
                    "journal_id": journal_id,
                    "incarnation": incarnation,
                    "head_sequence": witness_head_sequence,
                    "head_digest": witness_head_digest,
                    "pending": pending,
                },
            )
        return incarnation


def _journal_identity(snap: Database) -> str:
    """The durable per-journal LINEAGE identity: the single
    ``journal_id`` row in ``journal_identity`` -- one random UUID
    (``lower(hex(randomblob(16)))``), inserted ONCE by the migration
    that creates that table, never by this or any other application
    code. This accessor is READ-ONLY: it never inserts a row, and
    returns ``""`` (never a wildcard) when the row is absent, rather
    than minting or guessing one. Durable, restart-stable, and copied
    verbatim by any content-preserving clone of the journal -- on its
    own this proves LINEAGE, not which FILE INCARNATION is being read;
    see :func:`_resolve_incarnation` for the complementary per-instance
    proof (correction 77c17d9c, closing the gap 73280303's own
    ``journal_id``-alone design left open; correction 26da4f3 replaced
    that per-instance proof's own mechanism without changing this
    function)."""

    row = snap.execute("SELECT journal_id FROM journal_identity LIMIT 1").fetchone()
    if row is None:
        return ""
    return str(row["journal_id"])


def _journal_signing_key(snap: Database) -> str:
    """The durable per-journal SIGNING KEY -- ``journal_identity``'s
    ``signing_key`` column (migrations/0115_journal_identity.sql,
    correction 56b3ed15 DESIGN B), one random 32-byte secret minted
    ONCE by the migration, alongside ``journal_id``, never by
    application code, which only ever READS it to verify (never mint or
    rotate) a cursor's signature. Kept as a SEPARATE query from
    :func:`_journal_identity` (rather than one combined ``SELECT``) so
    existing callers of that function are unaffected -- this is read
    ONLY at the two token-issuing/-validating call sites in
    :meth:`DatabaseProjectionSource.snapshot`/``.changes``. ``""``
    (never a match for anything) when the row is absent."""

    row = snap.execute("SELECT signing_key FROM journal_identity LIMIT 1").fetchone()
    if row is None:
        return ""
    return str(row["signing_key"])


def _signable_cursor_fields(
    *,
    sequence: int,
    anchor_digest: str,
    head_sequence: int,
    head_digest: str,
    journal_id: str,
    incarnation: str,
    expiry: int,
) -> dict[str, int | str]:
    return {
        "s": sequence,
        "a": anchor_digest,
        "hs": head_sequence,
        "h": head_digest,
        "j": journal_id,
        "i": incarnation,
        "x": expiry,
    }


def _sign_cursor_fields(fields: dict[str, int | str], signing_key: str) -> str:
    material = json.dumps(
        fields, separators=(",", ":"), sort_keys=True, ensure_ascii=True
    ).encode("utf-8")
    signature = hmac.new(
        signing_key.encode("utf-8"), material, hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")


def _verify_cursor_signature(
    *,
    sequence: int,
    anchor_digest: str,
    head_sequence: int,
    head_digest: str,
    journal_id: str,
    incarnation: str,
    expiry: int,
    signature: str,
    signing_key: str,
) -> bool:
    """Whether ``signature`` (token field ``g``) is the EXACT HMAC-
    SHA256, keyed by ``signing_key``, over the canonical JSON of every
    OTHER cursor field, including the anchor/head digests (correction
    56b3ed15 DESIGN B) -- constant-time compared
    (:func:`hmac.compare_digest`) so a byte-by-byte forgery attempt
    cannot time its way to a match. Altering ANY field -- not only a
    digest a legitimate prune already dropped the row for -- changes
    the signed material and refuses here, before any database row is
    ever consulted. ``False`` when ``signing_key`` or ``signature`` is
    empty (never verified against nothing)."""

    if not signing_key or not signature:
        return False
    fields = _signable_cursor_fields(
        sequence=sequence,
        anchor_digest=anchor_digest,
        head_sequence=head_sequence,
        head_digest=head_digest,
        journal_id=journal_id,
        incarnation=incarnation,
        expiry=expiry,
    )
    expected = _sign_cursor_fields(fields, signing_key)
    return hmac.compare_digest(expected, signature)


def _encode_cursor(
    sequence: int,
    anchor_digest: str,
    head_sequence: int,
    head_digest: str,
    journal_id: str,
    incarnation: str,
    *,
    signing_key: str,
    issued_at: datetime,
) -> str:
    """Token v10 (correction 56b3ed15, DESIGN B): base64url(JSON)
    ``{s, a, hs, h, j, i, x, g}`` -- the six original fields, an
    explicit expiry ``x`` (``issued_at`` + :data:`CURSOR_LIFETIME_SECONDS`,
    unix seconds), and a signature ``g`` (:func:`_sign_cursor_fields`)
    over everything else. ``""`` for ``signing_key`` (an unavailable/
    pre-migration journal) mints ``"0:"`` instead of a token nothing
    could ever verify."""

    if not signing_key:
        return "0:"
    expiry = int(issued_at.timestamp()) + CURSOR_LIFETIME_SECONDS
    fields = _signable_cursor_fields(
        sequence=sequence,
        anchor_digest=anchor_digest,
        head_sequence=head_sequence,
        head_digest=head_digest,
        journal_id=journal_id,
        incarnation=incarnation,
        expiry=expiry,
    )
    signature = _sign_cursor_fields(fields, signing_key)
    raw = json.dumps(
        {**fields, "g": signature},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(
    token: str,
) -> tuple[int, str, int, str, str, str, int, str] | None:
    """Parse an opaque ``changes`` cursor into ``(sequence,
    anchor_digest, head_sequence, head_digest, journal_id, incarnation,
    expiry, signature)``, or ``None`` for anything that is not even
    shaped like a valid v10 token -- the caller treats that exactly
    like an expired cursor (P1): malformed input, including an old
    v1-v9 token (NONE of which carry a signature at all), is never
    guessed at, silently upgraded, or clamped. ``"0:"`` is the one
    exception: the universal genesis sentinel, returned as ``(0, "",
    0, "", "", "", 0, "")`` (see the module comment above) -- it needs
    no signature, so ``g`` is trivially empty. Every digest/identity
    field is additionally required to be the exact expected hex length,
    and ``g`` the exact expected base64url signature length -- a
    malformed or truncated value can never coincidentally equal a real
    one. This function parses ONLY the shape; the SIGNATURE and EXPIRY
    are verified separately, by the caller, once it has the durable
    ``signing_key`` in hand (:func:`_verify_cursor_signature`), BEFORE
    any of these fields are trusted for anything else."""

    if token == "0:":
        return 0, "", 0, "", "", "", 0, ""
    if not token or not _CURSOR_BASE64_RE.fullmatch(token):
        return None
    padded = token + "=" * (-len(token) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    sequence = parsed.get("s")
    anchor_digest = parsed.get("a")
    head_sequence = parsed.get("hs")
    head_digest = parsed.get("h")
    journal_id = parsed.get("j")
    incarnation = parsed.get("i")
    expiry = parsed.get("x")
    signature = parsed.get("g")
    if (
        not isinstance(sequence, int)
        or isinstance(sequence, bool)
        or not isinstance(anchor_digest, str)
        or not _DIGEST_HEX_RE.fullmatch(anchor_digest)
        or not isinstance(head_sequence, int)
        or isinstance(head_sequence, bool)
        or not isinstance(head_digest, str)
        or not _DIGEST_HEX_RE.fullmatch(head_digest)
        or not isinstance(journal_id, str)
        or not _JOURNAL_ID_HEX_RE.fullmatch(journal_id)
        or not isinstance(incarnation, str)
        or not _INCARNATION_HEX_RE.fullmatch(incarnation)
        or not isinstance(expiry, int)
        or isinstance(expiry, bool)
        or not isinstance(signature, str)
        or not _SIGNATURE_RE.fullmatch(signature)
    ):
        return None
    return (
        sequence,
        anchor_digest,
        head_sequence,
        head_digest,
        journal_id,
        incarnation,
        expiry,
        signature,
    )


def _cursor_for_sequence(
    snap: Database,
    sequence: int,
    journal_id: str,
    incarnation: str,
    *,
    signing_key: str,
    issued_at: datetime,
) -> str:
    """The token naming exactly the durable row at ``sequence`` on
    ``snap``'s own committed cut, self-bound as its own head (anchor and
    head are the same row) plus ``journal_id``/``incarnation``, signed
    and time-bounded (correction 56b3ed15) -- ``"0:"`` for the empty-
    journal/beginning case. Shared by
    :meth:`DatabaseProjectionSource.snapshot` (the cursor beside
    ``revision``) and :meth:`DatabaseProjectionSource.changes` (the
    catch-up token on an expired/malformed cursor and the
    ``next_cursor`` for a fully-caught-up read)."""

    if sequence <= 0:
        return "0:"
    digest = _digest_at_sequence(snap, sequence)
    if not digest:
        return "0:"
    return _encode_cursor(
        sequence,
        digest,
        sequence,
        digest,
        journal_id,
        incarnation,
        signing_key=signing_key,
        issued_at=issued_at,
    )


def _resolve_execution_identity(snap: Database, node_id: str) -> str:
    """Chase ``work_node_bindings`` (the durable roadmap-node ->
    execution-node alias table ``build_graph`` itself resolves through)
    from ``node_id`` to its canonical execution identity, transitively --
    exactly the collapse rule :func:`_project_from_graph` applies to a
    live graph's own nodes (P1/P5): a parent alias that itself collapses
    resolves to ITS canonical id, not the intermediate alias. An
    issue/packet id is never a ``work_node_bindings`` key (that table's
    ``node_id`` is a foreign key into ``work_nodes``, which stores ONLY
    roadmap nodes), so it resolves to itself on the first lookup.
    Cycle-guarded: a durable binding loop is a data bug, never an
    infinite scan.
    """

    current = node_id
    seen: set[str] = set()
    while current not in seen:
        seen.add(current)
        row = snap.execute(
            "SELECT execution_node FROM work_node_bindings WHERE node_id = ?",
            (current,),
        ).fetchone()
        if row is None:
            return current
        current = str(row["execution_node"])
    return current


def _payload_str(payload: dict, key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) and value else None


def _issue_project_key(snap: Database, issue_id: str) -> str | None:
    row = snap.execute(
        "SELECT project_key FROM admitted_issues WHERE issue_id = ?", (issue_id,)
    ).fetchone()
    return str(row["project_key"]) if row is not None else None


def _issue_via_active_claim_or_assignment(snap: Database, cell_id: str) -> str | None:
    """The ONE issue a cell CURRENTLY, UNAMBIGUOUSLY, durably owns, for a
    ``lead_child``/``project_cell`` event whose own payload names no
    ``issue_id`` (P1 correction c826b827 (d), further corrected by
    e8ab1af3: superseding BOTH c5514155's ``ORDER BY ... LIMIT 1`` and
    c826b827's own residual guess).

    ``work_claims_active`` and ``lead_assignments_live`` are each keyed
    by ``issue_id`` (among other columns), NOT by ``cell_id`` alone -- a
    cell can legally hold more than one active development claim, or
    more than one live assignment, at once. Picking "the most recently
    opened/updated" one was an arbitrary, order-dependent guess among
    several equally-live facts. This is CURRENT, MUTABLE, poll-time
    state -- never treated as proof on its own beyond the one genuinely
    unambiguous shape:

    * Exactly one active claim, and no live assignment (or its live
      assignment(s) name only that same issue): that claim's issue.
    * No active claim at all: exactly one live assignment's issue, if
      there is exactly one; otherwise (zero or several) unresolved.

    MORE THAN ONE active claim is UNCONDITIONALLY ambiguous now, even
    when exactly one live assignment happens to agree with one of them
    (e8ab1af3, correcting c826b827's own defect): an assignment is
    itself mutable poll-time state, and agreeing with ONE of several
    concurrently legal claims does not prove which claim any specific
    EVENT actually belongs to -- it is still a guess among several
    equally live facts, merely a narrower one. Any other shape --
    several live assignments with no claim, a live assignment that
    names an issue no claim agrees with -- is likewise ambiguous or
    conflicting and returns ``None``, never a guess: the caller marks
    the event inexact (``snapshot_required``) rather than attributing
    it to an arbitrary one of several legal owners.
    """

    claim_issue_ids = {
        str(row["issue_id"])
        for row in snap.execute(
            "SELECT DISTINCT issue_id FROM work_claims WHERE cell_id = ? "
            "AND role = ? AND state = 'active'",
            (cell_id, BUILDER_CLAIM_ROLE),
        ).fetchall()
    }
    assignment_issue_ids = {
        str(row["issue_id"])
        for row in snap.execute(
            "SELECT DISTINCT issue_id FROM lead_assignments WHERE cell_id = ? "
            "AND state IN ('published', 'acknowledged')",
            (cell_id,),
        ).fetchall()
    }

    if len(claim_issue_ids) == 1:
        (claim_issue,) = claim_issue_ids
        if not assignment_issue_ids or assignment_issue_ids == {claim_issue}:
            return claim_issue
        return None
    if not claim_issue_ids and len(assignment_issue_ids) == 1:
        (assignment_issue,) = assignment_issue_ids
        return assignment_issue
    return None


def _packet_binding(
    snap: Database, *, session_id: str, tool_use_id: str
) -> tuple[str | None, str | None, bool]:
    """``(project_key, issue_id, conflict)`` for the packet(s) this
    exact ``tool_use_id`` reserved in this session -- read from the
    packet's OWN immutable ``project_key``/``issue_id`` columns -- the
    EXACT EVENT-TIME binding for a ``lead_child`` event whose payload
    names a ``tool_use_id`` but no ``issue_id`` directly (P1 correction
    c826b827 (d), further corrected by e8ab1af3 and 73280303): unlike
    :func:`_issue_via_active_claim_or_assignment` (what the cell owns
    RIGHT NOW, at poll time), this names what the event itself was
    bound to when it happened, and is preferred for that reason.

    ``(session_id, tool_use_id)`` is NOT a unique key on
    ``subagent_packets`` (no such constraint exists), so picking
    ``ORDER BY rowid DESC LIMIT 1`` -- "the newest one" -- was itself an
    ownership guess (c826b827): two real reserved packets sharing one
    tool id (a retry, a reused invocation id) attributed every such
    event to whichever happened to be inserted last, silently, with
    ``exact=True``. Every DISTINCT ``(project_key, issue_id)`` pair is
    read first; this resolves to ``(project_key, issue_id, False)``
    ONLY when they all agree on ONE pair.

    Correction 73280303 finding 3: ZERO matching packets (``conflict=
    False``, both fields ``None``) and TWO OR MORE DISAGREEING packets
    (``conflict=True``, both fields ``None``) are now a DISTINCT typed
    outcome -- the caller must NEVER treat a conflict the same as
    "no packet" and fall through to current ownership; only a genuine
    absence may still fall through.

    Correction 73280303 finding 5: the packet's own ``project_key`` is
    read alongside its ``issue_id`` from the SAME unique row, so a
    caller that trusts this binding gets BOTH fields from one immutable
    fact -- never a task with no project (or vice versa) because only
    one of the two was looked up."""

    rows = {
        (str(row["project_key"]), str(row["issue_id"]))
        for row in snap.execute(
            "SELECT DISTINCT project_key, issue_id FROM subagent_packets "
            "WHERE session_id = ? AND tool_use_id = ?",
            (session_id, tool_use_id),
        ).fetchall()
    }
    if len(rows) == 1:
        (project_key, issue_id) = next(iter(rows))
        return project_key, issue_id, False
    if not rows:
        return None, None, False
    return None, None, True


def _task_ids(task_id: str | None) -> tuple[str, ...]:
    return (task_id,) if task_id is not None else ()


def _attribute_event(
    snap: Database, *, aggregate_type: str, aggregate_id: str, payload: dict
) -> tuple[str | None, tuple[str, ...], bool]:
    """Derive ``(project_key, task_ids, exact)`` for ONE
    projection-affecting event, from ``aggregate_type``/``aggregate_id``
    FIRST, then payload fields, resolving every task identity through
    :func:`_resolve_execution_identity` so it names the snapshot's own
    canonical id, never a pre-collapse alias (P1). ``task_ids`` is
    almost always zero or one id; a ``work_edge`` mutation (P1 (b))
    names its TWO canonical endpoints. ``exact`` is ``False`` exactly
    when this event's identity cannot be attributed from durable fields
    at all (an unknown packet/claim/lease/edge id, a malformed ``wake:``
    aggregate, an ambiguous or conflicting cell ownership, ...) -- the
    caller sets ``snapshot_required`` in that case, even though a
    partially-known project may still be reported (never invented,
    never withheld just because it is partial).
    """

    if aggregate_type == "issue":
        # The bare admitted-issue id IS the aggregate id; it is never
        # itself a ``work_node_bindings`` alias (only roadmap nodes are),
        # so resolution is a single confirmatory lookup.
        task_id = _resolve_execution_identity(snap, issue_node_id(aggregate_id))
        project_key = _payload_str(payload, "project_key") or _issue_project_key(
            snap, aggregate_id
        )
        return project_key, _task_ids(task_id), True

    if aggregate_type == "work_node":
        row = snap.execute(
            "SELECT project_key FROM work_nodes WHERE node_id = ?", (aggregate_id,)
        ).fetchone()
        if row is None:
            return None, (), False
        task_id = _resolve_execution_identity(snap, aggregate_id)
        return str(row["project_key"]), _task_ids(task_id), True

    if aggregate_type == "work_edge":
        # ``aggregate_id`` is durably ``f"{from_node}->{to_node}#{kind}"``
        # (P1 correction c826b827 (b)); the payload itself carries the
        # durable identity in full -- ``from_node``/``to_node``/
        # ``project_key`` -- for both ``work_graph.edge_upserted`` (a
        # fresh or refreshed row) and ``work_graph.edge_removed`` (the
        # owning project read BEFORE the delete, in the same
        # transaction, by ``WorkGraphStore.remove_edge_in``). EVERY
        # such mutation changes the snapshot's own edge set (a removal)
        # or an endpoint's reported parentage/prerequisites (an
        # upsert), for EITHER the 'parent' or 'prerequisite' kind --
        # there is no non-projection-affecting ``work_edge`` event.
        # Both endpoints are reported, each alias-collapsed through the
        # SAME :func:`_resolve_execution_identity` every other task
        # identity in this module uses, so a roadmap-alias endpoint
        # reports its canonical executor, never the pre-collapse alias.
        from_node = _payload_str(payload, "from_node")
        to_node = _payload_str(payload, "to_node")
        project_key = _payload_str(payload, "project_key")
        if from_node is None or to_node is None or project_key is None:
            return None, (), False
        return (
            project_key,
            (
                _resolve_execution_identity(snap, from_node),
                _resolve_execution_identity(snap, to_node),
            ),
            True,
        )

    if aggregate_type == "subagent_packet":
        row = snap.execute(
            "SELECT project_key, issue_id FROM subagent_packets "
            "WHERE packet_id = ?",
            (aggregate_id,),
        ).fetchone()
        if row is None:
            return None, (), False
        task_id = _resolve_execution_identity(
            snap, issue_node_id(str(row["issue_id"]))
        )
        return str(row["project_key"]), _task_ids(task_id), True

    if aggregate_type == "lead_child":
        # Aggregate id is durably ``f"{session_id}:{child_id}"``
        # (never itself containing a colon in ``session_id``).
        # ``lead_children`` carries no ``issue_id`` column at all, so a
        # payload that omits it (``lead_child.start_replayed``,
        # ``.execution_superseded``, ``.invocation_ambiguous``, ...)
        # must resolve the TASK through durable ownership (P1 (d)).
        #
        # ``project_cells`` carries no unique constraint on
        # ``session_id`` (correction e8ab1af3): picking the row with the
        # latest ``updated_at`` was itself a LIMIT-1 guess among
        # POSSIBLY SEVERAL live cells for one session. Every DISTINCT
        # cell this session currently names is read first; resolved
        # only when there is exactly one.
        session_id = aggregate_id.split(":", 1)[0]
        cell_rows = snap.execute(
            "SELECT DISTINCT cell_id, project_key FROM project_cells "
            "WHERE session_id = ?",
            (session_id,),
        ).fetchall()
        if len(cell_rows) == 1:
            cell_id: str | None = str(cell_rows[0]["cell_id"])
            cell_project_key: str | None = str(cell_rows[0]["project_key"])
        else:
            cell_id = None
            cell_project_key = None
        project_key = _payload_str(payload, "project_key") or cell_project_key
        issue_id = _payload_str(payload, "issue_id")
        if issue_id is None:
            tool_use_id = _payload_str(payload, "tool_use_id")
            if tool_use_id is not None:
                # An EXACT EVENT-TIME binding -- the payload's own
                # ``tool_use_id``, resolved through the packet it
                # reserved -- is checked and preferred, since a cell's
                # claim/assignment can legitimately move on between
                # when the event happened and when this projection
                # polls it. Correction 73280303 finding 3: a CONFLICTING
                # packet set is a typed outcome distinct from "no
                # packet" and NEVER falls through to current ownership
                # below. An unambiguous packet that DISAGREES with a
                # resolved current owner is a genuine conflict between
                # the event and now -- inexact, never a guess which one
                # is "right"; one that agrees, or finds no current
                # owner at all, is exact, and its own immutable
                # ``project_key`` (finding 5) fills in what the cell
                # alone could not (e.g. several current cells for this
                # session).
                packet_project_key, packet_issue_id, packet_conflict = (
                    _packet_binding(
                        snap, session_id=session_id, tool_use_id=tool_use_id
                    )
                )
                if packet_conflict:
                    issue_id = None
                elif packet_issue_id is not None:
                    current_issue_id = (
                        _issue_via_active_claim_or_assignment(snap, cell_id)
                        if cell_id is not None
                        else None
                    )
                    if (
                        current_issue_id is None
                        or current_issue_id == packet_issue_id
                    ):
                        issue_id = packet_issue_id
                        project_key = project_key or packet_project_key
                    else:
                        issue_id = None
                else:
                    # Genuinely no packet at all under this id -- falls
                    # through to current ownership, exactly as absent
                    # evidence always has.
                    issue_id = (
                        _issue_via_active_claim_or_assignment(snap, cell_id)
                        if cell_id is not None
                        else None
                    )
            # else: truly payload-less (no ``tool_use_id`` at all, e.g.
            # ``lead_child.start_replayed``/``.reconciled``) -- no
            # immutable event-time identity was ever journaled for this
            # event, so "what the cell owns right now" is ONLY mutable
            # poll-time state and is NEVER promoted to event-time truth
            # (correction 73280303 finding 4): ``issue_id`` stays
            # ``None`` unconditionally. ``project_key`` is unaffected --
            # the cell's own current project binding is independent,
            # durable-enough presentation info, not a task identity
            # claim.
        task_id = (
            _resolve_execution_identity(snap, issue_node_id(issue_id))
            if issue_id is not None
            else None
        )
        if task_id is not None and project_key is None:
            # Correction 73280303 finding 5: a task with no project is
            # an INCOMPLETE identity -- refused whole, never reported
            # partially. (The converse -- a project with no task, e.g.
            # every genuinely ambiguous-ownership case above -- remains
            # legitimate partial reporting, unchanged from every prior
            # round: the cell's own project binding is a real,
            # independent fact even when the task itself cannot be
            # pinned down.)
            task_id = None
        return project_key, _task_ids(task_id), task_id is not None

    if aggregate_type == "worktree_lease":
        project_key = _payload_str(payload, "project_key")
        issue_id = _payload_str(payload, "issue_id")
        if project_key is None or issue_id is None:
            row = snap.execute(
                "SELECT project_key, issue_id FROM worktree_leases "
                "WHERE lease_id = ?",
                (aggregate_id,),
            ).fetchone()
            if row is not None:
                project_key = project_key or str(row["project_key"])
                issue_id = issue_id or str(row["issue_id"])
        task_id = (
            _resolve_execution_identity(snap, issue_node_id(issue_id))
            if issue_id is not None
            else None
        )
        return project_key, _task_ids(task_id), project_key is not None

    if aggregate_type == "project_cell":
        # Same gap as ``lead_child`` above: a ``project_cells`` row
        # carries no ``issue_id`` column, so an event whose payload
        # omits one (``project_cell.incumbent_retired`` and similar)
        # must fall back to the cell's own durable ownership -- now
        # ambiguity-safe across several legal claims/assignments (P1
        # (d)) -- or ``exact`` is ``False``. ``project_cell`` events
        # never carry a ``tool_use_id``, so there is no event-time
        # packet binding to prefer here.
        cell_id = aggregate_id
        row = snap.execute(
            "SELECT project_key FROM project_cells WHERE cell_id = ?",
            (cell_id,),
        ).fetchone()
        project_key = _payload_str(payload, "project_key") or (
            str(row["project_key"]) if row is not None else None
        )
        issue_id = _payload_str(payload, "issue_id")
        if issue_id is None:
            issue_id = _issue_via_active_claim_or_assignment(snap, cell_id)
        task_id = (
            _resolve_execution_identity(snap, issue_node_id(issue_id))
            if issue_id is not None
            else None
        )
        return project_key, _task_ids(task_id), task_id is not None

    if aggregate_type == "work_claim":
        project_key = _payload_str(payload, "project_key")
        issue_id = _payload_str(payload, "issue_id")
        if project_key is None or issue_id is None:
            row = snap.execute(
                "SELECT project_key, issue_id FROM work_claims WHERE claim_id = ?",
                (aggregate_id,),
            ).fetchone()
            if row is not None:
                project_key = project_key or str(row["project_key"])
                issue_id = issue_id or str(row["issue_id"])
        task_id = (
            _resolve_execution_identity(snap, issue_node_id(issue_id))
            if issue_id is not None
            else None
        )
        return project_key, _task_ids(task_id), project_key is not None

    if aggregate_type == "wake_delivery":
        wake_match = _WAKE_AGGREGATE_RE.match(aggregate_id)
        if wake_match is None:
            return None, (), False
        project_key = wake_match.group(1)
        issue_id = _payload_str(payload, "issue_id")
        task_id = (
            _resolve_execution_identity(snap, issue_node_id(issue_id))
            if issue_id is not None
            else None
        )
        return project_key, _task_ids(task_id), True

    if aggregate_type == "lead_assignment":
        # ``aggregate_id`` is inconsistently EITHER the assignment id
        # or (on ``assignment.superseded``) the issue id -- never a
        # reliable key on its own -- so this relies on ``issue_id``,
        # which every ``lead_assignment`` payload names.
        issue_id = _payload_str(payload, "issue_id")
        if issue_id is None:
            return None, (), False
        task_id = _resolve_execution_identity(snap, issue_node_id(issue_id))
        project_key = _payload_str(payload, "project_key") or _issue_project_key(
            snap, issue_id
        )
        return project_key, _task_ids(task_id), True

    if aggregate_type in ("review", "lead_correction"):
        table = "reviews" if aggregate_type == "review" else "lead_corrections"
        id_column = "review_id" if aggregate_type == "review" else "correction_id"
        project_key = _payload_str(payload, "project_key")
        issue_id = _payload_str(payload, "issue_id")
        if project_key is None or issue_id is None:
            row = snap.execute(
                f"SELECT project_key, issue_id FROM {table} WHERE {id_column} = ?",
                (aggregate_id,),
            ).fetchone()
            if row is not None:
                project_key = project_key or str(row["project_key"])
                issue_id = issue_id or str(row["issue_id"])
        task_id = (
            _resolve_execution_identity(snap, issue_node_id(issue_id))
            if issue_id is not None
            else None
        )
        return project_key, _task_ids(task_id), project_key is not None

    return None, (), False
