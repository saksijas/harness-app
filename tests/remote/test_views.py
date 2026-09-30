"""Phone-safe status views with fail-closed redaction (INFRA-174)."""

from __future__ import annotations

import json
import os
import shutil
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

import hermes_orchestrator.remote.views as remote_views
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import CURSOR_LIFETIME_SECONDS, EventInput, EventStore
from hermes_orchestrator.graph_lifecycle import bind_node
from hermes_orchestrator.lead_children import LeadChildTracker
from hermes_orchestrator.project_work_graph import (
    WorkGraphStore,
    issue_node_id,
    packet_node_id,
    roadmap_node_id,
)
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.remote.api import _MAX_PROJECTION_CURSOR_LENGTH
from hermes_orchestrator.remote.views import (
    REDACTED_PLACEHOLDER,
    ContextBand,
    DatabaseProjectionSource,
    OperationsSummary,
    ProjectionViewService,
    ProjectPauseInput,
    ProjectPauseView,
    ProjectStatusInput,
    ProjectView,
    QueueItemInput,
    QueueItemView,
    RedactionError,
    ResourceBand,
    ResourceInput,
    ResourceView,
    ReviewInput,
    ReviewView,
    StallInput,
    StallView,
    StatusViewService,
    SystemOperatingStateInput,
    SystemOperatingStateView,
    WorkerStatusInput,
    WorkerView,
)
from hermes_orchestrator.subagent_packets import SubagentPackets
from hermes_orchestrator.work_claims import WorkClaims

# The default on-state a benign fixture reports: never held, never a
# reason to guard against.
_ON_STATE = SystemOperatingStateInput(
    intent="on", phase="on", reason="", execution_allowed=True
)

FORBIDDEN_TERMS = (
    # Plan-mandated floor.
    "email",
    "phone",
    "token",
    "secret",
    "raw_output",
    "environment",
    # Extended local floor: credential vocabulary and real Keychain names.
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


# The per-project repositories the tests configure for review-link
# provenance; each alias's canonical PR URL is the only value _guard_pr_url
# may accept for that alias. Deliberately not this project's real
# repository: provenance must be config-driven, per project.
CONFIGURED_GITHUB_REPOS = {
    "project-1": "acme/widgets",
    "project-2": "beta/rockets",
}
CANONICAL_PR_URL = "https://github.com/acme/widgets/pull/19"
SECOND_CANONICAL_PR_URL = "https://github.com/beta/rockets/pull/23"


class FakeAuditSink:
    def __init__(self) -> None:
        self.events: list[EventInput] = []

    def append(self, event: EventInput) -> None:
        self.events.append(event)


class FakeStatusSource:
    def __init__(
        self,
        *,
        projects: list[ProjectStatusInput] | None = None,
        workers: list[WorkerStatusInput] | None = None,
        queue_items: list[QueueItemInput] | None = None,
        resources_input: ResourceInput | None = None,
        reviews: list[ReviewInput] | None = None,
        stalls: list[StallInput] | None = None,
        system_state_input: SystemOperatingStateInput | None = None,
        project_pauses: list[ProjectPauseInput] | None = None,
    ) -> None:
        self._projects = projects or []
        self._workers = workers or []
        self._queue_items = queue_items or []
        self._resources = resources_input
        self._reviews = reviews or []
        self._stalls = stalls or []
        self._system_state = system_state_input or _ON_STATE
        self._project_pauses = project_pauses or []

    def projects(self) -> list[ProjectStatusInput]:
        return self._projects

    def workers(self) -> list[WorkerStatusInput]:
        return self._workers

    def queue_items(self) -> list[QueueItemInput]:
        return self._queue_items

    def resources(self) -> ResourceInput | None:
        return self._resources

    def reviews(self) -> list[ReviewInput]:
        return self._reviews

    def stalls(self) -> list[StallInput]:
        return self._stalls

    def system_state(self) -> SystemOperatingStateInput:
        return self._system_state

    def project_pauses(self) -> list[ProjectPauseInput]:
        return self._project_pauses


def _benign_source() -> FakeStatusSource:
    return FakeStatusSource(
        projects=[
            ProjectStatusInput(
                project_alias="project-1",
                state="active",
                age_seconds=5400,
            )
        ],
        workers=[
            WorkerStatusInput(
                worker_alias="worker-1",
                profile_alias="profile-a",
                project_alias="project-1",
                state="working",
                age_seconds=1800,
                context_band=ContextBand.OK,
            )
        ],
        queue_items=[
            QueueItemInput(
                issue_alias="issue-101",
                project_alias="project-1",
                state="queued",
                age_seconds=600,
            )
        ],
        resources_input=ResourceInput(
            band=ResourceBand.GREEN,
            available_memory_gib=32.0,
            total_memory_gib=64.0,
            load_one=2.5,
            logical_cpus=10,
            disk_free_gib=120.0,
        ),
        reviews=[
            ReviewInput(
                issue_alias="issue-99",
                project_alias="project-1",
                state="awaiting_verdict",
                pr_url=CANONICAL_PR_URL,
                ci_status="none",
                age_seconds=900,
            )
        ],
        stalls=[
            StallInput(
                worker_alias="worker-2",
                project_alias="project-1",
                stall_summary="no activity for 45 minutes",
                age_seconds=2700,
                checkpoint_eligible=True,
            )
        ],
    )


def _service(
    source: FakeStatusSource | None = None,
    sink: FakeAuditSink | None = None,
) -> StatusViewService:
    return StatusViewService(
        source=source or _benign_source(),
        audit=sink or FakeAuditSink(),
        github_repos=CONFIGURED_GITHUB_REPOS,
    )


def test_summary_contains_no_forbidden_terms() -> None:
    payload = _service().summary().model_dump()
    serialized = json.dumps(payload).lower()
    for forbidden in FORBIDDEN_TERMS:
        assert forbidden not in serialized, forbidden


def test_summary_renders_benign_content() -> None:
    summary = _service().summary()
    assert summary.projects[0].project_alias == "project-1"
    assert summary.workers[0].context_band == ContextBand.OK
    assert summary.queue[0].issue_alias == "issue-101"
    assert summary.resources is not None
    assert summary.resources.band == ResourceBand.GREEN
    assert summary.reviews[0].pr_url == CANONICAL_PR_URL
    assert summary.stalls[0].checkpoint_eligible is True


def test_summary_renders_without_resources() -> None:
    source = _benign_source()
    source._resources = None
    summary = _service(source).summary()
    assert summary.resources is None


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (ProjectView, {"project_alias", "state", "age_seconds"}),
        (
            WorkerView,
            {
                "worker_alias",
                "profile_alias",
                "project_alias",
                "state",
                "age_seconds",
                "context_band",
            },
        ),
        (QueueItemView, {"issue_alias", "project_alias", "state", "age_seconds"}),
        (
            ResourceView,
            {
                "band",
                "available_memory_gib",
                "total_memory_gib",
                "load_one",
                "logical_cpus",
                "disk_free_gib",
            },
        ),
        (
            ReviewView,
            {
                "issue_alias",
                "project_alias",
                "state",
                "pr_url",
                "ci_status",
                "age_seconds",
            },
        ),
        (
            StallView,
            {
                "worker_alias",
                "project_alias",
                "stall_summary",
                "age_seconds",
                "checkpoint_eligible",
            },
        ),
        (
            OperationsSummary,
            {
                "projects",
                "workers",
                "queue",
                "resources",
                "reviews",
                "stalls",
                "system_state",
                "project_pauses",
            },
        ),
        (
            SystemOperatingStateView,
            {"intent", "phase", "reason", "execution_allowed"},
        ),
        (
            ProjectPauseView,
            {"project_alias", "reason", "actor", "paused_at"},
        ),
    ],
)
def test_view_models_expose_exactly_allowlisted_fields(model, expected) -> None:
    assert set(model.model_fields.keys()) == expected


def test_serialized_summary_has_exact_key_sets() -> None:
    source = _benign_source()
    source._project_pauses = [
        ProjectPauseInput(
            project_alias="project-1",
            reason="operator requested a pause",
            actor="operator",
            paused_at="2026-09-14T00:00:00+00:00",
        )
    ]
    payload = _service(source).summary().model_dump()
    assert set(payload.keys()) == {
        "projects",
        "workers",
        "queue",
        "resources",
        "reviews",
        "stalls",
        "system_state",
        "project_pauses",
    }
    assert set(payload["projects"][0].keys()) == {
        "project_alias",
        "state",
        "age_seconds",
    }
    assert set(payload["stalls"][0].keys()) == {
        "worker_alias",
        "project_alias",
        "stall_summary",
        "age_seconds",
        "checkpoint_eligible",
    }
    assert set(payload["system_state"].keys()) == {
        "intent",
        "phase",
        "reason",
        "execution_allowed",
    }
    assert set(payload["project_pauses"][0].keys()) == {
        "project_alias",
        "reason",
        "actor",
        "paused_at",
    }


def test_view_models_reject_unexpected_fields() -> None:
    with pytest.raises(ValidationError):
        ProjectView(
            project_alias="project-1",
            state="active",
            age_seconds=1,
            internal_note="db-row-leak",
        )
    with pytest.raises(ValidationError):
        OperationsSummary(
            projects=[],
            workers=[],
            queue=[],
            resources=None,
            reviews=[],
            stalls=[],
            system_state=SystemOperatingStateView(
                intent="on", phase="on", reason="", execution_allowed=True
            ),
            project_pauses=[],
            debug="leak",
        )


def test_view_models_are_frozen() -> None:
    view = ProjectView(project_alias="project-1", state="active", age_seconds=1)
    with pytest.raises(ValidationError):
        view.state = "changed"


@pytest.mark.parametrize(
    "suspect",
    [
        "token=abc123DEF",
        "Bearer TOKEN abc123DEF",
        "SECRET abc123DEF",
        "session-signing abc123DEF",
        "api_key abc123DEF",
    ],
)
def test_suspect_stall_summary_is_redacted_not_failed(suspect: str) -> None:
    """INFRA-284: ``stall_summary`` is free text, not a curated alias, so a
    suspect value still redacts -- but only that field, not the page."""

    sink = FakeAuditSink()
    source = _benign_source()
    source._stalls = [
        StallInput(
            worker_alias="worker-2",
            project_alias="project-1",
            stall_summary=suspect,
            age_seconds=2700,
            checkpoint_eligible=False,
        )
    ]
    summary = _service(source, sink).summary()
    # The rest of the summary still renders.
    assert summary.stalls[0].stall_summary == REDACTED_PLACEHOLDER
    assert summary.projects[0].project_alias == "project-1"
    # The suspect value must never leak: not in the summary, not in the event.
    serialized = json.dumps(summary.model_dump())
    assert "abc123DEF" not in serialized
    assert len(sink.events) == 1
    event = sink.events[0]
    assert event.event_type == "redaction_applied"
    assert event.aggregate_type == "remote_view"
    assert "abc123DEF" not in json.dumps(event.payload)
    assert event.payload["field"] == "stall_summary"
    assert event.payload["matched_term"]


def test_summary_surfaces_held_system_state() -> None:
    source = _benign_source()
    source._system_state = SystemOperatingStateInput(
        intent="off",
        phase="winding_down",
        reason="operator requested wind-down",
        execution_allowed=False,
    )
    summary = _service(source).summary()
    assert summary.system_state.intent == "off"
    assert summary.system_state.phase == "winding_down"
    assert summary.system_state.reason == "operator requested wind-down"
    assert summary.system_state.execution_allowed is False


def test_summary_surfaces_project_pauses() -> None:
    source = _benign_source()
    source._project_pauses = [
        ProjectPauseInput(
            project_alias="project-1",
            reason="investigating a flaky suite",
            actor="operator",
            paused_at="2026-09-14T00:00:00+00:00",
        )
    ]
    summary = _service(source).summary()
    assert len(summary.project_pauses) == 1
    pause = summary.project_pauses[0]
    assert pause.project_alias == "project-1"
    assert pause.reason == "investigating a flaky suite"
    assert pause.actor == "operator"
    assert pause.paused_at == "2026-09-14T00:00:00+00:00"


@pytest.mark.parametrize(
    "suspect",
    [
        "token=abc123DEF",
        "SECRET abc123DEF",
        "api_key abc123DEF",
    ],
)
def test_suspect_system_state_reason_is_redacted_not_failed(suspect: str) -> None:
    sink = FakeAuditSink()
    source = _benign_source()
    source._system_state = SystemOperatingStateInput(
        intent="off", phase="blocked", reason=suspect, execution_allowed=False
    )
    summary = _service(source, sink).summary()
    assert summary.system_state.reason == REDACTED_PLACEHOLDER
    assert summary.system_state.intent == "off"
    serialized = json.dumps(summary.model_dump())
    assert "abc123DEF" not in serialized
    assert len(sink.events) == 1
    event = sink.events[0]
    assert event.event_type == "redaction_applied"
    assert "abc123DEF" not in json.dumps(event.payload)
    assert event.payload["view"] == "system_state"
    assert event.payload["field"] == "reason"


@pytest.mark.parametrize(
    "suspect",
    [
        "token=abc123DEF",
        "SECRET abc123DEF",
        "api_key abc123DEF",
    ],
)
def test_suspect_project_pause_reason_is_redacted_not_failed(suspect: str) -> None:
    sink = FakeAuditSink()
    source = _benign_source()
    source._project_pauses = [
        ProjectPauseInput(
            project_alias="project-1",
            reason=suspect,
            actor="operator",
            paused_at="2026-09-14T00:00:00+00:00",
        )
    ]
    summary = _service(source, sink).summary()
    assert summary.project_pauses[0].reason == REDACTED_PLACEHOLDER
    assert summary.project_pauses[0].project_alias == "project-1"
    serialized = json.dumps(summary.model_dump())
    assert "abc123DEF" not in serialized
    assert len(sink.events) == 1
    event = sink.events[0]
    assert event.event_type == "redaction_applied"
    assert "abc123DEF" not in json.dumps(event.payload)
    assert event.payload["view"] == "project_pause"
    assert event.payload["field"] == "reason"


@pytest.mark.parametrize(
    "suspect",
    [
        "token=abc123DEF",
        "SECRET abc123DEF",
    ],
)
def test_suspect_project_pause_actor_is_redacted_not_failed(suspect: str) -> None:
    sink = FakeAuditSink()
    source = _benign_source()
    source._project_pauses = [
        ProjectPauseInput(
            project_alias="project-1",
            reason="operator requested a pause",
            actor=suspect,
            paused_at="2026-09-14T00:00:00+00:00",
        )
    ]
    summary = _service(source, sink).summary()
    assert summary.project_pauses[0].actor == REDACTED_PLACEHOLDER
    serialized = json.dumps(summary.model_dump())
    assert "abc123DEF" not in serialized
    assert len(sink.events) == 1
    assert sink.events[0].event_type == "redaction_applied"
    assert sink.events[0].payload["field"] == "actor"


def test_suspect_pr_url_fails_closed() -> None:
    sink = FakeAuditSink()
    source = _benign_source()
    source._reviews = [
        ReviewInput(
            issue_alias="issue-99",
            project_alias="project-1",
            state="awaiting_verdict",
            pr_url="https://github.example/org/repo/pull/19?access_token=abc123DEF",
            ci_status="none",
            age_seconds=900,
        )
    ]
    with pytest.raises(RedactionError):
        _service(source, sink).summary()
    assert [event.event_type for event in sink.events] == ["redaction_failure"]


def _review_source(
    pr_url: str, project_alias: str = "project-1"
) -> FakeStatusSource:
    source = _benign_source()
    source._reviews = [
        ReviewInput(
            issue_alias="issue-99",
            project_alias=project_alias,
            state="awaiting_verdict",
            pr_url=pr_url,
            ci_status="none",
            age_seconds=900,
        )
    ]
    return source


def test_canonical_pr_url_for_the_configured_repository_renders() -> None:
    sink = FakeAuditSink()
    summary = _service(_review_source(CANONICAL_PR_URL), sink).summary()
    assert summary.reviews[0].pr_url == CANONICAL_PR_URL
    assert sink.events == []


def test_each_alias_canonical_pr_url_renders_for_its_own_project() -> None:
    sink = FakeAuditSink()
    source = _benign_source()
    source._reviews = [
        ReviewInput(
            issue_alias="issue-99",
            project_alias="project-1",
            state="awaiting_verdict",
            pr_url=CANONICAL_PR_URL,
            ci_status="none",
            age_seconds=900,
        ),
        ReviewInput(
            issue_alias="issue-23",
            project_alias="project-2",
            state="awaiting_verdict",
            pr_url=SECOND_CANONICAL_PR_URL,
            ci_status="none",
            age_seconds=300,
        ),
    ]
    summary = _service(source, sink).summary()
    assert [review.pr_url for review in summary.reviews] == [
        CANONICAL_PR_URL,
        SECOND_CANONICAL_PR_URL,
    ]
    assert sink.events == []


@pytest.mark.parametrize(
    ("project_alias", "pr_url", "reason"),
    [
        # Cross-project: each alias carrying the OTHER project's canonical
        # URL must fail even though the URL is canonical somewhere.
        ("project-2", CANONICAL_PR_URL, "unverified_pr_link"),
        ("project-1", SECOND_CANONICAL_PR_URL, "unverified_pr_link"),
        # Unknown or unmapped aliases fail closed even with canonical-looking
        # URLs for configured repositories.
        ("project-3", CANONICAL_PR_URL, "unmapped_project"),
        ("project-3", SECOND_CANONICAL_PR_URL, "unmapped_project"),
        ("", CANONICAL_PR_URL, "unmapped_project"),
    ],
)
def test_pr_url_not_bound_to_its_project_fails_closed(
    project_alias: str, pr_url: str, reason: str
) -> None:
    sink = FakeAuditSink()
    service = _service(_review_source(pr_url, project_alias), sink)
    with pytest.raises(RedactionError) as excinfo:
        service.summary()
    # Neither the URL nor the alias leaks: not in the error, not in the event.
    assert pr_url not in str(excinfo.value)
    if project_alias:
        assert project_alias not in str(excinfo.value)
    assert len(sink.events) == 1
    event = sink.events[0]
    assert event.event_type == "redaction_failure"
    assert event.aggregate_type == "remote_view"
    assert event.payload == {
        "view": "review",
        "field": "pr_url",
        "reason": reason,
    }
    serialized = json.dumps(event.payload)
    assert pr_url not in serialized
    if project_alias:
        assert project_alias not in serialized


def test_repository_mapping_is_copied_at_construction() -> None:
    mapping = dict(CONFIGURED_GITHUB_REPOS)
    sink = FakeAuditSink()
    service = _service(_review_source(CANONICAL_PR_URL), sink)
    hostile_service = StatusViewService(
        source=_review_source(CANONICAL_PR_URL),
        audit=sink,
        github_repos=mapping,
    )
    # Mutating the caller's mapping after construction must not redirect
    # validation: the service holds its own immutable copy.
    mapping["project-1"] = "mallory/widgets"
    mapping.pop("project-2")
    assert service.summary().reviews[0].pr_url == CANONICAL_PR_URL
    assert hostile_service.summary().reviews[0].pr_url == CANONICAL_PR_URL
    assert sink.events == []


