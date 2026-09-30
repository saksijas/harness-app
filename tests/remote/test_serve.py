"""Unit coverage for ``remote.serve._retry_handler`` (INFRA-349 correction
b1fa03ad).

The console-level confirmation-flow regression suite
(``tests/deploy/test_serve_console.py``) exercises retry end to end
through HTTP; these tests isolate the handler itself against a real
``QueueService``/``Database`` so the work-graph-authoritative decision
-- never the historical ``admitted_issues.dependency_ready`` column --
is provable without that scaffolding.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_work_graph import (
    WorkGraphStore,
    issue_node_id,
    roadmap_node_id,
)
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.remote.serve import _retry_handler


@dataclass
class _RetryCommand:
    issue_id: str


@pytest.fixture
def database(tmp_path: Path):
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def queue(database: Database) -> QueueService:
    return QueueService(
        database=database, events=EventStore(database), registered_projects={"demo"}
    )


def _admit(queue: QueueService, issue_id: str) -> None:
    queue.admit(
        AdmissionRequest(
            issue_id=issue_id,
            project_key="demo",
            linear_priority=2,
            admitted_by="operator",
            instruction_id=f"chat-{issue_id}",
        )
    )


def _clear_dependency_ready(database: Database, issue_id: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET dependency_ready = 0 WHERE issue_id = ?",
            (issue_id,),
        )


def _block_in_the_graph(database: Database, issue_id: str) -> None:
    """Bind ISSUE_ID to an undone roadmap node -- a genuine, graph-real
    unresolved prerequisite, as opposed to the historical column."""

    store = WorkGraphStore(database, events=EventStore(database))
    roadmap_id = roadmap_node_id(f"phase-{issue_id}")
    store.upsert_node(node_id=roadmap_id, project_key="demo", title="Phase")
    store.upsert_edge(
        from_node=roadmap_id, to_node=issue_node_id(issue_id), project_key="demo"
    )


def _events(database: Database, event_type: str, issue_id: str) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ? AND aggregate_id = ?",
            (event_type, issue_id),
        )
    )


def test_retry_requeues_a_blocked_issue(
    queue: QueueService, database: Database
) -> None:
    _admit(queue, "ENG-1")
    queue.transition("ENG-1", IssueState.BLOCKED, actor="op", reason="dep")
    retry = _retry_handler(queue)

    result = retry(_RetryCommand(issue_id="ENG-1"))

    assert result == {"issue_id": "ENG-1", "state": "queued"}
    assert queue.get("ENG-1").state is IssueState.QUEUED


@pytest.mark.parametrize("historical_column", [0, 1])
def test_retry_of_a_queued_graph_ready_issue_is_refused_and_untouched(
    queue: QueueService, database: Database, historical_column: int
) -> None:
    """INFRA-349 correction b1fa03ad: a queued issue is never a retry
    target -- retry only requeues a paused/blocked issue, and whether a
    queued row dispatches next is the work graph's decision alone. The
    refusal is identical regardless of what the historical column holds,
    and the row is left exactly as seeded."""

    _admit(queue, "ENG-2")
    if historical_column == 0:
        _clear_dependency_ready(database, "ENG-2")
    retry = _retry_handler(queue)

    with pytest.raises(ValueError, match="retry_not_applicable"):
        retry(_RetryCommand(issue_id="ENG-2"))

    assert queue.get("ENG-2").state is IssueState.QUEUED
    # Never written, never journaled -- the column is exactly as seeded.
    assert queue.get("ENG-2").dependency_ready is (historical_column == 1)
    assert _events(database, "issue.dependency_ready", "ENG-2") == 0


@pytest.mark.parametrize("historical_column", [0, 1])
def test_retry_of_a_queued_issue_with_a_genuine_unresolved_prerequisite_is_refused(
    queue: QueueService, database: Database, historical_column: int
) -> None:
    """The mirror case: a real graph block refuses retry no matter what
    the historical column says -- applicability is never inferred from
    whether that stale column was repairable."""

    _admit(queue, "ENG-3")
    _block_in_the_graph(database, "ENG-3")
    if historical_column == 0:
        _clear_dependency_ready(database, "ENG-3")
    before = database.execute(
        "SELECT state, dependency_ready, updated_at FROM admitted_issues "
        "WHERE issue_id = ?",
        ("ENG-3",),
    ).fetchone()
    retry = _retry_handler(queue)

    with pytest.raises(ValueError, match="retry_not_applicable"):
        retry(_RetryCommand(issue_id="ENG-3"))

    after = database.execute(
        "SELECT state, dependency_ready, updated_at FROM admitted_issues "
        "WHERE issue_id = ?",
        ("ENG-3",),
    ).fetchone()
    assert tuple(after) == tuple(before)
    assert _events(database, "issue.dependency_ready", "ENG-3") == 0


def test_retry_of_a_non_retryable_non_queued_state_is_refused(
    queue: QueueService, database: Database
) -> None:
    _admit(queue, "ENG-4")
    queue.transition("ENG-4", IssueState.DONE, actor="worker", reason="completed")
    retry = _retry_handler(queue)

    with pytest.raises(ValueError, match="retry_not_applicable"):
        retry(_RetryCommand(issue_id="ENG-4"))

    assert queue.get("ENG-4").state is IssueState.DONE


def test_retry_never_writes_or_journals_the_historical_column_across_every_path(
    queue: QueueService, database: Database
) -> None:
    """Static-ish runtime guard scoped to this handler: whichever branch
    retry takes, ``admitted_issues.dependency_ready`` never changes and
    ``issue.dependency_ready`` is never journaled."""

    _admit(queue, "ENG-5")
    queue.transition("ENG-5", IssueState.BLOCKED, actor="op", reason="dep")
    _admit(queue, "ENG-6")
    _admit(queue, "ENG-7")
    _block_in_the_graph(database, "ENG-7")
    retry = _retry_handler(queue)

    retry(_RetryCommand(issue_id="ENG-5"))
    with pytest.raises(ValueError):  # queued: never a retry target
        retry(_RetryCommand(issue_id="ENG-6"))
    with pytest.raises(ValueError):
        retry(_RetryCommand(issue_id="ENG-7"))

    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'issue.dependency_ready'"
        )
        == 0
    )


# -- INFRA-386 S3: _cleanup_handler keeps the strict operator path -------
#
# The daemon tick and the ``hermes-command`` ``request_cleanup`` handler
# (``cli.py``) now enqueue a durable cleanup request and run the bounded
# ``WorktreeCustodian.reclaim_requested`` (S1) instead of calling the
# legacy ``reclaim_completed`` sweep directly. The remote console's own
# ``request_cleanup`` intent is deliberately left untouched here: it is
# the operator-facing, fail-closed action (INFRA-234) built entirely on
# already-durable remote proof, with no automatic retry semantics of its
# own, so these tests lock in that ``reclaim_completed_strict`` is still
# exactly what it calls.


@dataclass
class _CleanupCommand:
    project_key: str


class _FakeStrictCustodian:
    def __init__(
        self, result: dict[str, object] | None = None, *, blocked: bool = False
    ) -> None:
        self.result = result if result is not None else {"reclaimed": [], "skipped": []}
        self.blocked = blocked
        self.calls: list[tuple[str, frozenset[str]]] = []

    def reclaim_completed_strict(
        self, project_key: str, completed_issue_ids: set[str]
    ) -> dict[str, object]:
        self.calls.append((project_key, frozenset(completed_issue_ids)))
        if self.blocked:
            from hermes_orchestrator.worktrees import CleanupBlocked

            raise CleanupBlocked("dirty")
        return self.result


def test_cleanup_handler_refuses_with_no_custodian() -> None:
    from hermes_orchestrator.remote.serve import _cleanup_handler

    handler = _cleanup_handler(database=None, custodian=None)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="cleanup_unavailable"):
        handler(_CleanupCommand(project_key="demo"))


def test_cleanup_handler_calls_reclaim_completed_strict_for_done_issues(
    queue: QueueService, database: Database
) -> None:
    from hermes_orchestrator.remote.serve import _cleanup_handler

    _admit(queue, "ENG-8")
    queue.transition("ENG-8", IssueState.DONE, actor="worker", reason="merged")
    _admit(queue, "ENG-9")
    fake = _FakeStrictCustodian(result={"reclaimed": ["ENG-8"], "skipped": []})
    handler = _cleanup_handler(database=database, custodian=fake)

    result = handler(_CleanupCommand(project_key="demo"))

    assert result == {"reclaimed": ["ENG-8"], "skipped": []}
    assert fake.calls == [("demo", frozenset({"ENG-8"}))]


def test_cleanup_handler_maps_cleanup_blocked_to_sanitized_refusal(
    queue: QueueService, database: Database
) -> None:
    from hermes_orchestrator.remote.serve import _cleanup_handler

    _admit(queue, "ENG-10")
    queue.transition("ENG-10", IssueState.DONE, actor="worker", reason="merged")
    fake = _FakeStrictCustodian(blocked=True)
    handler = _cleanup_handler(database=database, custodian=fake)

    with pytest.raises(ValueError, match="cleanup_blocked"):
        handler(_CleanupCommand(project_key="demo"))


@dataclass
class _PauseCommand:
    project_key: str
    reason: str
    requested_by: str | None = None


@dataclass
class _ResumeCommand:
    project_key: str
    requested_by: str | None = None


def _pause_actors(database: Database, event_type: str) -> list[str]:
    return [
        str(row["actor"])
        for row in database.execute(
            "SELECT actor FROM events WHERE event_type = ? "
            "ORDER BY occurred_at, event_id",
            (event_type,),
        ).fetchall()
    ]


def test_the_console_pause_and_resume_record_the_requester_named(
    database: Database,
) -> None:
    """INFRA-410 second critique: ``resume`` carries the same optional
    ``requested_by`` as ``pause`` on this transport too, so a hold
    raised by the Coordinator can say who lifted it. Omitted, each
    handler keeps this surface's unchanged default,
    ``remote-operator``."""

    from hermes_orchestrator.project_pauses import ProjectPauses
    from hermes_orchestrator.remote.serve import _pause_handler, _resume_handler

    pauses = ProjectPauses(database, events=EventStore(database))
    pause = _pause_handler(pauses)
    resume = _resume_handler(pauses)

    assert pause(
        _PauseCommand("demo", "wind-down", "coordinator")
    )["actor"] == "coordinator"
    # The cleared row is the pause that was lifted, not the lifter --
    # critique MINOR-3: the lifter is named beside it, so a reader of
    # this response cannot attribute the resume to the pauser.
    lifted = resume(_ResumeCommand("demo", "operator:jesse"))
    assert lifted["actor"] == "coordinator"
    assert lifted["resumed_by"] == "operator:jesse"

    assert pause(_PauseCommand("demo", "wind-down"))["actor"] == "remote-operator"
    assert resume(_ResumeCommand("demo"))["actor"] == "remote-operator"

    assert _pause_actors(database, "project.paused") == [
        "coordinator",
        "remote-operator",
    ]
    assert _pause_actors(database, "project.resumed") == [
        "operator:jesse",
        "remote-operator",
    ]