def test_authentic_pr_url_with_a_forbidden_word_is_redacted_not_failed() -> None:
    """INFRA-284: a pr_url that is proven authentic (byte-exact match to
    its project's configured repository) but happens to contain forbidden
    vocabulary -- an unusually named repository -- redacts just that value
    rather than failing the whole page, matching every other field."""

    sink = FakeAuditSink()
    repos = {**CONFIGURED_GITHUB_REPOS, "project-1": "acme/token-service"}
    canonical = "https://github.com/acme/token-service/pull/7"
    source = _review_source(canonical)
    summary = StatusViewService(
        source=source, audit=sink, github_repos=repos
    ).summary()
    assert summary.reviews[0].pr_url == REDACTED_PLACEHOLDER
    # The genuinely sensitive-looking value never leaks anywhere.
    serialized = json.dumps(summary.model_dump())
    assert "token-service" not in serialized
    assert len(sink.events) == 1
    event = sink.events[0]
    assert event.event_type == "redaction_applied"
    assert event.payload["view"] == "review"
    assert event.payload["field"] == "pr_url"
    assert "token-service" not in json.dumps(event.payload)


@pytest.mark.parametrize(
    "pr_url",
    [
        # Foreign and lookalike hosts.
        "https://phishing.example/acme/widgets/pull/19",
        "https://github.com.evil.test/acme/widgets/pull/19",
        "https://gíthub.com/acme/widgets/pull/19",
        "https://GitHub.com/acme/widgets/pull/19",
        # Scheme and authority tricks.
        "//github.com/acme/widgets/pull/19",
        "http://github.com/acme/widgets/pull/19",
        "HTTPS://github.com/acme/widgets/pull/19",
        "javascript:alert(1)",
        "data:text/html,unverified",
        "https://user@github.com/acme/widgets/pull/19",
        "https://github.com:443/acme/widgets/pull/19",
        "https://github.com\\acme/widgets/pull/19",
        # Wrong repository.
        "https://github.com/mallory/widgets/pull/19",
        "https://github.com/acme/gadgets/pull/19",
        # Unexpected path components.
        "https://github.com/acme/widgets/pull/19/files",
        "https://github.com/acme/widgets/pull/19/",
        "https://github.com/acme/widgets/pulls/19",
        "https://github.com/acme/widgets/pull/%31%39",
        "https://github.com/acme/widgets/pull/19?tab=diff",
        "https://github.com/acme/widgets/pull/19#top",
        # Malformed pull numbers.
        "https://github.com/acme/widgets/pull/0",
        "https://github.com/acme/widgets/pull/019",
        "https://github.com/acme/widgets/pull/-19",
        "https://github.com/acme/widgets/pull/nineteen",
        "https://github.com/acme/widgets/pull/١٩",
        "https://github.com/acme/widgets/pull/",
        # Not a URL at all.
        "not a url",
        "",
    ],
)
def test_unverified_pr_url_fails_closed_without_leaking(pr_url: str) -> None:
    sink = FakeAuditSink()
    service = _service(_review_source(pr_url), sink)
    with pytest.raises(RedactionError) as excinfo:
        service.summary()
    # The rejected value never leaks: not in the error, not in the event.
    if pr_url:
        assert pr_url not in str(excinfo.value)
    assert len(sink.events) == 1
    event = sink.events[0]
    assert event.event_type == "redaction_failure"
    assert event.aggregate_type == "remote_view"
    assert event.payload["view"] == "review"
    assert event.payload["field"] == "pr_url"
    assert event.payload["reason"] == "unverified_pr_link"
    if pr_url:
        assert pr_url not in json.dumps(event.payload)


def test_suspect_looking_alias_renders_verbatim() -> None:
    """INFRA-284: aliases are curated identifiers, not freeform text -- an
    ordinary-if-alarming-looking alias (like the reported ``environment``
    project alias) must render, not fail the whole page or get redacted."""

    sink = FakeAuditSink()
    source = _benign_source()
    source._workers = [
        WorkerStatusInput(
            worker_alias="worker-PASSWORD-1",
            profile_alias="profile-a",
            project_alias="project-1",
            state="working",
            age_seconds=1800,
            context_band=ContextBand.OK,
        )
    ]
    summary = _service(source, sink).summary()
    assert summary.workers[0].worker_alias == "worker-PASSWORD-1"
    assert sink.events == []


def test_project_alias_containing_a_forbidden_word_renders() -> None:
    """The exact INFRA-284 repro: durable events at 16:49:12 and 16:49:51
    reported view=project, field=project_alias, matched_term=environment,
    and the whole summary failed. An ordinary alias must render."""

    sink = FakeAuditSink()
    source = _benign_source()
    source._projects = [
        ProjectStatusInput(
            project_alias="environment-alpha", state="active", age_seconds=5400
        )
    ]
    summary = _service(source, sink).summary()
    assert summary.projects[0].project_alias == "environment-alpha"
    assert sink.events == []


def test_band_enums_are_closed() -> None:
    assert {band.value for band in ResourceBand} == {
        "unknown",
        "green",
        "yellow",
        "red",
    }
    assert {band.value for band in ContextBand} == {
        "unknown",
        "ok",
        "prepare",
        "rotate",
    }
    with pytest.raises(ValueError):
        ResourceBand("critical")
    with pytest.raises(ValueError):
        ContextBand("high")


# ---------------------------------------------------------------------------
# INFRA-350 slice A1: ProjectionViewService / DatabaseProjectionSource.
# ---------------------------------------------------------------------------

PROJECT = "demo"
NOW = datetime(2026, 9, 7, 12, 0, 0, tzinfo=UTC)


def seed_journal_identity(database: Database, *, journal_id: str | None = None) -> str:
    """``Database.open`` now mints the ``journal_identity`` singleton
    itself (migration 0115, correction 73280303) -- this helper is kept
    ONLY for tests that need to OVERRIDE the migration's own random
    pick, e.g. to force two SEPARATE ``Database`` instances to share
    the same identity for a cross-journal proof. The table carries no
    singleton CHECK constraint (only a bare ``PRIMARY KEY`` on
    ``journal_id`` itself), so an explicit override first DELETEs the
    migration's own row before inserting the desired one -- otherwise a
    different id would coexist beside it rather than replace it, and
    ``_journal_identity``'s own ``LIMIT 1`` read could silently keep
    returning the migration's original pick. With no explicit
    ``journal_id``, this is a no-op against an already-migrated
    database (``INSERT OR IGNORE`` finds the migration's row already
    there). Returns the id actually stored."""

    with database.transaction() as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS journal_identity("
            "journal_id TEXT NOT NULL PRIMARY KEY, "
            "signing_key TEXT NOT NULL, "
            "created_at TEXT NOT NULL)"
        )
        if journal_id is not None:
            connection.execute("DELETE FROM journal_identity")
            connection.execute(
                "INSERT INTO journal_identity"
                "(journal_id, signing_key, created_at) VALUES (?, ?, ?)",
                (journal_id, uuid.uuid4().hex + uuid.uuid4().hex, NOW.isoformat()),
            )
        else:
            connection.execute(
                "INSERT OR IGNORE INTO journal_identity"
                "(journal_id, signing_key, created_at) VALUES (?, ?, ?)",
                (
                    uuid.uuid4().hex,
                    uuid.uuid4().hex + uuid.uuid4().hex,
                    NOW.isoformat(),
                ),
            )
    row = database.execute("SELECT journal_id FROM journal_identity").fetchone()
    assert row is not None
    return str(row["journal_id"])


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def seed_issue(
    database: Database,
    issue_id: str,
    *,
    state: str,
    project_key: str = PROJECT,
    priority: int = 1,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, admitted_at, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                issue_id,
                project_key,
                priority,
                state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def seed_packet(
    database: Database,
    packet_id: str,
    *,
    issue_id: str,
    state: str,
    allowed_files: list[str] | None = None,
    worktree: str | None = None,
    depends_on: list[str] | None = None,
    session_id: str = "session-1",
    model_tier: str = "sonnet",
    project_key: str = PROJECT,
    cell_id: str = "cell-1",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO subagent_packets("
            "packet_id, issue_id, project_key, cell_id, session_id, "
            "generation, model_tier, effort, allowed_files_json, "
            "worktree, depends_on_json, red_test, verification_json, "
            "invariants, resource_note, state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, 'medium', ?, ?, ?, 'test_x', "
            "'[]', 'inv', 'note', ?, ?, ?)",
            (
                packet_id,
                issue_id,
                project_key,
                cell_id,
                session_id,
                model_tier,
                json.dumps(allowed_files or ["src/a.py"]),
                worktree or f"/tmp/lane-{packet_id}",
                json.dumps(depends_on or []),
                state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
        for dependency_id in depends_on or []:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'prerequisite', ?)",
                (
                    packet_node_id(dependency_id),
                    packet_node_id(packet_id),
                    project_key,
                    NOW.isoformat(),
                ),
            )


def seed_lease(
    database: Database,
    issue_id: str,
    *,
    project_key: str = PROJECT,
    state: str = "leased",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, "
            "remote, state, acquired_at, updated_at) "
            "VALUES (?, ?, ?, '/repo', '/repo/lane', 'feature/x', "
            "'origin', ?, ?, ?)",
            (
                f"lease-{issue_id}",
                project_key,
                issue_id,
                state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def seed_assignment(
    database: Database,
    assignment_id: str,
    *,
    issue_id: str,
    cell_id: str,
    session_id: str = "session-1",
    project_key: str = PROJECT,
    state: str = "published",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, instruction_id, queue_transition, "
            "state, created_at, updated_at) VALUES "
            "(?, 1, ?, ?, ?, ?, 'default', ?, 'dispatch', ?, ?, ?)",
            (
                assignment_id,
                project_key,
                issue_id,
                cell_id,
                session_id,
                f"instr-{assignment_id}",
                state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def seed_cell(
    database: Database,
    *,
    cell_id: str = "cell-1",
    project_key: str = PROJECT,
    session_id: str = "session-1",
    state: str = "active",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "session_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (cell_id, project_key, state, session_id, NOW.isoformat(), NOW.isoformat()),
        )


def seed_execution(
    database: Database,
    *,
    session_id: str,
    child_id: str,
    state: str = "started",
    tool_use_id: str | None = None,
    execution: int = 1,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, execution, "
            "state, started_at, completed_at, tool_use_id) VALUES "
            "(?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                child_id,
                execution,
                state,
                NOW.isoformat(),
                None,
                tool_use_id,
            ),
        )


def _projection_source(
    database: Database,
    *,
    project_keys: tuple[str, ...] = (PROJECT,),
    slot_limit: int = 6,
) -> DatabaseProjectionSource:
    return DatabaseProjectionSource(
        database,
        slot_limit=lambda _key: slot_limit,
        project_keys=lambda: project_keys,
        now=lambda: NOW,
    )


class RecordingObserver:
    """A P3 ``observe`` callback double: records exactly the redaction
    facts dict passed to it, never mutating anything durable."""

    def __init__(self, *, raise_on_call: bool = False) -> None:
        self.calls: list[dict[str, str]] = []
        self._raise_on_call = raise_on_call

    def __call__(self, details: dict[str, str]) -> None:
        self.calls.append(details)
        if self._raise_on_call:
            raise RuntimeError("observer boom")


def _projection_service(
    database: Database,
    *,
    project_keys: tuple[str, ...] = (PROJECT,),
    slot_limit: int = 6,
    max_projects: int = 8,
    max_events: int = 500,
    observe: RecordingObserver | None = None,
) -> ProjectionViewService:
    return ProjectionViewService(
        _projection_source(database, project_keys=project_keys, slot_limit=slot_limit),
        observe=observe,
        max_projects=max_projects,
        max_events=max_events,
    )


class TestProjectionSnapshotTasks:
    def test_roadmap_alias_bound_to_issue_collapses_into_one_task(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        alias_id = roadmap_node_id("phase-2")
        store.upsert_node(
            node_id=alias_id,
            project_key=PROJECT,
            title="Phase 2",
            issue_id="INFRA-1",
        )
        bind_node(
            database,
            node_id=alias_id,
            execution_node=issue_node_id("INFRA-1"),
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )

        snapshot = _projection_service(database).snapshot(None)
        tasks = snapshot.projects[0].tasks
        assert len(tasks) == 1
        task = tasks[0]
        assert task.task_id == issue_node_id("INFRA-1")
        assert set(task.aliases) == {issue_node_id("INFRA-1"), alias_id}
        # INFRA-567: the collapsed task shows the roadmap alias's real
        # title -- the one durable title a dashboard-admitted issue has --
        # not its own node id repeated as a fake title.
        assert task.title == "Phase 2"

    def test_issue_title_comes_from_its_linked_roadmap_node(
        self, database: Database
    ) -> None:
        """INFRA-567: ``work_nodes.title`` is populated for issue-bound
        roadmap nodes (628 such rows in the live db, e.g.
        ``roadmap:ao-353`` -> issue ``INFRA-353`` -> "Add, configure and
        archive projects from the dashboard"). ``task_linear_sync.py``
        links a roadmap node to the issue it becomes with a bare
        ``UPDATE work_nodes SET issue_id = ...`` (no ``bind_node`` call),
        so the title must reach the card from the ``issue_id`` link alone,
        with no execution binding required. The roadmap node's own id
        deliberately differs from both the issue id and the title, per
        the acceptance criteria's fixture shape."""
        seed_issue(database, "INFRA-353", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.upsert_node(
            node_id=roadmap_node_id("ao-353"),
            project_key=PROJECT,
            title="Add, configure and archive projects from the dashboard",
            issue_id="INFRA-353",
        )

        snapshot = _projection_service(database).snapshot(None)
        tasks = {task.task_id: task for task in snapshot.projects[0].tasks}
        task = tasks[issue_node_id("INFRA-353")]
        assert task.title == "Add, configure and archive projects from the dashboard"

    def test_issue_title_falls_back_to_its_id_when_unlinked(
        self, database: Database
    ) -> None:
        """An issue with no linked roadmap ``work_nodes`` row (never
        created from a dashboard-tracked task) has no durable title to
        show, so the card falls back to the issue id -- same behavior as
        before the INFRA-567 title correction."""
        seed_issue(database, "INFRA-9", state="queued")

        snapshot = _projection_service(database).snapshot(None)
        tasks = {task.task_id: task for task in snapshot.projects[0].tasks}
        task = tasks[issue_node_id("INFRA-9")]
        assert task.title == "INFRA-9"

    def test_parent_task_id_is_separate_from_prerequisites(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "dependency-packet",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/dep.py"],
        )
        seed_packet(
            database,
            "packet-a",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/a.py"],
            depends_on=["dependency-packet"],
        )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'parent', ?)",
                (
                    packet_node_id("packet-a"),
                    issue_node_id("INFRA-1"),
                    PROJECT,
                    NOW.isoformat(),
                ),
            )

        snapshot = _projection_service(database).snapshot(None)
        tasks_by_id = {task.task_id: task for task in snapshot.projects[0].tasks}
        task_a = tasks_by_id[packet_node_id("packet-a")]
        assert task_a.parent_task_id == issue_node_id("INFRA-1")
        assert task_a.prerequisites == (packet_node_id("dependency-packet"),)

    def test_dependency_blocked_node_reports_verbatim_reason(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        roadmap_id = roadmap_node_id("phase-2")
        store.upsert_node(node_id=roadmap_id, project_key=PROJECT, title="Phase 2")
        store.upsert_edge(
            from_node=issue_node_id("INFRA-1"), to_node=roadmap_id, project_key=PROJECT
        )

        snapshot = _projection_service(database).snapshot(None)
        tasks_by_id = {task.task_id: task for task in snapshot.projects[0].tasks}
        task = tasks_by_id[roadmap_id]
        assert task.dependency_ready is False
        assert task.dispatch_eligible is False
        assert task.readiness_reason == "waiting on issue:INFRA-1"

    def test_dependency_ready_node_parked_by_claim_conflict(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="queued")
        seed_lease(database, "INFRA-1")

        snapshot = _projection_service(database).snapshot(None)
        task = snapshot.projects[0].tasks[0]
        assert task.task_id == issue_node_id("INFRA-1")
        assert task.dependency_ready is True
        assert task.dispatch_eligible is False
        assert task.readiness_reason == "already leased"

    def test_dependency_ready_node_parked_by_pause_reports_blocked(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="paused")

        snapshot = _projection_service(database).snapshot(None)
        task = snapshot.projects[0].tasks[0]
        assert task.dependency_ready is True
        assert task.dispatch_eligible is False
        assert task.readiness_reason == "blocked"

    def test_dependency_ready_node_parked_by_missing_binding(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="in_development")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        roadmap_id = roadmap_node_id("phase-2")
        store.upsert_node(node_id=roadmap_id, project_key=PROJECT, title="Phase 2")
        store.upsert_edge(
            from_node=issue_node_id("INFRA-1"), to_node=roadmap_id, project_key=PROJECT
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state = 'done' WHERE issue_id = 'INFRA-1'"
            )

        snapshot = _projection_service(database).snapshot(None)
        tasks_by_id = {task.task_id: task for task in snapshot.projects[0].tasks}
        task = tasks_by_id[roadmap_id]
        assert task.dependency_ready is True
        assert task.dispatch_eligible is False
        assert task.readiness_reason == "missing execution binding"

    def test_dispatch_eligible_true_for_runnable_node(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="queued")

        snapshot = _projection_service(database).snapshot(None)
        task = snapshot.projects[0].tasks[0]
        assert task.dispatch_eligible is True
        assert task.readiness_reason is None


class TestProjectionWorkers:
    def test_two_live_executions_report_worker_count_and_session_detail(
        self, database: Database
    ) -> None:
        seed_cell(database)
        seed_execution(database, session_id="session-1", child_id="child-a")
        seed_execution(database, session_id="session-1", child_id="child-b")

        snapshot = _projection_service(database).snapshot(None)
        project = snapshot.projects[0]
        assert project.worker_count == 2
        assert len(project.workers) == 1
        worker = project.workers[0]
        assert worker.session_id == "session-1"
        assert worker.cell_id == "cell-1"
        assert worker.live_executions == 2
        assert worker.workers == 2

    def test_no_cell_reports_zero_workers_and_no_unavailable(
        self, database: Database
    ) -> None:
        snapshot = _projection_service(database).snapshot(None)
        project = snapshot.projects[0]
        assert project.worker_count == 0
        assert project.workers == ()
        assert project.unavailable == ()


class TestProjectionRevisionAndBounds:
    def test_revision_tracks_max_event_sequence_across_writes(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="queued")
        events = EventStore(database)
        with database.transaction() as connection:
            first = events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={"issue_id": "INFRA-1"},
                ),
            )

        before = _projection_service(database).snapshot(None)
        assert before.revision == first.sequence

        with database.transaction() as connection:
            second = events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={"issue_id": "INFRA-1"},
                ),
            )

        after = _projection_service(database).snapshot(None)
        assert after.revision == second.sequence
        assert after.revision > before.revision

    def test_two_reads_with_no_writes_between_are_identical(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="queued")
        service = _projection_service(database)
        first = service.snapshot(None)
        second = service.snapshot(None)
        assert first.model_dump() == second.model_dump()

    def test_more_projects_than_max_marks_truncated(self, database: Database) -> None:
        seed_issue(database, "A-1", state="queued", project_key="proj-a")
        seed_issue(database, "B-1", state="queued", project_key="proj-b")
        seed_issue(database, "C-1", state="queued", project_key="proj-c")
        service = _projection_service(
            database,
            project_keys=("proj-a", "proj-b", "proj-c"),
            max_projects=2,
        )

        snapshot = service.snapshot(None)
        assert snapshot.truncated is True
        assert len(snapshot.projects) == 2

    def test_unknown_project_key_reports_unavailable(
        self, database: Database
    ) -> None:
        service = _projection_service(database, project_keys=(PROJECT,))
        snapshot = service.snapshot(["missing-project"])
        assert len(snapshot.projects) == 1
        project = snapshot.projects[0]
        assert project.project_key == "missing-project"
        assert project.unavailable == ("unknown_project",)
        assert project.tasks == ()

    def test_graph_build_error_reports_unavailable_other_projects_intact(
        self, database: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seed_issue(database, "A-1", state="queued", project_key="proj-a")
        seed_issue(database, "B-1", state="queued", project_key="proj-b")

        real_graph_snapshot = remote_views.graph_snapshot

        def failing(database_arg, project_key, **kwargs):
            if project_key == "proj-a":
                raise RuntimeError("boom")
            return real_graph_snapshot(database_arg, project_key, **kwargs)

        monkeypatch.setattr(remote_views, "graph_snapshot", failing)

        service = _projection_service(database, project_keys=("proj-a", "proj-b"))
        snapshot = service.snapshot(None)
        projects = {project.project_key: project for project in snapshot.projects}
        assert projects["proj-a"].unavailable == ("graph_error:RuntimeError",)
        assert projects["proj-a"].tasks == ()
        assert projects["proj-b"].unavailable == ()
        assert len(projects["proj-b"].tasks) == 1


def _queue_service(database: Database) -> QueueService:
    return QueueService(
        database=database,
        events=EventStore(database),
        registered_projects={PROJECT},
        now=lambda: NOW,
    )


class TestProjectionChanges:
    def test_cursor_at_revision_returns_zero_events_not_expired(
        self, database: Database
    ) -> None:
        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={},
                ),
            )

        service = _projection_service(database)
        # A real, production-issued v2 cursor (P1 correction c826b827
        # (c)): caught all the way up from genesis, so ``next_cursor``
        # is self-bound as its own issuing head.
        caught_up = service.changes("0:")
        assert caught_up.snapshot_required is False
        cursor = caught_up.next_cursor

        result = service.changes(cursor)
        assert result.expired is False
        assert result.snapshot_required is False
        assert result.event_count == 0
        assert result.changed_project_keys == ()
        assert result.changed_task_ids == ()
        assert result.cursor == cursor
        assert result.next_cursor == cursor

    def test_empty_journal_cursor_is_the_beginning(self, database: Database) -> None:
        result = _projection_service(database).changes("0:")
        assert result.expired is False
        assert result.snapshot_required is False
        assert result.event_count == 0
        assert result.next_cursor == "0:"

    def test_event_naming_project_and_issue_changes_keys(
        self, database: Database
    ) -> None:
        events = EventStore(database)
        with database.transaction() as connection:
            record = events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={"project_key": PROJECT, "issue_id": "INFRA-1"},
                ),
            )

        result = _projection_service(database).changes("0:")
        assert result.expired is False
        assert result.changed_project_keys == (PROJECT,)
        assert result.changed_task_ids == (issue_node_id("INFRA-1"),)
        assert result.event_count == 1
        # v6: opaque base64url(JSON) of FIXED-SIZE content digests, not
        # raw event ids, self-bound as its own issuing head, fully
        # caught up -- decode it to check the fields rather than assume
        # any particular literal string shape.
        parsed = remote_views._decode_cursor(result.next_cursor)
        assert parsed is not None
        (
            sequence,
            anchor_digest,
            head_sequence,
            head_digest,
            journal_id,
            instance_binding,
            expiry,
            signature,
        ) = parsed
        assert sequence == record.sequence
        assert head_sequence == record.sequence
        assert anchor_digest == head_digest
        assert len(anchor_digest) == 64
        assert len(journal_id) == 32
        assert len(instance_binding) == 32
        # Token v10 (correction 56b3ed15): a signed, explicit-lifetime
        # cursor -- both fields are always present on a real token.
        assert expiry > 0
        assert len(signature) == 43

    def test_malformed_cursor_is_expired_and_requires_snapshot(
        self, database: Database
    ) -> None:
        result = _projection_service(database).changes("not-a-cursor")
        assert result.expired is True
        assert result.snapshot_required is True
        assert result.event_count == 0

    def test_cursor_naming_a_sequence_beyond_the_journal_is_expired(
        self, database: Database
    ) -> None:
        events = EventStore(database)
        with database.transaction() as connection:
            record = events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={},
                ),
            )

        result = _projection_service(database).changes(
            f"{record.sequence + 100}:{record.event_id}"
        )
        assert result.expired is True
        assert result.snapshot_required is True
        assert result.event_count == 0

    def test_cursor_from_a_foreign_journal_with_equal_sequence_is_expired(
        self, database: Database, tmp_path: Path
    ) -> None:
        events = EventStore(database)
        with database.transaction() as connection:
            record = events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={},
                ),
            )

        foreign = Database.open(tmp_path / "foreign.db")
        try:
            foreign_events = EventStore(foreign)
            with foreign.transaction() as connection:
                foreign_record = foreign_events.append(
                    connection,
                    EventInput(
                        event_type="issue.admitted",
                        aggregate_type="issue",
                        aggregate_id="OTHER-1",
                        payload={},
                    ),
                )
            assert foreign_record.sequence == record.sequence
            assert foreign_record.event_id != record.event_id

            # The exact same integer sequence, but naming the WRONG
            # journal's event id.
            result = _projection_service(database).changes(
                f"{record.sequence}:{foreign_record.event_id}"
            )
        finally:
            foreign.close()

        assert result.expired is True
        assert result.snapshot_required is True

    def test_pruned_or_rewound_anchor_is_expired(self, database: Database) -> None:
        events = EventStore(database)
        with database.transaction() as connection:
            record = events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={},
                ),
            )
        # A real, production-issued v2 cursor -- self-bound as its own
        # issuing head, since this read is fully caught up.
        cursor = _projection_service(database).changes("0:").next_cursor

        # A restore/rewind/compaction rewrote the durable row at this
        # exact sequence -- its ``event_id`` no longer matches.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE events SET event_id = 'replaced-event-id' "
                "WHERE sequence = ?",
                (record.sequence,),
            )

        result = _projection_service(database).changes(cursor)
        assert result.expired is True
        assert result.snapshot_required is True

    def test_old_v1_two_part_token_is_refused_as_malformed(
        self, database: Database
    ) -> None:
        # P1 correction c826b827 (c): a token minted before head binding
        # existed carries no head to re-prove -- it is never guessed at
        # or silently upgraded, even when its anchor half would
        # otherwise still be a real, live row.
        events = EventStore(database)
        with database.transaction() as connection:
            record = events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={},
                ),
            )

        old_style_cursor = f"{record.sequence}:{record.event_id}"
        result = _projection_service(database).changes(old_style_cursor)
        assert result.expired is True
        assert result.snapshot_required is True
        assert result.event_count == 0

    def test_restored_older_backup_whose_head_row_differs_is_refused(
        self, database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Correction 73280303 -- the exact Merger repro: a
        # cloned/restored journal shares ONE row (the anchor, byte for
        # byte -- same sequence, same FULL content) with the true
        # journal, but has already diverged by the time either issues a
        # token bound to a LATER head. The anchor-only proof would have
        # accepted either token on either journal; the head digest
        # refuses it, because the head rows' content differs.
        #
        # The token's ``i`` binding (:func:`_token_binding`) is forced
        # to the SAME constant for both databases (correction 26da4f3 /
        # f73d2036 -- two SEPARATE files/witnesses/open-file identities
        # would otherwise ALSO differ there) so this test isolates the
        # CONTENT proof (anchor+head digests) on its own, exactly as a
        # real clone that has not yet diverged would share one;
        # :func:`test_different_journal_identity_refuses_even_with_
        # byte_identical_content` proves the journal-identity case, and
        # :func:`test_byte_copy_then_divergent_suffix_refuses_the_copy_
        # not_the_original` proves the REAL (unforced) incarnation
        # behavior end to end.
        monkeypatch.setattr(
            remote_views,
            "_token_binding",
            lambda *, journal_id, open_file_identity, witness_incarnation: "1" * 32,
        )
        database_b = Database.open(tmp_path / "journal-b.db")
        try:
            # The SAME journal identity in both -- this test isolates
            # the CONTENT proof (anchor+head digests) on its own,
            # exactly as a real clone that has not yet diverged would
            # share one; :func:`test_different_journal_identity_refuses_
            # even_with_byte_identical_content` proves the converse.
            shared_journal_id = seed_journal_identity(database)
            seed_journal_identity(database_b, journal_id=shared_journal_id)
            # Also share the SAME signing key (correction 56b3ed15,
            # DESIGN B) -- otherwise a cross-database replay would be
            # refused by signature mismatch alone, confounding the
            # CONTENT proof (anchor+head digests) this test isolates,
            # exactly like ``_token_binding`` is forced constant above
            # for the same reason.
            with database.read_snapshot() as snap:
                shared_signing_key = remote_views._journal_signing_key(snap)
            with database_b.transaction() as connection:
                connection.execute(
                    "UPDATE journal_identity SET signing_key = ? "
                    "WHERE journal_id = ?",
                    (shared_signing_key, shared_journal_id),
                )
            shared_row_sql = (
                "INSERT INTO events(sequence, event_id, occurred_at, "
                "event_type, aggregate_type, aggregate_id, actor, "
                "payload_json) VALUES (1, 'shared-anchor', ?, "
                "'issue.admitted', 'issue', 'INFRA-1', 'test', '{}')"
            )
            for target in (database, database_b):
                with target.transaction() as connection:
                    connection.execute(shared_row_sql, (NOW.isoformat(),))

            # Divergent heads: each journal's own row 2 has its own,
            # DIFFERENT content -- the clone/restore point (row 1) is
            # identical, everything after it is not.
            with database.transaction() as connection:
                connection.execute(
                    "INSERT INTO events(sequence, event_id, occurred_at, "
                    "event_type, aggregate_type, aggregate_id, actor, "
                    "payload_json) VALUES (2, 'a-head', ?, 'issue.admitted', "
                    "'issue', 'INFRA-2', 'test', '{}')",
                    (NOW.isoformat(),),
                )
            with database_b.transaction() as connection:
                connection.execute(
                    "INSERT INTO events(sequence, event_id, occurred_at, "
                    "event_type, aggregate_type, aggregate_id, actor, "
                    "payload_json) VALUES (2, 'b-head', ?, 'issue.admitted', "
                    "'issue', 'INFRA-2', 'test', '{}')",
                    (NOW.isoformat(),),
                )

            with database.read_snapshot() as snap:
                anchor_digest = remote_views._digest_at_sequence(snap, 1)
                a_head_digest = remote_views._digest_at_sequence(snap, 2)
                a_journal_id = remote_views._journal_identity(snap)
            with database_b.read_snapshot() as snap_b:
                b_head_digest = remote_views._digest_at_sequence(snap_b, 2)
                b_journal_id = remote_views._journal_identity(snap_b)
                signing_key_b = remote_views._journal_signing_key(snap_b)
            with database.read_snapshot() as snap:
                signing_key_a = remote_views._journal_signing_key(snap)
            assert a_journal_id == b_journal_id == shared_journal_id

            # Each token is signed with ITS OWN journal's signing key
            # (correction 56b3ed15, DESIGN B) -- a legitimate token,
            # from either database's own point of view.
            token_from_a = remote_views._encode_cursor(
                1,
                anchor_digest,
                2,
                a_head_digest,
                a_journal_id,
                "1" * 32,
                signing_key=signing_key_a,
                issued_at=NOW,
            )
            token_from_b = remote_views._encode_cursor(
                1,
                anchor_digest,
                2,
                b_head_digest,
                b_journal_id,
                "1" * 32,
                signing_key=signing_key_b,
                issued_at=NOW,
            )

            result_b_sees_a = _projection_service(database_b).changes(token_from_a)
            result_a_sees_b = _projection_service(database).changes(token_from_b)

            assert result_b_sees_a.expired is True
            assert result_b_sees_a.snapshot_required is True
            assert result_a_sees_b.expired is True
            assert result_a_sees_b.snapshot_required is True

            # Each journal still accepts its OWN token, on itself.
            assert (
                _projection_service(database).changes(token_from_a).expired is False
            )
            assert (
                _projection_service(database_b).changes(token_from_b).expired is False
            )
        finally:
            database_b.close()

    def test_different_journal_identity_refuses_even_with_byte_identical_content(
        self, database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Root directive on correction 73280303: the mandatory per-
        # journal identity must refuse a token whose durable identity
        # differs even when the anchor AND head content are
        # byte-identical -- an adversarial coincidence, or two
        # independent journals that happen to agree at exactly those
        # two rows, that content digests ALONE could never catch (two
        # journals genuinely identical through a shared row are, by
        # definition, indistinguishable there by content). This is
        # exactly what distinguishes the durable identity from the
        # content digests: it catches what they structurally cannot.
        #
        # The token's ``i`` binding forced to the SAME constant so this
        # isolates the ``journal_id`` check alone (two separate files
        # would otherwise ALSO differ by incarnation/open-file identity
        # -- correction 26da4f3 / f73d2036).
        monkeypatch.setattr(
            remote_views,
            "_token_binding",
            lambda *, journal_id, open_file_identity, witness_incarnation: "1" * 32,
        )
        database_b = Database.open(tmp_path / "journal-b.db")
        try:
            # Deliberately DIFFERENT identities -- nothing shared: the
            # migration itself mints an independent random UUID per
            # database, so two separately-opened files already differ
            # with no seeding needed here.
            shared_row_sql = (
                "INSERT INTO events(sequence, event_id, occurred_at, "
                "event_type, aggregate_type, aggregate_id, actor, "
                "payload_json) VALUES (1, 'shared-anchor', ?, "
                "'issue.admitted', 'issue', 'INFRA-1', 'test', '{}')"
            )
            for target in (database, database_b):
                with target.transaction() as connection:
                    connection.execute(shared_row_sql, (NOW.isoformat(),))

            with database.read_snapshot() as snap:
                anchor_digest = remote_views._digest_at_sequence(snap, 1)
                journal_id = remote_views._journal_identity(snap)
                signing_key = remote_views._journal_signing_key(snap)

            # A token honestly bound to journal A's own identity...
            token = remote_views._encode_cursor(
                1,
                anchor_digest,
                1,
                anchor_digest,
                journal_id,
                "1" * 32,
                signing_key=signing_key,
                issued_at=NOW,
            )

            # ... is accepted on A (anchor/head content AND identity
            # all genuinely match)...
            assert _projection_service(database).changes(token).expired is False
            # ...but refused on B, even though B's own row 1 has the
            # EXACT SAME content digest -- only the identity differs.
            result_on_b = _projection_service(database_b).changes(token)
            assert result_on_b.expired is True
            assert result_on_b.snapshot_required is True
        finally:
            database_b.close()

    def test_in_place_restore_that_changes_payload_behind_the_same_event_id_is_refused(
        self, database: Database
    ) -> None:
        # Correction 73280303 finding 1/2's exact repro: an in-place
        # restore replaces the durable database bytes behind the SAME
        # path (and can even leave a row's own ``event_id`` unchanged)
        # while the durable CONTENT behind it differs. A raw-event-id
        # compare (the prior token version) could not catch this; the
        # v4 anchor/head proof is a digest over the row's FULL content
        # (including ``payload_json``), so it is caught directly, with
        # no dependency on OS file identity at all.
        events = EventStore(database)
        with database.transaction() as connection:
            record = events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={"project_key": PROJECT, "issue_id": "INFRA-1"},
                ),
            )
        cursor = _projection_service(database).changes("0:").next_cursor

        # The "restore": the row at this EXACT sequence and event_id
        # now carries DIFFERENT durable content.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE events SET payload_json = ? WHERE sequence = ?",
                (
                    json.dumps({"project_key": "other-project", "issue_id": "OTHER-1"}),
                    record.sequence,
                ),
            )

        result = _projection_service(database).changes(cursor)
        assert result.expired is True
        assert result.snapshot_required is True

    def test_hard_linked_clone_is_refused_by_instance_binding(
        self, database: Database, tmp_path: Path
    ) -> None:
        # Correction 77c17d9c finding 1: a hard link is a SECOND,
        # DIFFERENT path to the SAME inode/bytes -- ``journal_id`` (an
        # ordinary row) is inherited verbatim, so content alone (v5's
        # own design) accepted it, EVEN WHILE genuinely identical -- a
        # real cross-instance leak the Merger reproduced. The instance
        # WITNESS (:func:`_resolve_incarnation`, correction 26da4f3)
        # closes this: NO witness sidecar file travels with a hard
        # link (it lives at the ORIGINAL's own path, suffixed) -- the
        # hard-linked path has no witness of its own at all, so its
        # very first read mints a FRESH incarnation there, refused
        # against the original's token OUTRIGHT, before any content
        # comparison, even though every byte is still identical.
        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={},
                ),
            )
        # Force everything durable onto the main file (WAL mode keeps
        # recent commits in a ``-wal`` sidecar) so hard-linking the main
        # file alone is a complete, faithful clone.
        database.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        cursor = _projection_service(database).changes("0:").next_cursor

        hardlink_path = tmp_path / "hardlink.db"
        os.link(database.path, hardlink_path)
        hardlinked = Database.open(hardlink_path)
        try:
            result_on_hardlink = _projection_service(hardlinked).changes(cursor)
            result_on_original = _projection_service(database).changes(cursor)
        finally:
            hardlinked.close()

        assert result_on_hardlink.expired is True
        assert result_on_hardlink.snapshot_required is True
        assert result_on_original.expired is False

    def test_same_instance_close_and_reopen_is_accepted(
        self, tmp_path: Path
    ) -> None:
        # The converse of the hard-link/copy refusal: the SAME path,
        # closed and reopened (an ordinary process restart), reproduces
        # the IDENTICAL instance binding and is accepted.
        database_path = tmp_path / "state.db"
        database = Database.open(database_path)
        try:
            events = EventStore(database)
            with database.transaction() as connection:
                events.append(
                    connection,
                    EventInput(
                        event_type="issue.admitted",
                        aggregate_type="issue",
                        aggregate_id="INFRA-1",
                        payload={},
                    ),
                )
            cursor = _projection_service(database).changes("0:").next_cursor
        finally:
            database.close()

        reopened = Database.open(database_path)
        try:
            result = _projection_service(reopened).changes(cursor)
        finally:
            reopened.close()

        assert result.expired is False
        assert result.snapshot_required is False

    def test_byte_copy_then_divergent_suffix_refuses_the_copy_not_the_original(
        self, database: Database, tmp_path: Path
    ) -> None:
        # Correction 77c17d9c's exact Merger repro (finding 1): issue a
        # cursor, byte-copy the database IMMEDIATELY (before any
        # divergence -- the copy shares ``journal_id`` verbatim, an
        # ordinary row), append A-ONLY to the original and B-ONLY to
        # the copy, then replay the ORIGINAL's own cursor on BOTH. Under
        # v5 (content + journal_id alone), both retained the same
        # ``journal_id`` and both accepted -- one honestly reporting
        # project A, the other WRONGLY reporting project B for the
        # IDENTICAL cursor: a real cross-instance leak. The instance
        # binding refuses the copy outright, regardless of content.
        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-0",
                    payload={},
                ),
            )
        database.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        cursor = _projection_service(database).changes("0:").next_cursor

        copy_path = tmp_path / "copy.db"
        shutil.copyfile(database.path, copy_path)
        copy = Database.open(copy_path)
        try:
            with database.transaction() as connection:
                events.append(
                    connection,
                    EventInput(
                        event_type="issue.admitted",
                        aggregate_type="issue",
                        aggregate_id="INFRA-A",
                        payload={"project_key": "project-a", "issue_id": "INFRA-A"},
                    ),
                )
            copy_events = EventStore(copy)
            with copy.transaction() as connection:
                copy_events.append(
                    connection,
                    EventInput(
                        event_type="issue.admitted",
                        aggregate_type="issue",
                        aggregate_id="INFRA-B",
                        payload={"project_key": "project-b", "issue_id": "INFRA-B"},
                    ),
                )

            result_on_original = _projection_service(database).changes(cursor)
            result_on_copy = _projection_service(copy).changes(cursor)
        finally:
            copy.close()

        assert result_on_original.expired is False
        assert result_on_original.changed_project_keys == ("project-a",)

        assert result_on_copy.expired is True
        assert result_on_copy.snapshot_required is True
        assert result_on_copy.changed_project_keys == ()

    def test_anchor_deleted_without_prune_receipt_is_refused(
        self, database: Database
    ) -> None:
        # Correction f7c7820d finding 2: v6's ``sqlite_sequence``
        # inference wrongly ACCEPTED any absent row at or below the
        # AUTOINCREMENT high-water mark, with no distinction between "a
        # proven, legitimate prune" and "an arbitrary DELETE" -- the
        # Merger's exact production repro (issue a cursor at sequence
        # 1, DELETE that event with NO prune proof, replay). v7/v8
        # require the sequence to be a MEMBER of ``journal_prune_set``'s
        # own ``ranges`` (:func:`_prune_receipted`) before an absent row
        # is ever forgiven; with no membership recorded here, this now
        # refuses.
        events = EventStore(database)
        with database.transaction() as connection:
            anchor = events.append(
                connection,
                EventInput(
                    event_type="channel.closed",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={},
                ),
            )
        cursor = _projection_service(database).changes("0:").next_cursor

        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-2",
                    payload={"project_key": "project-a", "issue_id": "INFRA-2"},
                ),
            )
        # An arbitrary DELETE -- the real pruner's shape (sparse, by
        # type/age), but with NO ``journal_prune_set`` membership
        # recorded alongside it, unlike ``ChannelRetention.sweep`` would.
        with database.transaction() as connection:
            connection.execute(
                "DELETE FROM events WHERE sequence = ?", (anchor.sequence,)
            )

        result = _projection_service(database).changes(cursor)

        assert result.expired is True
        assert result.snapshot_required is True

    def test_suffix_rewind_deleting_the_token_head_is_refused(
        self, database: Database
    ) -> None:
        # Correction f7c7820d finding 2: deleting rows AT OR BEYOND the
        # token's own issuing head (never receipted -- retention only
        # ever receipts rows IT deletes, and never anything but settled
        # ``channel.closed`` rows) must refuse, never be mistaken for a
        # legitimate prune of an already-consumed row BELOW the head.
        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={},
                ),
            )
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-2",
                    payload={},
                ),
            )
        cursor = _projection_service(database).changes("0:").next_cursor

        with database.transaction() as connection:
            connection.execute("DELETE FROM events WHERE sequence >= 2")

        result = _projection_service(database).changes(cursor)

        assert result.expired is True
        assert result.snapshot_required is True

    def test_retention_driven_prune_resumes_exactly_once(
        self, database: Database
    ) -> None:
        # Correction f7c7820d finding 2, the positive case, updated by
        # correction f73d2036 DESIGN 3: a REAL ``ChannelRetention.sweep``
        # call prunes a consumed ``channel.closed`` anchor row and, in
        # the SAME transaction, folds it into the durable
        # ``journal_prune_set`` membership that makes the very next
        # replay of that cursor resume exactly once -- never expired,
        # never re-delivering anything.
        from hermes_orchestrator.channel_retention import ChannelRetention

        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="channel.closed",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={},
                    occurred_at="2000-01-01T00:00:00+00:00",
                ),
            )
        cursor = _projection_service(database).changes("0:").next_cursor

        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-2",
                    payload={"project_key": "project-a", "issue_id": "INFRA-2"},
                ),
            )

        retention = ChannelRetention(database, events=events, now=lambda: NOW)
        report = retention.sweep(retention_hours=1, batch=100)
        assert report.closed_events_deleted == 1

        result = _projection_service(database).changes(cursor)
        assert result.expired is False
        assert result.snapshot_required is False
        assert result.changed_project_keys == ("project-a",)

        # Exactly once: replaying the SAME cursor again is still valid
        # and still reports nothing new-and-duplicated.
        result_again = _projection_service(database).changes(cursor)
        assert result_again.expired is False
        assert result_again.changed_project_keys == ("project-a",)

    def test_cursor_anchored_on_pruned_row_survives_many_sweeps_within_lifetime(
        self, database: Database
    ) -> None:
        # Correction 56b3ed15, DESIGN B (reviewing f73d2036 DESIGN 3's
        # own "NEVER expires by age" guarantee, the exact unsupported
        # assumption an UNSIGNED, membership-only ``journal_prune_set``
        # exploited -- after a legitimate prune, ANY caller could
        # substitute an arbitrary anchor/head digest into an otherwise-
        # valid-looking token and have it accepted, forever). DESIGN B
        # bounds proof storage by the SAME shared
        # ``CURSOR_LIFETIME_SECONDS`` both the token's own SIGNED expiry
        # and the proof's own retirement use, so this proves the
        # surviving POSITIVE case within that shared contract: a cursor
        # ANCHORED on an old, since-pruned ``channel.closed`` row, whose
        # ISSUING HEAD is a RETAINED row, stays valid across MANY
        # further sweeps run over several days, arbitrarily far apart,
        # as long as the total elapsed time -- read time included, one
        # single HONEST, advancing clock, never two independently
        # frozen/advancing ones -- stays within the lifetime. A single
        # shared mutable clock drives BOTH the projection reads and the
        # retention sweeps, exactly like production's one real
        # ``datetime.now()``.
        from hermes_orchestrator.channel_retention import ChannelRetention

        clock = {"now": NOW + timedelta(microseconds=100_000)}

        def _service() -> ProjectionViewService:
            source = DatabaseProjectionSource(
                database,
                slot_limit=lambda _key: 6,
                project_keys=lambda: (PROJECT,),
                now=lambda: clock["now"],
            )
            return ProjectionViewService(source, max_projects=8, max_events=500)

        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="channel.closed",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={},
                    occurred_at="2000-01-01T00:00:00+00:00",
                ),
            )
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-2",
                    payload={"project_key": PROJECT, "issue_id": "INFRA-2"},
                ),
            )

        # ``limit=1`` truncates the very first read at the anchor
        # (sequence 1, the ``channel.closed`` row that will be pruned),
        # while ``next_cursor``'s HEAD binds to THIS call's own issuing
        # head -- sequence 2, the RETAINED ``issue.admitted`` row --
        # exactly the "anchored on a pruned row, headed by a retained
        # row" shape this design must prove.
        first_page = _service().changes("0:", limit=1)
        assert first_page.truncated is True
        cursor = first_page.next_cursor

        retention = ChannelRetention(database, events=events, now=lambda: clock["now"])

        # Sweep 1: prunes the anchor row itself.
        report_1 = retention.sweep(retention_hours=1, batch=100)
        assert report_1.closed_events_deleted == 1

        # Several further sweeps, days apart, each pruning MORE,
        # UNRELATED ``channel.closed`` churn (compaction continues) --
        # all still comfortably WITHIN the shared 7-day lifetime, so
        # none of this may ever touch the anchor's own still-current
        # proof.
        for index, delta_days in enumerate((1, 2, 3, 4)):
            clock["now"] = NOW + timedelta(days=delta_days)
            with database.transaction() as connection:
                events.append(
                    connection,
                    EventInput(
                        event_type="channel.closed",
                        aggregate_type="issue",
                        aggregate_id=f"churn-{index}",
                        payload={},
                        occurred_at="2000-01-01T00:00:00+00:00",
                    ),
                )
            report = retention.sweep(retention_hours=1, batch=100)
            assert report.closed_events_deleted == 1

        # The cursor anchored on the pruned row 1, headed by the
        # RETAINED row 2, is STILL valid after all of that -- the read
        # uses the SAME shared, honestly-advanced clock the sweeps did.
        result = _service().changes(cursor)
        assert result.expired is False
        assert result.snapshot_required is False
        # It resumes EXACTLY ONCE: everything after sequence 1 (the
        # retained project-a row, plus the churn/audit noise) is
        # reported, nothing from before it is re-delivered.
        assert PROJECT in result.changed_project_keys
        assert result.event_count >= 1

        # Replaying the SAME cursor again is still valid and does not
        # re-report anything.
        result_again = _service().changes(cursor)
        assert result_again.expired is False

        # PAST the shared lifetime by a fractional second: the cursor's
        # OWN signed expiry now
        # refuses it -- BEFORE any row/proof check is even attempted --
        # exactly the guarantee DESIGN B replaces unbounded persistence
        # with: no PROTOCOL-VALID cursor ever loses its proof, because
        # retirement can never outrun the cursor's own expiry (same
        # shared constant on both sides).
        clock["now"] = NOW + timedelta(
            seconds=CURSOR_LIFETIME_SECONDS, microseconds=500_000
        )
        expired_result = _service().changes(cursor)
        assert expired_result.expired is True
        assert expired_result.snapshot_required is True

        # A quiet sweep still retires the now-unreferencable anchor proof.
        assert retention.sweep(retention_hours=1, batch=100).closed_events_deleted == 0
        assert database.scalar(
            "SELECT count(*) FROM journal_prune_proofs WHERE sequence = 1"
        ) == 0

    def test_forged_sequence_beyond_current_revision_is_refused(
        self, database: Database
    ) -> None:
        # A sequence this journal's current ``max(sequence)`` has never
        # reached -- refused outright by the explicit
        # ``head_within_journal`` fail-closed check, before any receipt
        # lookup is even attempted (correction f7c7820d).
        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={},
                ),
            )
        with database.read_snapshot() as snap:
            journal_id = remote_views._journal_identity(snap)
            signing_key = remote_views._journal_signing_key(snap)
            revision = int(
                snap.scalar("SELECT coalesce(max(sequence), 0) FROM events") or 0
            )
            head_digest = remote_views._digest_at_sequence(snap, revision)
            incarnation = remote_views._resolve_incarnation(
                snap,
                database,
                journal_id=journal_id,
                revision=revision,
                head_digest=head_digest,
            )

        forged_sequence = revision + 1000
        # Signed with the journal's OWN real key -- a validly signed
        # token whose CONTENT is forged, isolating the
        # ``head_within_journal`` fail-closed check from signature
        # verification (a forged/unsigned token is covered separately
        # by the DESIGN B signature tests).
        forged_cursor = remote_views._encode_cursor(
            forged_sequence,
            "a" * 64,
            forged_sequence,
            "a" * 64,
            journal_id,
            incarnation,
            signing_key=signing_key,
            issued_at=NOW,
        )

        result = _projection_service(database).changes(forged_cursor)

        assert result.expired is True
        assert result.snapshot_required is True

    def test_os_replace_restored_copy_is_refused_by_incarnation_binding(
        self, database: Database, tmp_path: Path
    ) -> None:
        # Correction f7c7820d finding 1, the Merger's exact production
        # repro: issue a cursor at row 1, copy the database, append
        # project-a to the original and project-b to the copy, close/
        # checkpoint both, ``os.replace`` the copy OVER the original's
        # own path (the atomic rename every real restore/deploy tool
        # uses), reopen at the original path, replay the original
        # cursor. v7's stat-based incarnation caught this via
        # ``st_dev``/``st_ino``: the rename swaps in the copy's OWN
        # inode. v8's witness (correction 26da4f3) catches it a
        # different way, entirely by CONTENT: the ORIGINAL connection's
        # own intervening ``changes()`` call (an ordinary poll, exactly
        # what a live server does continuously) advances its witness to
        # remember row 2 = project-a's digest; the restored (replaced)
        # file's own row 2 is project-b's -- a different digest at the
        # SAME witnessed sequence -- so the reopened connection's very
        # first read finds its witness contradicted and mints a NEW
        # incarnation, orphaning the original cursor.
        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-0",
                    payload={},
                ),
            )
        database.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        cursor = _projection_service(database).changes("0:").next_cursor

        original_path = database.path
        copy_path = tmp_path / "copy.db"
        shutil.copyfile(original_path, copy_path)
        copy = Database.open(copy_path)

        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-A",
                    payload={"project_key": "project-a", "issue_id": "INFRA-A"},
                ),
            )
        copy_events = EventStore(copy)
        with copy.transaction() as connection:
            copy_events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-B",
                    payload={"project_key": "project-b", "issue_id": "INFRA-B"},
                ),
            )

        # The live original observes its OWN row 2 (project-a) BEFORE
        # anything gets replaced -- an ordinary poll -- so its witness
        # remembers exactly what this instance actually read.
        _projection_service(database).changes(cursor)

        database.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        copy.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        database.close()
        copy.close()

        os.replace(copy_path, original_path)

        reopened = Database.open(original_path)
        try:
            result = _projection_service(reopened).changes(cursor)
        finally:
            reopened.close()

        assert result.expired is True
        assert result.snapshot_required is True
        assert result.changed_project_keys == ()

    def test_shutil_copyfile_same_inode_overwrite_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        # Correction 26da4f3 finding 1, the Merger's exact repro: v7's
        # stat-based incarnation binding (``realpath`` + ``st_dev`` +
        # ``st_ino`` + ``st_birthtime_ns``) explicitly left a SAME-INODE
        # overwrite unsupported -- ``shutil.copyfile(copy, original)``
        # writes new bytes INTO the existing destination file, changing
        # NO path, device, inode, or birthtime at all, so v7 wrongly
        # accepted the old cursor. v8's witness is entirely CONTENT-based
        # (never a stat): the live original observes its own row 2
        # (project-a) via an ordinary poll BEFORE the overwrite: the
        # witness remembers that digest at that sequence. The overwrite
        # replaces the file's bytes with the copy's (project-b at the
        # SAME sequence) -- a reopened connection's very first read finds
        # its witness's recorded digest contradicted and mints a NEW
        # incarnation, refusing the old cursor outright.
        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-0",
                    payload={},
                ),
            )
        database.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        cursor = _projection_service(database).changes("0:").next_cursor

        original_path = database.path
        copy_path = tmp_path / "copy.db"
        shutil.copyfile(original_path, copy_path)
        copy = Database.open(copy_path)

        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-A",
                    payload={"project_key": "project-a", "issue_id": "INFRA-A"},
                ),
            )
        copy_events = EventStore(copy)
        with copy.transaction() as connection:
            copy_events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-B",
                    payload={"project_key": "project-b", "issue_id": "INFRA-B"},
                ),
            )

        # The live original actually observes row 2 (project-a) before
        # anything gets overwritten.
        observed = _projection_service(database).changes(cursor)
        assert observed.changed_project_keys == ("project-a",)

        database.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        copy.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        database.close()
        copy.close()

        # SAME-INODE overwrite: writes INTO the existing destination
        # file rather than replacing the directory entry.
        shutil.copyfile(copy_path, original_path)

        reopened = Database.open(original_path)
        try:
            result = _projection_service(reopened).changes(cursor)
        finally:
            reopened.close()

        assert result.expired is True
        assert result.snapshot_required is True
        assert result.changed_project_keys == ()

    def test_copy_over_with_no_intervening_poll_is_refused_via_pending_contradiction(
        self, database: Database, tmp_path: Path
    ) -> None:
        # Correction f73d2036's own rule fix (reviewing DESIGN 2's first
        # cut, which this test used to assert an ACCEPTED, documented
        # residual gap for): the Merger correctly flagged that gap as
        # avoidable and would have returned it -- it reintroduced exactly
        # the copy-over-without-a-poll acceptance the PRIOR round closed.
        # ``_resolve_incarnation`` now distinguishes an ABSENT pending
        # row (uncommitted or rolled back -- inert, case (a)) from a
        # PRESENT pending row with a DIFFERENT digest (this instance's
        # own writer's last claim about that sequence is now PROVEN
        # WRONG by what is actually there -- a contradiction, case (b),
        # rotating the incarnation exactly like a ``head`` mismatch).
        # The ORIGINAL's own append of project-a writes ``pending``
        # (sequence 2 / project-a's digest) synchronously, with NO
        # intervening poll needed at all; once the same-inode overwrite
        # lands and ANYTHING reads the witness afterward, sequence 2 is
        # PRESENT with project-b's digest instead -- an immediate
        # contradiction, refused on the very first read, exactly like a
        # rename-based restore already was (see
        # ``test_shutil_copyfile_same_inode_overwrite_is_refused``, the
        # WITH-an-intervening-poll case, which stays refused via the
        # ordinary promoted-``head`` mismatch instead).
        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-0",
                    payload={},
                ),
            )
        database.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        cursor = _projection_service(database).changes("0:").next_cursor

        original_path = database.path
        copy_path = tmp_path / "copy.db"
        shutil.copyfile(original_path, copy_path)
        copy = Database.open(copy_path)

        # The ORIGINAL's own append is the ONLY thing that happens here
        # -- no ``changes()``/``snapshot()`` call on ``database`` at all.
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-A",
                    payload={"project_key": "project-a", "issue_id": "INFRA-A"},
                ),
            )
        copy_events = EventStore(copy)
        with copy.transaction() as connection:
            copy_events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-B",
                    payload={"project_key": "project-b", "issue_id": "INFRA-B"},
                ),
            )

        database.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        copy.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        database.close()
        copy.close()

        # SAME-INODE overwrite: writes INTO the existing destination
        # file rather than replacing the directory entry.
        shutil.copyfile(copy_path, original_path)

        reopened = Database.open(original_path)
        try:
            result = _projection_service(reopened).changes(cursor)
        finally:
            reopened.close()

        # Refused via the pending contradiction -- NO intervening poll
        # was needed for this: the ORIGINAL's own append already
        # recorded what SHOULD be at sequence 2; the overwrite made
        # something ELSE actually be there.
        assert result.expired is True
        assert result.snapshot_required is True
        assert result.changed_project_keys == ()

    def test_toctou_old_handle_replace_with_no_old_file_append_is_refused(
        self, database: Database, tmp_path: Path
    ) -> None:
        # Correction 26da4f3 finding 1 / correction f73d2036 finding 1,
        # the OLD-HANDLE TOCTOU repro, with NO append to the old file at
        # all (the Merger's exact evidence: "The committed TOCTOU test
        # adds a divergent project-a row to the old file first, avoiding
        # this case" -- content-only witnessing has NOTHING to
        # contradict the replacement with when the two files share their
        # entire prefix through the old connection's own last-read row).
        # DESIGN 1 (:func:`_open_file_identity`/:func:`_token_binding`)
        # closes this independent of content: an external process
        # replaces the path WHILE a connection stays open on the
        # original file (its fd is unaffected by the rename -- POSIX
        # keeps an open, unlinked file readable) -- EVERY call on a
        # handle constructed against the ORIGINAL file, from the instant
        # the path is externally replaced onward, re-stats and finds its
        # own captured open-time identity no longer matches: it refuses
        # to issue OR validate ANYTHING from that point on, including
        # its own further "self-consistent" reads (this is intentionally
        # MORE conservative than content-only witnessing alone would
        # be -- once we know the path was tampered with, we stop
        # trusting the handle entirely, not just cross-handle replay).
        #
        # ONE retained ``ProjectionViewService`` for ``database``,
        # constructed ONCE, BEFORE the replace -- exactly matching how
        # production actually uses it (``remote/serve.py`` constructs
        # ``DatabaseProjectionSource`` exactly once, at server startup,
        # and reuses it for the process's whole lifetime; DESIGN 1's
        # open-file identity is captured AT THAT CONSTRUCTION -- a fresh
        # ``_projection_service(database)`` per call, as most other
        # tests use for convenience, would instead re-capture a FRESH
        # identity on every call, which is not what any real, long-lived
        # server process does).
        original_service = _projection_service(database)
        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-0",
                    payload={},
                ),
            )
        database.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        original_path = database.path
        cursor = original_service.changes("0:").next_cursor

        # A SEPARATE replacement file: shares the anchor row, gains
        # project-b at sequence 2 -- the ORIGINAL never gets any further
        # writes of its own at all.
        copy_path = tmp_path / "copy.db"
        shutil.copyfile(original_path, copy_path)
        copy = Database.open(copy_path)
        copy_events = EventStore(copy)
        with copy.transaction() as connection:
            copy_events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-B",
                    payload={"project_key": "project-b", "issue_id": "INFRA-B"},
                ),
            )
        copy.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        copy.close()

        # External replace: the path now resolves to the copy's file,
        # while ``database``'s own connection (fd bound to the OLD,
        # now-unlinked inode) is completely unaffected.
        os.replace(copy_path, original_path)

        # Issue a cursor from the OLD connection -- its own open-file
        # identity no longer matches (the path was already replaced) --
        # DESIGN 1 refuses this outright, from this call onward, and
        # NEVER reports project-b (the OLD connection's own view of the
        # journal, via its unaffected fd, never had a row 2 at all).
        old_connection_result = original_service.changes(cursor)
        assert old_connection_result.expired is True
        assert old_connection_result.snapshot_required is True
        assert old_connection_result.changed_project_keys == ()
        # ``next_cursor`` for a poisoned handle is the inert genesis
        # sentinel -- it claims no position at all, so replaying it
        # elsewhere is trivially, correctly accepted as an honest first
        # sync, never a leak of anything the OLD handle actually claimed.
        assert old_connection_result.next_cursor == "0:"
        database.close()

        # A FRESH reopen of the replacement is its OWN, newly-constructed
        # handle: it correctly reads the replacement's true content
        # (project-b) as of its own honest genesis sync -- this was
        # never in question; what matters is that the OLD connection's
        # cursor from BEFORE the replace never carried that content
        # through under a claim of having only seen row 1.
        reopened = Database.open(original_path)
        try:
            result = _projection_service(reopened).changes("0:")
        finally:
            reopened.close()

        assert result.expired is False
        assert result.changed_project_keys == ("project-b",)

    def test_witness_absent_or_corrupt_refuses_and_writes_fresh_witness(
        self, database: Database
    ) -> None:
        # Correction 26da4f3 DESIGN 1 rule (a): no witness (or an
        # unreadable/malformed one) is treated identically -- a token
        # minted before the witness vanished/corrupted is refused, and a
        # fresh witness is written from the CURRENTLY observed state.
        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={},
                ),
            )
        cursor = _projection_service(database).changes("0:").next_cursor

        witness_path = remote_views.witness_path(
            remote_views.witness_database_file(database)
        )
        assert os.path.exists(witness_path)

        # Corrupt it: not valid JSON at all.
        with open(witness_path, "w", encoding="utf-8") as handle:
            handle.write("{not valid json")

        result_after_corruption = _projection_service(database).changes(cursor)
        assert result_after_corruption.expired is True
        assert result_after_corruption.snapshot_required is True

        # A fresh, well-shaped witness was written from the currently
        # observed state -- a NEW token issued from THIS call is honored
        # going forward, even though the OLD (pre-corruption) cursor
        # stays refused forever (a corrupted witness can never be
        # retroactively proven to have not masked a real divergence, so
        # this fails closed permanently for tokens minted before it).
        with open(witness_path, encoding="utf-8") as handle:
            written = json.loads(handle.read())
        assert set(written) == {
            "journal_id",
            "incarnation",
            "head_sequence",
            "head_digest",
            "pending",
        }
        assert written["pending"] == {}
        fresh_cursor = result_after_corruption.next_cursor
        assert _projection_service(database).changes(fresh_cursor).expired is False

        # Remove the witness file entirely -- absence behaves the same
        # way as corruption: refuse, then write a fresh one.
        os.unlink(witness_path)
        result_after_removal = _projection_service(database).changes(fresh_cursor)
        assert result_after_removal.expired is True
        assert result_after_removal.snapshot_required is True
        assert os.path.exists(witness_path)

    def test_canonical_digest_prevents_field_boundary_collision(
        self, database: Database
    ) -> None:
        # Correction 77c17d9c finding 3: the OLD ``\x1f``-joined
        # digest let a byte shifted across the ``event_type``/
        # ``aggregate_type`` boundary produce the SAME hash --
        # ``event_type='a\x1fb', aggregate_type='c'`` collided with
        # ``event_type='a', aggregate_type='b\x1fc'``. Canonical JSON
        # encodes each column as its own delimited string value, so the
        # boundary is no longer ambiguous.
        common = {
            "sequence": 1,
            "event_id": "same-event-id",
            "occurred_at": "2024-01-01T00:00:00+00:00",
            "aggregate_id": "INFRA-1",
            "correlation_id": None,
            "actor": "orchestrator",
            "payload_json": "{}",
        }
        row_a = dict(common, event_type="a\x1fb", aggregate_type="c")
        row_b = dict(common, event_type="a", aggregate_type="b\x1fc")

        digest_a = remote_views.canonical_event_digest(row_a)
        digest_b = remote_views.canonical_event_digest(row_b)

        assert digest_a != digest_b

    def test_actor_or_correlation_id_mutation_refuses_stale_cursor(
        self, database: Database
    ) -> None:
        # Correction 77c17d9c finding 3: the OLD digest omitted
        # ``actor``/``correlation_id`` entirely -- a mutation of either
        # was invisible to the anchor/head proof. The
        # :data:`EVENTS_COLUMNS` includes both, so either mutation now
        # changes the digest and refuses a cursor minted before it.
        events = EventStore(database)
        with database.transaction() as connection:
            record = events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={},
                    actor="original-actor",
                    correlation_id="original-correlation",
                ),
            )
        cursor = _projection_service(database).changes("0:").next_cursor

        with database.transaction() as connection:
            connection.execute(
                "UPDATE events SET actor = 'different-actor' WHERE sequence = ?",
                (record.sequence,),
            )

        result_after_actor_change = _projection_service(database).changes(cursor)
        assert result_after_actor_change.expired is True
        assert result_after_actor_change.snapshot_required is True

        with database.transaction() as connection:
            connection.execute(
                "UPDATE events SET actor = 'original-actor', "
                "correlation_id = 'different-correlation' WHERE sequence = ?",
                (record.sequence,),
            )

        result_after_correlation_change = _projection_service(database).changes(
            cursor
        )
        assert result_after_correlation_change.expired is True
        assert result_after_correlation_change.snapshot_required is True

    def test_events_columns_matches_the_durable_table_schema(
        self, database: Database
    ) -> None:
        # :data:`EVENTS_COLUMNS` is hand-maintained (never derived at
        # import time, to keep the digest computation a single cheap
        # SQL projection); this pins it against the durable schema
        # itself so an ``ALTER TABLE events`` that adds/renames a
        # column is caught here, not silently left out of every future
        # digest.
        rows = database.execute("PRAGMA table_info('events')").fetchall()
        schema_columns = tuple(str(row["name"]) for row in rows)

        assert set(remote_views.EVENTS_COLUMNS) == set(schema_columns)
        assert len(remote_views.EVENTS_COLUMNS) == len(schema_columns)

    def test_cursor_round_trips_colons_unicode_and_long_event_ids(
        self, database: Database
    ) -> None:
        # e8ab1af3 required test 2: real production event ids are NOT
        # restricted to excluding colons (``channel_hub.py``'s
        # ``_fallback_done_event_id``/``_fallback_renewal_event_id``
        # mint ids like ``"fallback-done:<uuid>"``/
        # ``"<claim_id>:renewal:<n>"``) -- ``events.event_id`` is a bare
        # ``TEXT`` column with no length bound in the schema, so this
        # also proves a generously long id (well beyond any real writer
        # observed in this codebase) and non-ASCII content round-trip.
        tricky_event_ids = [
            "fallback-done:01a0add4-1fcf-75a7-b788-ecee584145b3",
            "claim-42:renewal:3:extra-suffix",
            "ünïcödé-事件-\U0001f389",
            "x" * 80,
        ]
        with database.transaction() as connection:
            for event_id in tricky_event_ids:
                connection.execute(
                    "INSERT INTO events(event_id, occurred_at, event_type, "
                    "aggregate_type, aggregate_id, actor, payload_json) "
                    "VALUES (?, ?, 'issue.admitted', 'issue', 'INFRA-1', "
                    "'test', '{}')",
                    (event_id, NOW.isoformat()),
                )

        service = _projection_service(database)
        result = service.changes("0:")
        assert result.expired is False
        assert result.event_count == len(tricky_event_ids)
        # The opaque token itself stays within the route's own bound.
        assert len(result.next_cursor) <= _MAX_PROJECTION_CURSOR_LENGTH

        replay = service.changes(result.next_cursor)
        assert replay.expired is False
        assert replay.event_count == 0
        assert replay.snapshot_required is False

        # A corrupted version of a genuinely-issued token -- one
        # trailing byte flipped, still valid base64url shape -- decodes
        # to different content (or fails JSON parsing) and is refused,
        # never silently accepted or partially trusted.
        corrupted = result.next_cursor[:-1] + (
            "A" if result.next_cursor[-1] != "A" else "B"
        )
        corrupted_result = service.changes(corrupted)
        assert corrupted_result.expired is True
        assert corrupted_result.snapshot_required is True

    def test_more_than_limit_events_is_truncated_and_requires_snapshot(
        self, database: Database
    ) -> None:
        events = EventStore(database)
        with database.transaction() as connection:
            for index in range(5):
                events.append(
                    connection,
                    EventInput(
                        event_type="issue.admitted",
                        aggregate_type="issue",
                        aggregate_id=f"INFRA-{index}",
                        payload={},
                    ),
                )

        result = _projection_service(database, max_events=2).changes("0:")
        assert result.truncated is True
        assert result.snapshot_required is True
        assert result.event_count == 2

    def test_explicit_client_limit_only_narrows_never_widens(
        self, database: Database
    ) -> None:
        events = EventStore(database)
        with database.transaction() as connection:
            for index in range(3):
                events.append(
                    connection,
                    EventInput(
                        event_type="issue.admitted",
                        aggregate_type="issue",
                        aggregate_id=f"INFRA-{index}",
                        payload={},
                    ),
                )

        service = _projection_service(database, max_events=500)

        # ``limit=0`` is a genuine zero-event request -- it must NEVER
        # be silently widened to the server's ``max_events`` bound.
        zero = service.changes("0:", limit=0)
        assert zero.event_count == 0
        assert zero.truncated is True
        assert zero.snapshot_required is True

        # A limit narrower than the server bound is honored exactly.
        narrowed = service.changes("0:", limit=2)
        assert narrowed.event_count == 2
        assert narrowed.truncated is True
        assert narrowed.snapshot_required is True

        # ``limit=None`` (unset) falls back to the server's own bound.
        unset = service.changes("0:", limit=None)
        assert unset.event_count == 3
        assert unset.truncated is False
        assert unset.snapshot_required is False

        # A limit WIDER than the server bound is clamped down to it,
        # never honored past the server's own configured max.
        service_tight = _projection_service(database, max_events=1)
        clamped = service_tight.changes("0:", limit=500)
        assert clamped.event_count == 1
        assert clamped.truncated is True

    def test_same_journal_reopened_catches_up_exactly_once(
        self, database: Database
    ) -> None:
        events = EventStore(database)
        with database.transaction() as connection:
            for index in range(5):
                events.append(
                    connection,
                    EventInput(
                        event_type="issue.admitted",
                        aggregate_type="issue",
                        aggregate_id=f"INFRA-{index}",
                        payload={
                            "project_key": PROJECT,
                            "issue_id": f"INFRA-{index}",
                        },
                    ),
                )

        service = _projection_service(database, max_events=2)
        seen_task_ids: set[str] = set()
        cursor = "0:"
        total_events = 0
        for _ in range(10):
            result = service.changes(cursor)
            seen_task_ids.update(result.changed_task_ids)
            total_events += result.event_count
            cursor = result.next_cursor
            if not result.snapshot_required:
                break

        assert total_events == 5
        assert seen_task_ids == {issue_node_id(f"INFRA-{i}") for i in range(5)}

        # A further call with the fully-caught-up cursor is a stable,
        # exactly-once no-op.
        final = service.changes(cursor)
        assert final.event_count == 0
        assert final.expired is False
        assert final.snapshot_required is False

    def test_payload_with_no_identity_fields_is_counted_but_changes_nothing(
        self, database: Database
    ) -> None:
        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="noise",
                    aggregate_type="misc",
                    aggregate_id="unrelated",
                    payload={"detail": "nothing durable"},
                ),
            )

        result = _projection_service(database).changes("0:")
        assert result.event_count == 1
        assert result.changed_project_keys == ()
        assert result.changed_task_ids == ()

    def test_second_connection_commit_during_read_is_not_torn(
        self,
        database: Database,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="INFRA-1",
                    payload={"project_key": PROJECT, "issue_id": "INFRA-1"},
                ),
            )

        other = Database.open(tmp_path / "state.db")
        source = _projection_source(database)
        original_execute = Database.execute
        triggered = {"done": False}

        def spying_execute(self: Database, sql: str, parameters: tuple = ()):
            if not triggered["done"] and "FROM events WHERE sequence >" in sql:
                triggered["done"] = True
                other_events = EventStore(other)
                with other.transaction() as connection:
                    other_events.append(
                        connection,
                        EventInput(
                            event_type="issue.admitted",
                            aggregate_type="issue",
                            aggregate_id="INFRA-2",
                            payload={
                                "project_key": "other-project",
                                "issue_id": "INFRA-2",
                            },
                        ),
                    )
            return original_execute(self, sql, parameters)

        try:
            monkeypatch.setattr(Database, "execute", spying_execute)
            result = source.changes("0:", limit=500)
        finally:
            other.close()

        # The competing commit landed on a SEPARATE connection strictly
        # after this read's snapshot was pinned (INFRA-284's
        # ``read_snapshot`` guarantee) -- it must be entirely invisible
        # to this one committed cut, never partially/torn-ly visible.
        assert triggered["done"] is True
        assert result.event_count == 1
        assert result.changed_project_keys == (PROJECT,)
        assert "other-project" not in result.changed_project_keys


class TestProjectionChangesProductionWriters:
    """P1: each production writer's own event resolves to its exact
    project and canonical task identity through ``changes()`` -- driven
    through the real writer, never a hand-shaped event."""

    def test_issue_admission_transition_reprioritization_completion(
        self, database: Database
    ) -> None:
        service = _queue_service(database)
        service.admit(
            AdmissionRequest(
                issue_id="INFRA-20",
                project_key=PROJECT,
                linear_priority=2,
                admitted_by="operator",
                instruction_id="instr-20",
                dependency_ready=True,
            )
        )
        service.transition(
            "INFRA-20",
            IssueState.IN_DEVELOPMENT,
            actor="operator",
            reason="starting",
        )
        service.reprioritize("INFRA-20", 3)
        service.complete("INFRA-20", reason="done externally", evidence="pr merged")

        result = _projection_service(database).changes("0:")
        assert result.changed_project_keys == (PROJECT,)
        assert result.changed_task_ids == (issue_node_id("INFRA-20"),)
        assert result.event_count >= 4

    def test_packet_reservation_and_return(self, database: Database) -> None:
        seed_cell(database, cell_id="cell-1", session_id="session-1")
        _queue_service(database).admit(
            AdmissionRequest(
                issue_id="INFRA-21",
                project_key=PROJECT,
                linear_priority=1,
                admitted_by="operator",
                instruction_id="instr-21",
                dependency_ready=True,
            )
        )
        packets = SubagentPackets(
            database, events=EventStore(database), now=lambda: NOW
        )
        packet = packets.create(
            issue_id="INFRA-21",
            project_key=PROJECT,
            cell_id="cell-1",
            session_id="session-1",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=["src/a.py"],
            worktree="/work/demo",
            red_test="tests/test_foo.py::test_red",
            verification=("uv run pytest tests/test_foo.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
        packets.reserve(packet.packet_id, session_id="session-1", tool_use_id="tool-1")
        packets.reject(packet.packet_id, reason="scope changed")

        result = _projection_service(database).changes("0:")
        assert PROJECT in result.changed_project_keys
        assert issue_node_id("INFRA-21") in result.changed_task_ids

    def test_lead_child_event_resolves_project_from_its_bound_cell(
        self, database: Database
    ) -> None:
        seed_cell(database, cell_id="cell-9", session_id="session-9")
        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="lead_child.reconciled",
                    aggregate_type="lead_child",
                    aggregate_id="session-9:child-a",
                    payload={"session_id": "session-9", "child_id": "child-a"},
                ),
            )

        result = _projection_service(database).changes("0:")
        assert PROJECT in result.changed_project_keys
        # No active development claim/assignment/reserved packet for
        # this cell exists -- the task genuinely cannot be attributed
        # exactly (P1 correction c5514155), so the caller is told to
        # fall back to a snapshot rather than silently under-reporting.
        assert result.changed_task_ids == ()
        assert result.snapshot_required is True

    def test_lead_child_start_replayed_never_resolves_via_current_ownership_alone(
        self, database: Database
    ) -> None:
        # Correction 73280303 finding 4 -- the exact Merger repro: a
        # payload-less ``lead_child`` event (``start_replayed``, no
        # ``tool_use_id`` at all) carries NO immutable event-time
        # identity, so "what the cell owns right now" is ONLY mutable
        # poll-time state and must never be promoted to event-time
        # truth -- even when it happens to be unambiguous. Proven
        # exactly as specified: create the event while the cell owns
        # INFRA-911, move ownership to INFRA-912, THEN poll -- the
        # result must never be INFRA-912 (nor the stale INFRA-911):
        # always ``snapshot_required``.
        seed_cell(database, cell_id="cell-10", session_id="session-10")
        seed_issue(database, "INFRA-911", state="in_development")
        seed_issue(database, "INFRA-912", state="in_development")
        claims = WorkClaims(database, events=EventStore(database), now=lambda: NOW)
        first_claim = claims.open(
            project_key=PROJECT, issue_id="INFRA-911", cell_id="cell-10",
            role="development",
        )
        tracker = LeadChildTracker(
            database,
            control=ControlOperations(database, events=EventStore(database)),
            now=lambda: NOW,
        )
        # Execution 1 (rule 3) journals its OWN exact ``lead_child
        # .started`` while the cell owns INFRA-911 -- unaffected by
        # this finding (a genuinely fresh execution's binding is
        # computed at true event time, in the SAME transaction as its
        # insert, per the earlier correction).
        assert tracker.child_started("session-10", "child-a") is True

        # Ownership moves on. Drained together with execution 1's own
        # event, so the assertion below isolates ONLY the payload-less
        # replay event scanned below it -- not the claim-open/close
        # events this move itself journals (each exact on its own
        # terms, unrelated to what is under test here).
        claims.close(claim_id=first_claim.claim_id, reason="handed off")
        claims.open(
            project_key=PROJECT, issue_id="INFRA-912", cell_id="cell-10",
            role="development",
        )
        cursor = _projection_service(database).changes("0:").next_cursor

        # A FRESH payload-less replay (rule 2, no ``tool_use_id`` at
        # all) for the SAME still-open execution -- current ownership
        # is now INFRA-912, but this event carries no event-time proof
        # of ANYTHING, so it must never be promoted to INFRA-912 (nor
        # the no-longer-current INFRA-911).
        assert tracker.child_started("session-10", "child-a") is True

        result = _projection_service(database).changes(cursor)
        assert PROJECT in result.changed_project_keys
        assert result.changed_task_ids == ()
        assert result.snapshot_required is True

    def test_lead_child_start_replayed_without_any_durable_ownership_is_inexact(
        self, database: Database
    ) -> None:
        seed_cell(database, cell_id="cell-11", session_id="session-11")
        tracker = LeadChildTracker(
            database,
            control=ControlOperations(database, events=EventStore(database)),
            now=lambda: NOW,
        )
        assert tracker.child_started("session-11", "child-a") is True
        assert tracker.child_started("session-11", "child-a") is True

        result = _projection_service(database).changes("0:")
        assert PROJECT in result.changed_project_keys
        assert result.changed_task_ids == ()
        assert result.snapshot_required is True

    def test_lead_child_two_active_claims_on_one_cell_is_ambiguous(
        self, database: Database
    ) -> None:
        # P1 correction c826b827 (d): ``work_claims_active`` is keyed by
        # ``(issue_id, cell_id, role, child_lane)`` -- TWO active
        # development claims for DIFFERENT issues on the SAME cell are
        # legal at once. Never order-based: neither is picked.
        seed_cell(database, cell_id="cell-70", session_id="session-70")
        seed_issue(database, "INFRA-70", state="in_development")
        seed_issue(database, "INFRA-71", state="in_development")
        claims = WorkClaims(database, events=EventStore(database), now=lambda: NOW)
        claims.open(
            project_key=PROJECT, issue_id="INFRA-70", cell_id="cell-70",
            role="development",
        )
        claims.open(
            project_key=PROJECT, issue_id="INFRA-71", cell_id="cell-70",
            role="development",
        )
        service = _projection_service(database)
        # Drain the two claims' OWN (exactly-attributed) changes first,
        # so the assertion below isolates the ``lead_child`` event's own
        # resolution, never a task id the claim-open events themselves
        # already reported.
        cursor = service.changes("0:").next_cursor

        tracker = LeadChildTracker(
            database,
            control=ControlOperations(database, events=EventStore(database)),
            now=lambda: NOW,
        )
        assert tracker.child_started("session-70", "child-a") is True
        assert tracker.child_started("session-70", "child-a") is True

        result = service.changes(cursor)
        assert PROJECT in result.changed_project_keys
        assert result.changed_task_ids == ()
        assert result.snapshot_required is True

    def test_lead_child_two_active_claims_plus_matching_assignment_is_still_ambiguous(
        self, database: Database
    ) -> None:
        # e8ab1af3 required test 4 -- the exact regression the Merger
        # flagged in c826b827's own fix: TWO active claims are still
        # legal at once, and a live assignment agreeing with ONE of them
        # does NOT resolve which claim a given event belongs to -- an
        # assignment is itself mutable poll-time state, not proof.
        seed_cell(database, cell_id="cell-85", session_id="session-85")
        seed_issue(database, "INFRA-85", state="in_development")
        seed_issue(database, "INFRA-86", state="in_development")
        claims = WorkClaims(database, events=EventStore(database), now=lambda: NOW)
        claims.open(
            project_key=PROJECT, issue_id="INFRA-85", cell_id="cell-85",
            role="development",
        )
        claims.open(
            project_key=PROJECT, issue_id="INFRA-86", cell_id="cell-85",
            role="development",
        )
        seed_assignment(
            database, "assign-85", issue_id="INFRA-85", cell_id="cell-85",
            session_id="session-85",
        )
        service = _projection_service(database)
        cursor = service.changes("0:").next_cursor

        tracker = LeadChildTracker(
            database,
            control=ControlOperations(database, events=EventStore(database)),
            now=lambda: NOW,
        )
        assert tracker.child_started("session-85", "child-a") is True
        assert tracker.child_started("session-85", "child-a") is True

        result = service.changes(cursor)
        assert PROJECT in result.changed_project_keys
        assert result.changed_task_ids == ()
        assert result.snapshot_required is True

    def test_lead_child_multiple_cells_for_one_session_is_ambiguous(
        self, database: Database
    ) -> None:
        # e8ab1af3 required test 4 -- ``project_cells`` carries no
        # unique constraint on ``session_id``: two DIFFERENT cells
        # legally naming the SAME session_id (e.g. a historical row and
        # a current one, or two live cells) must never be collapsed by
        # picking "the most recently updated" -- fixed alongside the
        # ownership-guess removals above.
        # Different projects (the unique index only guards ONE active
        # cell per PROJECT, never per session) so both rows are legal
        # simultaneously.
        seed_cell(database, cell_id="cell-87a", session_id="session-87")
        seed_cell(
            database,
            cell_id="cell-87b",
            session_id="session-87",
            project_key="other-project",
        )
        tracker = LeadChildTracker(
            database,
            control=ControlOperations(database, events=EventStore(database)),
            now=lambda: NOW,
        )
        assert tracker.child_started("session-87", "child-a") is True
        assert tracker.child_started("session-87", "child-a") is True

        result = _projection_service(database).changes("0:")
        # Neither cell's project can be attributed exactly either --
        # picking one would be exactly the guess this closes.
        assert result.changed_project_keys == ()
        assert result.changed_task_ids == ()
        assert result.snapshot_required is True

    def test_lead_child_two_live_assignments_on_one_cell_is_ambiguous(
        self, database: Database
    ) -> None:
        # ``lead_assignments_live`` is keyed by ``(issue_id, session_id)``
        # -- TWO live assignments for different issues on one session's
        # cell are equally legal, with no active claim to disambiguate.
        seed_cell(database, cell_id="cell-72", session_id="session-72")
        seed_assignment(
            database, "assign-72a", issue_id="INFRA-72", cell_id="cell-72",
            session_id="session-72",
        )
        seed_assignment(
            database, "assign-72b", issue_id="INFRA-73", cell_id="cell-72",
            session_id="session-72",
        )
        tracker = LeadChildTracker(
            database,
            control=ControlOperations(database, events=EventStore(database)),
            now=lambda: NOW,
        )
        assert tracker.child_started("session-72", "child-a") is True
        assert tracker.child_started("session-72", "child-a") is True

        result = _projection_service(database).changes("0:")
        assert PROJECT in result.changed_project_keys
        assert result.changed_task_ids == ()
        assert result.snapshot_required is True

    def test_lead_child_tool_use_id_binding_is_preferred_and_exact(
        self, database: Database
    ) -> None:
        # P1 (d): an exact event-time binding (payload ``tool_use_id``,
        # resolved through the packet it reserved) is checked first and
        # is sufficient on its own when there is no current claim/
        # assignment to disagree with it.
        seed_cell(database, cell_id="cell-74", session_id="session-74")
        seed_issue(database, "INFRA-74", state="queued")
        packets = SubagentPackets(
            database, events=EventStore(database), now=lambda: NOW
        )
        packet = packets.create(
            issue_id="INFRA-74",
            project_key=PROJECT,
            cell_id="cell-74",
            session_id="session-74",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=["src/a.py"],
            worktree="/work/demo",
            red_test="tests/test_foo.py::test_red",
            verification=("uv run pytest tests/test_foo.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
        packets.reserve(
            packet.packet_id, session_id="session-74", tool_use_id="tool-74"
        )

        events = EventStore(database)
        with database.transaction() as connection:
            # Exact real shape ``lead_children.py`` journals for
            # ``lead_child.invocation_ambiguous`` (session/child spawn
            # conflict path) -- carries ``tool_use_id``, never ``issue_id``.
            events.append(
                connection,
                EventInput(
                    event_type="lead_child.invocation_ambiguous",
                    aggregate_type="lead_child",
                    aggregate_id="session-74:child-a",
                    payload={
                        "session_id": "session-74",
                        "child_id": "child-a",
                        "execution": 1,
                        "tool_use_id": "tool-74",
                        "reason": "spawn_conflict",
                    },
                ),
            )

        result = _projection_service(database).changes("0:")
        assert PROJECT in result.changed_project_keys
        assert issue_node_id("INFRA-74") in result.changed_task_ids
        assert result.snapshot_required is False

    def test_two_packets_reserved_under_the_same_tool_use_id_is_ambiguous(
        self, database: Database
    ) -> None:
        # e8ab1af3 required test 3: ``(session_id, tool_use_id)`` is NOT
        # a unique key on ``subagent_packets`` -- through the REAL
        # writer, two genuinely distinct packets (different issues) can
        # both be reserved under the same tool id. Picking "the newest"
        # was itself a guess; this must be inexact instead.
        seed_cell(database, cell_id="cell-90", session_id="session-90")
        seed_issue(database, "INFRA-90", state="queued")
        seed_issue(database, "INFRA-91", state="queued")
        packets = SubagentPackets(
            database, events=EventStore(database), now=lambda: NOW
        )
        packet_a = packets.create(
            issue_id="INFRA-90",
            project_key=PROJECT,
            cell_id="cell-90",
            session_id="session-90",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=["src/a.py"],
            worktree="/work/a",
            red_test="tests/test_a.py::test_red",
            verification=("uv run pytest tests/test_a.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
        packet_b = packets.create(
            issue_id="INFRA-91",
            project_key=PROJECT,
            cell_id="cell-90",
            session_id="session-90",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=["src/b.py"],
            worktree="/work/b",
            red_test="tests/test_b.py::test_red",
            verification=("uv run pytest tests/test_b.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
        packets.reserve(
            packet_a.packet_id, session_id="session-90", tool_use_id="tool-shared"
        )
        packets.reserve(
            packet_b.packet_id, session_id="session-90", tool_use_id="tool-shared"
        )
        service = _projection_service(database)
        # Drain the two reservations' OWN (exactly-attributed) changes
        # first, so the assertion below isolates the ``lead_child``
        # event's own (ambiguous) resolution.
        cursor = service.changes("0:").next_cursor

        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="lead_child.invocation_ambiguous",
                    aggregate_type="lead_child",
                    aggregate_id="session-90:child-a",
                    payload={
                        "session_id": "session-90",
                        "child_id": "child-a",
                        "execution": 1,
                        "tool_use_id": "tool-shared",
                        "reason": "spawn_conflict",
                    },
                ),
            )

        result = service.changes(cursor)
        assert PROJECT in result.changed_project_keys
        assert result.changed_task_ids == ()
        assert result.snapshot_required is True

    def test_conflicting_packets_never_fall_through_to_a_current_claim(
        self, database: Database
    ) -> None:
        # Correction 73280303 finding 3: a CONFLICTING packet set under
        # one ``tool_use_id`` is a TYPED ambiguous outcome, distinct
        # from "no packet at all" -- it must NEVER fall through to
        # current ownership, even though the cell has an unambiguous
        # active claim that COULD otherwise resolve it exactly. The
        # exact Merger repro: without this, the event was wrongly
        # attributed to the claim's own issue with snapshot_required
        # =false.
        seed_cell(database, cell_id="cell-92", session_id="session-92")
        seed_issue(database, "INFRA-92", state="in_development")
        seed_issue(database, "INFRA-93", state="queued")
        seed_issue(database, "INFRA-94", state="queued")
        WorkClaims(database, events=EventStore(database), now=lambda: NOW).open(
            project_key=PROJECT, issue_id="INFRA-92", cell_id="cell-92",
            role="development",
        )
        packets = SubagentPackets(
            database, events=EventStore(database), now=lambda: NOW
        )
        packet_a = packets.create(
            issue_id="INFRA-93",
            project_key=PROJECT,
            cell_id="cell-92",
            session_id="session-92",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=["src/a.py"],
            worktree="/work/a",
            red_test="tests/test_a.py::test_red",
            verification=("uv run pytest tests/test_a.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
        packet_b = packets.create(
            issue_id="INFRA-94",
            project_key=PROJECT,
            cell_id="cell-92",
            session_id="session-92",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=["src/b.py"],
            worktree="/work/b",
            red_test="tests/test_b.py::test_red",
            verification=("uv run pytest tests/test_b.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
        packets.reserve(
            packet_a.packet_id, session_id="session-92", tool_use_id="tool-shared"
        )
        packets.reserve(
            packet_b.packet_id, session_id="session-92", tool_use_id="tool-shared"
        )
        service = _projection_service(database)
        cursor = service.changes("0:").next_cursor

        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="lead_child.invocation_ambiguous",
                    aggregate_type="lead_child",
                    aggregate_id="session-92:child-a",
                    payload={
                        "session_id": "session-92",
                        "child_id": "child-a",
                        "execution": 1,
                        "tool_use_id": "tool-shared",
                        "reason": "spawn_conflict",
                    },
                ),
            )

        result = service.changes(cursor)
        assert PROJECT in result.changed_project_keys
        assert result.changed_task_ids == ()
        assert result.snapshot_required is True

    def test_multiple_cells_a_unique_packet_still_supplies_project_and_task(
        self, database: Database
    ) -> None:
        # Correction 73280303 finding 5: with MULTIPLE current cells for
        # one session (the cell alone cannot resolve a project), a
        # single UNIQUE reserved packet's own immutable
        # ``project_key``/``issue_id`` columns supply BOTH fields
        # exactly -- never a task with no project.
        seed_cell(database, cell_id="cell-95a", session_id="session-95")
        seed_cell(
            database, cell_id="cell-95b", session_id="session-95",
            project_key="other-project",
        )
        seed_issue(database, "INFRA-95", state="queued")
        packets = SubagentPackets(
            database, events=EventStore(database), now=lambda: NOW
        )
        packet = packets.create(
            issue_id="INFRA-95",
            project_key=PROJECT,
            cell_id="cell-95a",
            session_id="session-95",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=["src/a.py"],
            worktree="/work/a",
            red_test="tests/test_a.py::test_red",
            verification=("uv run pytest tests/test_a.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
        packets.reserve(
            packet.packet_id, session_id="session-95", tool_use_id="tool-95"
        )
        service = _projection_service(database)
        cursor = service.changes("0:").next_cursor

        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="lead_child.invocation_ambiguous",
                    aggregate_type="lead_child",
                    aggregate_id="session-95:child-a",
                    payload={
                        "session_id": "session-95",
                        "child_id": "child-a",
                        "execution": 1,
                        "tool_use_id": "tool-95",
                        "reason": "spawn_conflict",
                    },
                ),
            )

        result = service.changes(cursor)
        assert PROJECT in result.changed_project_keys
        assert issue_node_id("INFRA-95") in result.changed_task_ids
        assert result.snapshot_required is False

    def test_task_without_project_is_refused_as_incomplete(
        self, database: Database
    ) -> None:
        # Correction 73280303 finding 5's own safety net: a
        # (hand-crafted, pathological) ``lead_child`` payload naming an
        # ``issue_id`` directly but no ``project_key``, with the cell
        # itself unresolvable (multiple current cells for this
        # session), is INCOMPLETE -- refused whole, never reported as a
        # task with no project.
        seed_cell(database, cell_id="cell-96a", session_id="session-96")
        seed_cell(
            database, cell_id="cell-96b", session_id="session-96",
            project_key="other-project",
        )
        seed_issue(database, "INFRA-96", state="queued")

        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="lead_child.reconciled",
                    aggregate_type="lead_child",
                    aggregate_id="session-96:child-a",
                    payload={
                        "session_id": "session-96",
                        "child_id": "child-a",
                        "issue_id": "INFRA-96",
                    },
                ),
            )

        result = _projection_service(database).changes("0:")
        assert result.changed_project_keys == ()
        assert result.changed_task_ids == ()
        assert result.snapshot_required is True

    def test_lead_child_claim_and_packet_disagree_is_inexact(
        self, database: Database
    ) -> None:
        # P1 (d): the event-time binding (the packet's issue) and "what
        # the cell owns right now" (the active claim) name DIFFERENT
        # issues -- a genuine conflict, never a guess which one is right.
        seed_cell(database, cell_id="cell-75", session_id="session-75")
        seed_issue(database, "INFRA-75", state="queued")
        seed_issue(database, "INFRA-76", state="in_development")
        WorkClaims(database, events=EventStore(database), now=lambda: NOW).open(
            project_key=PROJECT, issue_id="INFRA-76", cell_id="cell-75",
            role="development",
        )
        packets = SubagentPackets(
            database, events=EventStore(database), now=lambda: NOW
        )
        packet = packets.create(
            issue_id="INFRA-75",
            project_key=PROJECT,
            cell_id="cell-75",
            session_id="session-75",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=["src/a.py"],
            worktree="/work/demo",
            red_test="tests/test_foo.py::test_red",
            verification=("uv run pytest tests/test_foo.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
        packets.reserve(
            packet.packet_id, session_id="session-75", tool_use_id="tool-75"
        )

        service = _projection_service(database)
        # Drain the claim/packet setup's OWN (exactly-attributed)
        # changes first, so the assertion below isolates the
        # ``lead_child`` event's own (conflicted) resolution.
        cursor = service.changes("0:").next_cursor

        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="lead_child.invocation_ambiguous",
                    aggregate_type="lead_child",
                    aggregate_id="session-75:child-a",
                    payload={
                        "session_id": "session-75",
                        "child_id": "child-a",
                        "execution": 1,
                        "tool_use_id": "tool-75",
                        "reason": "spawn_conflict",
                    },
                ),
            )

        result = service.changes(cursor)
        assert PROJECT in result.changed_project_keys
        assert result.changed_task_ids == ()
        assert result.snapshot_required is True

    def test_lead_child_ownership_changed_between_event_and_poll_is_inexact(
        self, database: Database
    ) -> None:
        # P1 (d): the claim that agreed with the packet at event-binding
        # time has since closed and been REPLACED by a different one --
        # by the time this projection polls, "now" disagrees with the
        # event's own exact binding, so this is still a conflict, not a
        # silent trust of whichever fact was read.
        seed_cell(database, cell_id="cell-77", session_id="session-77")
        seed_issue(database, "INFRA-77", state="queued")
        seed_issue(database, "INFRA-78", state="in_development")
        claims = WorkClaims(database, events=EventStore(database), now=lambda: NOW)
        agreeing_claim = claims.open(
            project_key=PROJECT, issue_id="INFRA-77", cell_id="cell-77",
            role="development",
        )
        packets = SubagentPackets(
            database, events=EventStore(database), now=lambda: NOW
        )
        packet = packets.create(
            issue_id="INFRA-77",
            project_key=PROJECT,
            cell_id="cell-77",
            session_id="session-77",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=["src/a.py"],
            worktree="/work/demo",
            red_test="tests/test_foo.py::test_red",
            verification=("uv run pytest tests/test_foo.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
        packets.reserve(
            packet.packet_id, session_id="session-77", tool_use_id="tool-77"
        )

        # The cell has since moved on: the claim that agreed with the
        # packet at event-binding time is closed, and a NEW claim for a
        # DIFFERENT issue is what "now" actually shows -- all drained
        # here so the assertion below isolates the ``lead_child`` event
        # alone, scanned AFTER the durable ownership has already moved.
        claims.close(claim_id=agreeing_claim.claim_id, reason="handed off")
        claims.open(
            project_key=PROJECT, issue_id="INFRA-78", cell_id="cell-77",
            role="development",
        )
        service = _projection_service(database)
        cursor = service.changes("0:").next_cursor

        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="lead_child.invocation_ambiguous",
                    aggregate_type="lead_child",
                    aggregate_id="session-77:child-a",
                    payload={
                        "session_id": "session-77",
                        "child_id": "child-a",
                        "execution": 1,
                        "tool_use_id": "tool-77",
                        "reason": "spawn_conflict",
                    },
                ),
            )

        result = service.changes(cursor)
        assert PROJECT in result.changed_project_keys
        assert result.changed_task_ids == ()
        assert result.snapshot_required is True

    def test_first_child_execution_conflict_retry_is_observed_in_changes(
        self, database: Database
    ) -> None:
        # Merger pre-submission critique of e8ab1af3 packet 1, finding
        # 1: the conflict-retry branch's unbound execution 1 used to
        # insert with NO event at all -- invisible to ``changes()``
        # while a LATER ``snapshot()`` already counted it as a worker.
        # Through the real writer: BOTH children's occupancy changes
        # are visible to ``changes()`` (exact identity or, as here with
        # no claim seeded, an honest ``snapshot_required``) strictly
        # BEFORE the later snapshot is even taken.
        seed_cell(database, cell_id="cell-80", session_id="session-80")
        service = _projection_service(database)
        cursor = service.changes("0:").next_cursor

        tracker = LeadChildTracker(
            database,
            control=ControlOperations(database, events=EventStore(database)),
            now=lambda: NOW,
        )
        assert (
            tracker.child_started(
                "session-80", "child-a", spawn_tool_use_id="toolu-shared"
            )
            is True
        )
        assert (
            tracker.child_started(
                "session-80", "child-b", spawn_tool_use_id="toolu-shared"
            )
            is True
        )

        result = service.changes(cursor)
        # child-a's ``lead_child.started`` + child-b's
        # ``lead_child.invocation_ambiguous`` + child-b's OWN
        # ``lead_child.started`` -- all three, never silently fewer.
        assert result.event_count == 3
        assert PROJECT in result.changed_project_keys
        assert result.snapshot_required is True

        snapshot = service.snapshot(None)
        project = snapshot.projects[0]
        assert project.worker_count == 2

    def test_first_child_execution_packet_and_claim_disagree_omits_issue(
        self, database: Database
    ) -> None:
        # Merger pre-submission critique of e8ab1af3 packet 1, finding
        # 2: the write path used to bake the packet's issue in WITHOUT
        # cross-checking the cell's current owner, so the read side's
        # disagreement safety net never fired on an already-exact
        # payload. Through the real writer: an active claim names
        # INFRA-A, a packet reserved under this exact ``tool_use_id``
        # names INFRA-B -- a genuine conflict between the event and
        # now, so ``issue_id`` is omitted (``project_key`` still
        # reported) and ``changes()`` honestly requires a snapshot.
        seed_cell(database, cell_id="cell-81", session_id="session-81")
        seed_issue(database, "INFRA-81", state="in_development")
        seed_issue(database, "INFRA-82", state="queued")
        WorkClaims(database, events=EventStore(database), now=lambda: NOW).open(
            project_key=PROJECT, issue_id="INFRA-81", cell_id="cell-81",
            role="development",
        )
        packets = SubagentPackets(
            database, events=EventStore(database), now=lambda: NOW
        )
        packet = packets.create(
            issue_id="INFRA-82",
            project_key=PROJECT,
            cell_id="cell-81",
            session_id="session-81",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=["src/a.py"],
            worktree="/work/demo",
            red_test="tests/test_foo.py::test_red",
            verification=("uv run pytest tests/test_foo.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
        packets.reserve(
            packet.packet_id, session_id="session-81", tool_use_id="toolu-81"
        )
        service = _projection_service(database)
        cursor = service.changes("0:").next_cursor

        tracker = LeadChildTracker(
            database,
            control=ControlOperations(database, events=EventStore(database)),
            now=lambda: NOW,
        )
        assert (
            tracker.child_started(
                "session-81", "child-a", spawn_tool_use_id="toolu-81"
            )
            is True
        )

        started = [
            record.payload
            for record in EventStore(database).list_after(0)
            if record.event_type == "lead_child.started"
        ]
        assert started == [
            {
                "session_id": "session-81",
                "child_id": "child-a",
                "execution": 1,
                "tool_use_id": "toolu-81",
                "project_key": PROJECT,
            }
        ]

        result = service.changes(cursor)
        assert PROJECT in result.changed_project_keys
        assert result.snapshot_required is True

    def test_first_child_execution_packet_and_claim_agree_is_exact(
        self, database: Database
    ) -> None:
        # The converse: the packet and the current claim name the SAME
        # issue -- exact, never withheld just because two sources had
        # to be checked.
        seed_cell(database, cell_id="cell-82", session_id="session-82")
        seed_issue(database, "INFRA-83", state="in_development")
        WorkClaims(database, events=EventStore(database), now=lambda: NOW).open(
            project_key=PROJECT, issue_id="INFRA-83", cell_id="cell-82",
            role="development",
        )
        packets = SubagentPackets(
            database, events=EventStore(database), now=lambda: NOW
        )
        packet = packets.create(
            issue_id="INFRA-83",
            project_key=PROJECT,
            cell_id="cell-82",
            session_id="session-82",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=["src/a.py"],
            worktree="/work/demo",
            red_test="tests/test_foo.py::test_red",
            verification=("uv run pytest tests/test_foo.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
        packets.reserve(
            packet.packet_id, session_id="session-82", tool_use_id="toolu-82"
        )
        service = _projection_service(database)
        cursor = service.changes("0:").next_cursor

        tracker = LeadChildTracker(
            database,
            control=ControlOperations(database, events=EventStore(database)),
            now=lambda: NOW,
        )
        assert (
            tracker.child_started(
                "session-82", "child-a", spawn_tool_use_id="toolu-82"
            )
            is True
        )

        started = [
            record.payload
            for record in EventStore(database).list_after(0)
            if record.event_type == "lead_child.started"
        ]
        assert started == [
            {
                "session_id": "session-82",
                "child_id": "child-a",
                "execution": 1,
                "tool_use_id": "toolu-82",
                "project_key": PROJECT,
                "issue_id": "INFRA-83",
            }
        ]

        result = service.changes(cursor)
        assert PROJECT in result.changed_project_keys
        assert issue_node_id("INFRA-83") in result.changed_task_ids
        assert result.snapshot_required is False

    def test_first_child_execution_packet_with_no_current_owner_is_exact(
        self, database: Database
    ) -> None:
        # Existing behavior, unchanged: a packet's issue is exact on
        # its own when there is no current claim/assignment to
        # disagree with it.
        seed_cell(database, cell_id="cell-83", session_id="session-83")
        seed_issue(database, "INFRA-84", state="queued")
        packets = SubagentPackets(
            database, events=EventStore(database), now=lambda: NOW
        )
        packet = packets.create(
            issue_id="INFRA-84",
            project_key=PROJECT,
            cell_id="cell-83",
            session_id="session-83",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=["src/a.py"],
            worktree="/work/demo",
            red_test="tests/test_foo.py::test_red",
            verification=("uv run pytest tests/test_foo.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
        packets.reserve(
            packet.packet_id, session_id="session-83", tool_use_id="toolu-83"
        )
        service = _projection_service(database)
        cursor = service.changes("0:").next_cursor

        tracker = LeadChildTracker(
            database,
            control=ControlOperations(database, events=EventStore(database)),
            now=lambda: NOW,
        )
        assert (
            tracker.child_started(
                "session-83", "child-a", spawn_tool_use_id="toolu-83"
            )
            is True
        )

        started = [
            record.payload
            for record in EventStore(database).list_after(0)
            if record.event_type == "lead_child.started"
        ]
        assert started == [
            {
                "session_id": "session-83",
                "child_id": "child-a",
                "execution": 1,
                "tool_use_id": "toolu-83",
                "project_key": PROJECT,
                "issue_id": "INFRA-84",
            }
        ]

        result = service.changes(cursor)
        assert PROJECT in result.changed_project_keys
        assert issue_node_id("INFRA-84") in result.changed_task_ids
        assert result.snapshot_required is False

    def test_a_freed_builder_slot_names_its_project_in_changes(
        self, database: Database
    ) -> None:
        # INFRA-409, closing INFRA-379 finding F1. Through the REAL
        # writer and the REAL projection: a client holds a cursor taken
        # after the child started, the child's stop settles the row and
        # frees the slot, and the very next ``changes()`` call NAMES the
        # project (and the task) instead of counting the settlement as
        # pure noise. Before this event existed, an ordinary settlement
        # with nothing waiting journaled nothing at all -- the cursor
        # advanced, ``changed_project_keys`` stayed empty, and a
        # cursor-polling browser kept the stale worker count until its
        # next unconditional full snapshot. The snapshot the client
        # would then fetch agrees: the worker is gone.
        seed_cell(database, cell_id="cell-409", session_id="session-409")
        seed_issue(database, "INFRA-409", state="in_development")
        WorkClaims(database, events=EventStore(database), now=lambda: NOW).open(
            project_key=PROJECT,
            issue_id="INFRA-409",
            cell_id="cell-409",
            role="development",
        )
        service = _projection_service(database)
        tracker = LeadChildTracker(
            database,
            control=ControlOperations(database, events=EventStore(database)),
            now=lambda: NOW,
        )
        assert (
            tracker.child_started(
                "session-409", "child-a", spawn_tool_use_id="toolu-409"
            )
            is True
        )
        assert service.snapshot(None).projects[0].worker_count == 1
        # The cursor the browser is polling from -- taken AFTER the
        # start, so the only thing left to observe is the freeing.
        cursor = service.changes("0:").next_cursor

        assert tracker.child_completed("session-409", "child-a") is None

        result = service.changes(cursor)
        assert result.event_count == 1
        assert result.changed_project_keys == (PROJECT,)
        assert issue_node_id("INFRA-409") in result.changed_task_ids
        assert result.snapshot_required is False
        assert service.snapshot(None).projects[0].worker_count == 0

    def test_a_freed_builder_slot_with_several_cells_still_names_the_project(
        self, database: Database
    ) -> None:
        # INFRA-409: the event carries its OWN exact binding, so the
        # project is named even where the read side's cell lookup alone
        # cannot resolve one -- this session names two distinct cells,
        # which ``_attribute_event`` refuses to choose between, but the
        # packet this execution reserved supplies both fields exactly.
        seed_cell(database, cell_id="cell-410", session_id="session-410")
        seed_cell(
            database,
            cell_id="cell-411",
            session_id="session-410",
            project_key="other-project",
        )
        seed_issue(database, "INFRA-410", state="queued")
        packets = SubagentPackets(
            database, events=EventStore(database), now=lambda: NOW
        )
        packet = packets.create(
            issue_id="INFRA-410",
            project_key=PROJECT,
            cell_id="cell-410",
            session_id="session-410",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=["src/a.py"],
            worktree="/work/demo",
            red_test="tests/test_foo.py::test_red",
            verification=("uv run pytest tests/test_foo.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
        packets.reserve(
            packet.packet_id, session_id="session-410", tool_use_id="toolu-410"
        )
        service = _projection_service(database)
        tracker = LeadChildTracker(
            database,
            control=ControlOperations(database, events=EventStore(database)),
            now=lambda: NOW,
        )
        assert (
            tracker.child_started(
                "session-410", "child-a", spawn_tool_use_id="toolu-410"
            )
            is True
        )
        cursor = service.changes("0:").next_cursor

        assert tracker.child_completed("session-410", "child-a") is None

        result = service.changes(cursor)
        assert result.changed_project_keys == (PROJECT,)
        assert issue_node_id("INFRA-410") in result.changed_task_ids

    def test_project_cell_event_without_issue_resolves_via_active_claim(
        self, database: Database
    ) -> None:
        seed_cell(database, cell_id="cell-12", session_id="session-12")
        seed_issue(database, "INFRA-41", state="in_development")
        WorkClaims(database, events=EventStore(database), now=lambda: NOW).open(
            project_key=PROJECT,
            issue_id="INFRA-41",
            cell_id="cell-12",
            role="development",
        )
        events = EventStore(database)
        with database.transaction() as connection:
            # Exact real shape ``cells.py`` journals for
            # ``project_cell.incumbent_retired`` -- no ``issue_id`` in
            # its payload.
            events.append(
                connection,
                EventInput(
                    event_type="project_cell.incumbent_retired",
                    aggregate_type="project_cell",
                    aggregate_id="cell-12",
                    payload={
                        "handoff_id": "handoff-1",
                        "incumbent_session_id": "session-12",
                    },
                ),
            )

        result = _projection_service(database).changes("0:")
        assert PROJECT in result.changed_project_keys
        assert issue_node_id("INFRA-41") in result.changed_task_ids
        assert result.snapshot_required is False

    def test_project_cell_event_without_issue_or_claim_is_inexact(
        self, database: Database
    ) -> None:
        seed_cell(database, cell_id="cell-13", session_id="session-13")
        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="project_cell.incumbent_retired",
                    aggregate_type="project_cell",
                    aggregate_id="cell-13",
                    payload={
                        "handoff_id": "handoff-2",
                        "incumbent_session_id": "session-13",
                    },
                ),
            )

        result = _projection_service(database).changes("0:")
        assert PROJECT in result.changed_project_keys
        assert result.changed_task_ids == ()
        assert result.snapshot_required is True

    def test_work_graph_binding_changed_reports_canonical_task_not_alias(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-22", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        alias_id = roadmap_node_id("phase-22")
        store.upsert_node(
            node_id=alias_id,
            project_key=PROJECT,
            title="Phase 22",
            issue_id="INFRA-22",
        )
        bind_node(
            database,
            node_id=alias_id,
            execution_node=issue_node_id("INFRA-22"),
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )

        result = _projection_service(database).changes("0:")
        assert issue_node_id("INFRA-22") in result.changed_task_ids
        assert alias_id not in result.changed_task_ids
        assert PROJECT in result.changed_project_keys

    def test_work_edge_upsert_prerequisite_reports_canonical_endpoints(
        self, database: Database
    ) -> None:
        # P1 correction c826b827 (b): ``work_edge`` was missing from
        # ``_PROJECTION_AFFECTING_AGGREGATE_TYPES`` -- an
        # ``edge_upserted`` event advanced the cursor as pure noise even
        # though it changes an endpoint's reported prerequisites.
        seed_issue(database, "INFRA-50", state="queued")
        seed_issue(database, "INFRA-51", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.upsert_edge(
            from_node=issue_node_id("INFRA-50"),
            to_node=issue_node_id("INFRA-51"),
            project_key=PROJECT,
            kind="prerequisite",
        )

        result = _projection_service(database).changes("0:")
        assert PROJECT in result.changed_project_keys
        assert issue_node_id("INFRA-50") in result.changed_task_ids
        assert issue_node_id("INFRA-51") in result.changed_task_ids
        assert result.snapshot_required is False

    def test_work_edge_upsert_parent_reports_canonical_endpoints(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-52", state="queued")
        seed_issue(database, "INFRA-53", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.upsert_edge(
            from_node=issue_node_id("INFRA-52"),
            to_node=issue_node_id("INFRA-53"),
            project_key=PROJECT,
            kind="parent",
        )

        result = _projection_service(database).changes("0:")
        assert PROJECT in result.changed_project_keys
        assert issue_node_id("INFRA-52") in result.changed_task_ids
        assert issue_node_id("INFRA-53") in result.changed_task_ids
        assert result.snapshot_required is False

    def test_work_edge_upsert_alias_endpoint_resolves_to_canonical_task(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-54", state="queued")
        seed_issue(database, "INFRA-55", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        alias_id = roadmap_node_id("phase-54")
        store.upsert_node(
            node_id=alias_id,
            project_key=PROJECT,
            title="Phase 54",
            issue_id="INFRA-54",
        )
        bind_node(
            database,
            node_id=alias_id,
            execution_node=issue_node_id("INFRA-54"),
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
        cursor = _projection_service(database).changes("0:").next_cursor

        store.upsert_edge(
            from_node=alias_id,
            to_node=issue_node_id("INFRA-55"),
            project_key=PROJECT,
            kind="prerequisite",
        )

        result = _projection_service(database).changes(cursor)
        assert issue_node_id("INFRA-54") in result.changed_task_ids
        assert alias_id not in result.changed_task_ids
        assert issue_node_id("INFRA-55") in result.changed_task_ids
        assert result.snapshot_required is False

    def test_work_edge_removal_reports_canonical_endpoints(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-56", state="queued")
        seed_issue(database, "INFRA-57", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        store.upsert_edge(
            from_node=issue_node_id("INFRA-56"),
            to_node=issue_node_id("INFRA-57"),
            project_key=PROJECT,
            kind="prerequisite",
        )
        # Drain the upsert's own change, so the assertion below isolates
        # the REMOVAL event's own resolution.
        caught_up = _projection_service(database).changes("0:")
        assert caught_up.snapshot_required is False

        store.remove_edge(
            from_node=issue_node_id("INFRA-56"),
            to_node=issue_node_id("INFRA-57"),
            kind="prerequisite",
        )

        result = _projection_service(database).changes(caught_up.next_cursor)
        assert PROJECT in result.changed_project_keys
        assert issue_node_id("INFRA-56") in result.changed_task_ids
        assert issue_node_id("INFRA-57") in result.changed_task_ids
        assert result.snapshot_required is False

    def test_work_edge_removal_of_absent_edge_is_a_zero_write_noop(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-58", state="queued")
        seed_issue(database, "INFRA-59", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        before = int(
            database.scalar("SELECT coalesce(max(sequence), 0) FROM events") or 0
        )

        store.remove_edge(
            from_node=issue_node_id("INFRA-58"),
            to_node=issue_node_id("INFRA-59"),
            kind="prerequisite",
        )

        after = int(
            database.scalar("SELECT coalesce(max(sequence), 0) FROM events") or 0
        )
        assert after == before

    def test_work_edge_removal_event_missing_project_key_is_inexact(
        self, database: Database
    ) -> None:
        # A defensively-malformed ``work_graph.edge_removed`` payload --
        # the real writer always reads the owning project BEFORE the
        # delete, in the same transaction, so this reproduces only the
        # pathological case where that read came back empty -- never
        # invents a project or task identity.
        events = EventStore(database)
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="work_graph.edge_removed",
                    aggregate_type="work_edge",
                    aggregate_id=(
                        f"{issue_node_id('INFRA-60')}->"
                        f"{issue_node_id('INFRA-61')}#prerequisite"
                    ),
                    payload={
                        "from_node": issue_node_id("INFRA-60"),
                        "to_node": issue_node_id("INFRA-61"),
                        "kind": "prerequisite",
                        "project_key": None,
                    },
                ),
            )

        result = _projection_service(database).changes("0:")
        assert result.changed_project_keys == ()
        assert result.changed_task_ids == ()
        assert result.snapshot_required is True


class TestProjectionWorkerGraphIndependence:
    """P4: the graph/selection read and the worker/occupancy read are
    independent -- a failure in one never discards or defaults the
    other, and never early-returns before the other is even read."""

    def test_graph_failure_leaves_worker_facts_exact(
        self, database: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seed_cell(database)
        seed_execution(database, session_id="session-1", child_id="child-a")

        def failing(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(remote_views, "graph_snapshot", failing)

        snapshot = _projection_service(database).snapshot(None)
        project = snapshot.projects[0]
        assert project.worker_count == 1
        assert len(project.workers) == 1
        assert project.workers[0].session_id == "session-1"
        assert project.tasks == ()
        assert project.edges == ()
        assert project.selected_task_ids == ()
        assert project.graph_wait_reason is None
        assert any(item.startswith("graph_error:") for item in project.unavailable)

    def test_worker_read_failure_leaves_graph_facts_exact(
        self, database: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seed_issue(database, "INFRA-23", state="queued")

        def failing(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(remote_views, "active_workers", failing)

        snapshot = _projection_service(database).snapshot(None)
        project = snapshot.projects[0]
        assert project.worker_count is None
        assert project.workers == ()
        assert len(project.tasks) == 1
        assert any(
            item.startswith("workers_unavailable:") for item in project.unavailable
        )

    def test_per_session_detail_failure_leaves_graph_facts_exact(
        self, database: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # P2 correction c826b827: ``_worker_view``/``_session_issue_ids``
        # used to run in the ``else`` branch, OUTSIDE the occupancy
        # try/except -- a failure reading PER-SESSION detail (after
        # ``active_workers`` itself succeeded) escaped this method
        # entirely, past the route boundary, discarding this project's
        # (and every OTHER project's, in the same snapshot) otherwise
        # valid graph/task facts as a 503.
        seed_issue(database, "INFRA-90", state="queued")
        seed_cell(database)
        seed_execution(database, session_id="session-1", child_id="child-a")

        def failing(self, snap, *, cell_id, live_executions):
            raise RuntimeError("boom")

        monkeypatch.setattr(
            DatabaseProjectionSource, "_session_issue_ids", failing
        )

        snapshot = _projection_service(database).snapshot(None)
        project = snapshot.projects[0]
        assert project.worker_count is None
        assert project.workers == ()
        assert len(project.tasks) == 1
        assert project.unavailable == ("workers_unavailable:RuntimeError",)


class TestProjectionParentage:
    """P5: parentage is collected across the WHOLE alias group, never
    the first row found."""

    def test_two_aliases_with_different_parents_report_ambiguous(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-24", state="queued")
        seed_issue(database, "INFRA-25", state="queued")
        seed_issue(database, "INFRA-26", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        alias_a = roadmap_node_id("alias-a")
        alias_b = roadmap_node_id("alias-b")
        store.upsert_node(
            node_id=alias_a, project_key=PROJECT, title="Alias A", issue_id="INFRA-24"
        )
        store.upsert_node(
            node_id=alias_b, project_key=PROJECT, title="Alias B", issue_id="INFRA-24"
        )
        for alias in (alias_a, alias_b):
            bind_node(
                database,
                node_id=alias,
                execution_node=issue_node_id("INFRA-24"),
                completion={"kind": "manual"},
                expected_revision=0,
                now=NOW,
            )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'parent', ?)",
                (alias_a, issue_node_id("INFRA-25"), PROJECT, NOW.isoformat()),
            )
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'parent', ?)",
                (alias_b, issue_node_id("INFRA-26"), PROJECT, NOW.isoformat()),
            )

        snapshot = _projection_service(database).snapshot(None)
        tasks_by_id = {task.task_id: task for task in snapshot.projects[0].tasks}
        task = tasks_by_id[issue_node_id("INFRA-24")]
        assert task.parentage == "ambiguous"
        assert task.parent_task_id is None
        assert task.parent_task_ids == tuple(
            sorted((issue_node_id("INFRA-25"), issue_node_id("INFRA-26")))
        )

    def test_ambiguous_parentage_is_independent_of_alias_insertion_order(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-24", state="queued")
        seed_issue(database, "INFRA-25", state="queued")
        seed_issue(database, "INFRA-26", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        alias_a = roadmap_node_id("alias-a")
        alias_b = roadmap_node_id("alias-b")
        # Reversed relative to the previous test: alias B is created,
        # bound, and edged before alias A.
        store.upsert_node(
            node_id=alias_b, project_key=PROJECT, title="Alias B", issue_id="INFRA-24"
        )
        store.upsert_node(
            node_id=alias_a, project_key=PROJECT, title="Alias A", issue_id="INFRA-24"
        )
        bind_node(
            database,
            node_id=alias_b,
            execution_node=issue_node_id("INFRA-24"),
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
        bind_node(
            database,
            node_id=alias_a,
            execution_node=issue_node_id("INFRA-24"),
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'parent', ?)",
                (alias_b, issue_node_id("INFRA-26"), PROJECT, NOW.isoformat()),
            )
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'parent', ?)",
                (alias_a, issue_node_id("INFRA-25"), PROJECT, NOW.isoformat()),
            )

        snapshot = _projection_service(database).snapshot(None)
        tasks_by_id = {task.task_id: task for task in snapshot.projects[0].tasks}
        task = tasks_by_id[issue_node_id("INFRA-24")]
        assert task.parentage == "ambiguous"
        assert task.parent_task_id is None
        assert task.parent_task_ids == tuple(
            sorted((issue_node_id("INFRA-25"), issue_node_id("INFRA-26")))
        )

    def test_duplicate_aliases_naming_the_same_parent_is_exact(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-27", state="queued")
        seed_issue(database, "INFRA-28", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        alias_a = roadmap_node_id("dup-a")
        alias_b = roadmap_node_id("dup-b")
        store.upsert_node(
            node_id=alias_a, project_key=PROJECT, title="Dup A", issue_id="INFRA-27"
        )
        store.upsert_node(
            node_id=alias_b, project_key=PROJECT, title="Dup B", issue_id="INFRA-27"
        )
        for alias in (alias_a, alias_b):
            bind_node(
                database,
                node_id=alias,
                execution_node=issue_node_id("INFRA-27"),
                completion={"kind": "manual"},
                expected_revision=0,
                now=NOW,
            )
        with database.transaction() as connection:
            for alias in (alias_a, alias_b):
                connection.execute(
                    "INSERT INTO work_edges "
                    "(from_node, to_node, project_key, kind, created_at) "
                    "VALUES (?, ?, ?, 'parent', ?)",
                    (alias, issue_node_id("INFRA-28"), PROJECT, NOW.isoformat()),
                )

        snapshot = _projection_service(database).snapshot(None)
        tasks_by_id = {task.task_id: task for task in snapshot.projects[0].tasks}
        task = tasks_by_id[issue_node_id("INFRA-27")]
        assert task.parentage == "exact"
        assert task.parent_task_id == issue_node_id("INFRA-28")
        assert task.parent_task_ids == (issue_node_id("INFRA-28"),)

    def test_no_parent_edge_reports_none(self, database: Database) -> None:
        seed_issue(database, "INFRA-29", state="queued")
        snapshot = _projection_service(database).snapshot(None)
        task = snapshot.projects[0].tasks[0]
        assert task.parentage == "none"
        assert task.parent_task_id is None
        assert task.parent_task_ids == ()

    def test_parent_alias_that_collapses_resolves_to_canonical_id(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-30", state="queued")
        seed_issue(database, "INFRA-31", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        child = roadmap_node_id("child")
        parent_alias = roadmap_node_id("parent-alias")
        store.upsert_node(
            node_id=child, project_key=PROJECT, title="Child", issue_id="INFRA-30"
        )
        store.upsert_node(
            node_id=parent_alias,
            project_key=PROJECT,
            title="Parent alias",
            issue_id="INFRA-31",
        )
        bind_node(
            database,
            node_id=child,
            execution_node=issue_node_id("INFRA-30"),
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
        bind_node(
            database,
            node_id=parent_alias,
            execution_node=issue_node_id("INFRA-31"),
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES (?, ?, ?, 'parent', ?)",
                (child, parent_alias, PROJECT, NOW.isoformat()),
            )

        snapshot = _projection_service(database).snapshot(None)
        tasks_by_id = {task.task_id: task for task in snapshot.projects[0].tasks}
        task = tasks_by_id[issue_node_id("INFRA-30")]
        assert task.parentage == "exact"
        assert task.parent_task_id == issue_node_id("INFRA-31")

    def test_prerequisite_edges_unchanged_by_parentage_fix(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-32", state="in_development")
        seed_packet(
            database,
            "dep-packet-32",
            issue_id="INFRA-32",
            state="planned",
            allowed_files=["src/dep.py"],
        )
        seed_packet(
            database,
            "packet-32",
            issue_id="INFRA-32",
            state="planned",
            allowed_files=["src/b.py"],
            depends_on=["dep-packet-32"],
        )
        snapshot = _projection_service(database).snapshot(None)
        tasks_by_id = {task.task_id: task for task in snapshot.projects[0].tasks}
        task = tasks_by_id[packet_node_id("packet-32")]
        assert task.prerequisites == (packet_node_id("dep-packet-32"),)


class TestProjectionRedaction:
    def test_suspect_title_is_redacted_not_failed(self, database: Database) -> None:
        seed_issue(database, "INFRA-1", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        roadmap_id = roadmap_node_id("leaky")
        store.upsert_node(
            node_id=roadmap_id, project_key=PROJECT, title="token=abc123DEF"
        )

        observer = RecordingObserver()
        snapshot = _projection_service(database, observe=observer).snapshot(None)
        tasks_by_id = {task.task_id: task for task in snapshot.projects[0].tasks}
        task = tasks_by_id[roadmap_id]
        assert task.title == REDACTED_PLACEHOLDER
        serialized = json.dumps(snapshot.model_dump())
        assert "abc123DEF" not in serialized
        assert any(call["field"] == "title" for call in observer.calls)

    def test_rendering_twice_redacts_both_times_and_never_mutates_the_journal(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        roadmap_id = roadmap_node_id("leaky")
        store.upsert_node(
            node_id=roadmap_id, project_key=PROJECT, title="token=abc123DEF"
        )

        before_sequence = int(
            database.scalar("SELECT coalesce(max(sequence), 0) FROM events") or 0
        )
        before_count = int(database.scalar("SELECT count(*) FROM events") or 0)

        observer = RecordingObserver()
        service = _projection_service(database, observe=observer)
        first = service.snapshot(None)
        second = service.snapshot(None)

        after_sequence = int(
            database.scalar("SELECT coalesce(max(sequence), 0) FROM events") or 0
        )
        after_count = int(database.scalar("SELECT count(*) FROM events") or 0)

        first_task = {task.task_id: task for task in first.projects[0].tasks}[
            roadmap_id
        ]
        second_task = {task.task_id: task for task in second.projects[0].tasks}[
            roadmap_id
        ]
        assert first_task.title == REDACTED_PLACEHOLDER
        assert second_task.title == REDACTED_PLACEHOLDER
        assert after_sequence == before_sequence
        assert after_count == before_count
        assert first.revision == before_sequence
        assert second.revision == before_sequence
        assert len(observer.calls) >= 2

    def test_raising_observer_still_redacts_and_never_writes(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        roadmap_id = roadmap_node_id("leaky")
        store.upsert_node(
            node_id=roadmap_id, project_key=PROJECT, title="token=abc123DEF"
        )

        before_count = int(database.scalar("SELECT count(*) FROM events") or 0)
        observer = RecordingObserver(raise_on_call=True)
        snapshot = _projection_service(database, observe=observer).snapshot(None)
        after_count = int(database.scalar("SELECT count(*) FROM events") or 0)

        tasks_by_id = {task.task_id: task for task in snapshot.projects[0].tasks}
        assert tasks_by_id[roadmap_id].title == REDACTED_PLACEHOLDER
        assert after_count == before_count
        assert observer.calls

    def test_audit_compatibility_path_still_appends_the_legacy_event(
        self, database: Database
    ) -> None:
        seed_issue(database, "INFRA-1", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        roadmap_id = roadmap_node_id("leaky")
        store.upsert_node(
            node_id=roadmap_id, project_key=PROJECT, title="token=abc123DEF"
        )

        sink = FakeAuditSink()
        service = ProjectionViewService(_projection_source(database), sink)
        snapshot = service.snapshot(None)
        tasks_by_id = {task.task_id: task for task in snapshot.projects[0].tasks}
        assert tasks_by_id[roadmap_id].title == REDACTED_PLACEHOLDER
        assert any(
            event.event_type == "redaction_applied"
            and event.payload["field"] == "title"
            for event in sink.events
        )


class TestProjectionDurableProjectPause:
    """INFRA-410 (INFRA-379 finding F2): ``project_pauses`` was read by
    the dispatch planner, ``lead_wakes`` and the CLI but not by the
    projection, so a paused project's queued work was still reported
    ``dispatch_eligible`` and still listed in ``selected_task_ids``
    while no dispatcher would ever take it. The pause is now read at
    the SAME ``read_snapshot`` cut everything else in this view comes
    from -- through ``graph_snapshot`` itself, not a second reader.
    """

    def test_a_paused_project_reports_the_pause_and_selects_nothing(
        self, database: Database
    ) -> None:
        from hermes_orchestrator.project_pauses import ProjectPauses

        seed_issue(database, "INFRA-23", state="queued")

        unpaused = _projection_service(database).snapshot(None).projects[0]
        assert unpaused.selected_task_ids == (issue_node_id("INFRA-23"),)
        assert unpaused.graph_wait_reason is None
        assert unpaused.tasks[0].dispatch_eligible is True

        pause = ProjectPauses(database, events=EventStore(database)).pause(
            PROJECT, reason="operator wind-down", actor="operator:jesse"
        )

        project = _projection_service(database).snapshot(None).projects[0]

        assert project.graph_wait_reason == pause.describe()
        assert project.graph_wait_reason.startswith("paused (")
        assert "operator wind-down" in project.graph_wait_reason
        assert "operator:jesse" in project.graph_wait_reason
        assert pause.paused_at in project.graph_wait_reason
        assert project.selected_task_ids == ()
        assert [task.task_id for task in project.tasks if task.dispatch_eligible] == []
        # The task is still THERE, with the pause as its readiness
        # reason -- a paused project is not an empty one.
        assert [task.task_id for task in project.tasks] == [
            issue_node_id("INFRA-23")
        ]
        assert project.tasks[0].readiness_reason == pause.describe()
        assert project.unavailable == ()

    def test_only_the_paused_project_is_held_in_one_snapshot(
        self, database: Database
    ) -> None:
        from hermes_orchestrator.project_pauses import ProjectPauses

        seed_issue(database, "INFRA-23", state="queued")
        seed_issue(database, "OTHER-1", state="queued", project_key="other")
        ProjectPauses(database, events=EventStore(database)).pause(
            PROJECT, reason="operator wind-down", actor="operator:jesse"
        )

        snapshot = _projection_service(
            database, project_keys=(PROJECT, "other")
        ).snapshot(None)

        by_key = {project.project_key: project for project in snapshot.projects}
        assert by_key[PROJECT].selected_task_ids == ()
        assert by_key[PROJECT].graph_wait_reason.startswith("paused (")
        assert by_key["other"].selected_task_ids == (issue_node_id("OTHER-1"),)
        assert by_key["other"].graph_wait_reason is None

    def test_resuming_restores_the_projection(self, database: Database) -> None:
        from hermes_orchestrator.project_pauses import ProjectPauses

        seed_issue(database, "INFRA-23", state="queued")
        pauses = ProjectPauses(database, events=EventStore(database))
        pauses.pause(PROJECT, reason="operator wind-down", actor="operator:jesse")
        assert (
            _projection_service(database).snapshot(None).projects[0].selected_task_ids
            == ()
        )

        pauses.resume(PROJECT, actor="operator:jesse")

        project = _projection_service(database).snapshot(None).projects[0]
        assert project.graph_wait_reason is None
        assert project.selected_task_ids == (issue_node_id("INFRA-23"),)
        assert project.tasks[0].dispatch_eligible is True
        assert project.tasks[0].readiness_reason is None


class TestProjectionCancellation:
    """INFRA-609: a cancelled task carries why it was cancelled and what
    replaced it, so the console can list it outside the graph."""

    def test_cancelled_tasks_carry_reason_replacement_and_note(
        self, database: Database
    ) -> None:
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        carrier = roadmap_node_id("live-carrier")
        duplicate = roadmap_node_id("dup-work")
        legacy = roadmap_node_id("legacy-work")
        store.upsert_node(node_id=carrier, project_key=PROJECT, title="Live carrier")
        store.upsert_node(node_id=duplicate, project_key=PROJECT, title="Dup work")
        store.set_state(
            duplicate,
            "cancelled",
            cancel_reason="duplicate",
            replaced_by=carrier,
        )
        store.upsert_node(
            node_id=legacy,
            project_key=PROJECT,
            title="Legacy work",
            state="cancelled",
            parked_reason="Duplicate of INFRA-7 (closed in Linear)",
        )

        tasks = {
            task.task_id: task
            for task in _projection_service(database).snapshot(None).projects[0].tasks
        }
        assert tasks[carrier].cancellation is None
        recorded = tasks[duplicate].cancellation
        assert recorded is not None
        assert str(recorded.pop("cancelled_at")).startswith("2026-09-07")
        assert recorded == {
            "reason": "duplicate",
            "reason_recorded": True,
            "replaced_by": carrier,
            "note": None,
        }
        inferred = tasks[legacy].cancellation
        assert inferred is not None
        assert inferred["reason"] == "duplicate"
        assert inferred["reason_recorded"] is False
        assert inferred["replaced_by"] == "INFRA-7"
        assert inferred["note"] == "Duplicate of INFRA-7 (closed in Linear)"

    def test_a_rejected_packet_reads_as_obsolete_with_its_parked_reason(
        self, database: Database
    ) -> None:
        """INFRA-609 correction c6ba8c7a packet 3: a task the graph
        projects as cancelled with no roadmap record -- a rejected packet,
        or unstarted work on a done issue -- still says why: obsolete,
        not recorded, with its own parked reason as the note."""

        seed_issue(database, "INFRA-6090", state="in_development")
        seed_packet(database, "pkt-rejected", issue_id="INFRA-6090", state="rejected")
        seed_issue(database, "INFRA-6091", state="done")
        seed_packet(database, "pkt-orphaned", issue_id="INFRA-6091", state="planned")

        tasks = {
            task.task_id: task
            for task in _projection_service(database).snapshot(None).projects[0].tasks
        }
        for packet_id in ("pkt-rejected", "pkt-orphaned"):
            task = tasks[packet_node_id(packet_id)]
            assert task.state == "cancelled"
            assert task.cancellation is not None
            assert task.cancellation["reason"] == "obsolete"
            assert task.cancellation["reason_recorded"] is False
            assert task.cancellation["replaced_by"] is None
            assert task.cancellation["cancelled_at"] is None
            assert task.cancellation["note"]
            assert task.cancellation["note"] == task.readiness_reason
        assert tasks[packet_node_id("pkt-orphaned")].cancellation["note"] == (
            "obsolete: issue INFRA-6091 is done"
        )

    def test_a_secret_shaped_cancellation_note_is_redacted(
        self, database: Database
    ) -> None:
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
        planted = roadmap_node_id("planted-note")
        store.upsert_node(node_id=planted, project_key=PROJECT, title="Planted")
        store.set_state(
            planted,
            "cancelled",
            reason="dropped; token=abc123DEF pasted by mistake",
            cancel_reason="obsolete",
        )

        observer = RecordingObserver()
        project = (
            _projection_service(database, observe=observer).snapshot(None).projects[0]
        )

        (task,) = [task for task in project.tasks if task.task_id == planted]
        assert task.cancellation is not None
        assert task.cancellation["reason"] == "obsolete"
        assert task.cancellation["note"] == REDACTED_PLACEHOLDER
        assert "abc123DEF" not in json.dumps(project.model_dump(mode="json"))
        assert [call["field"] for call in observer.calls] == ["cancellation_note"]
        assert "abc123DEF" not in json.dumps(observer.calls)
