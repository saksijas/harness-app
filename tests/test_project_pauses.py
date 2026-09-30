"""Durable operator pauses that hold a project's admitted work (INFRA-234)."""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_pauses import (
    PROJECT_PATH_PAUSE_ACTOR,
    ProjectPause,
    ProjectPauses,
)

NOW = datetime(2026, 9, 3, 12, tzinfo=UTC)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def pauses(database: Database) -> ProjectPauses:
    return ProjectPauses(database, events=EventStore(database), now=lambda: NOW)


@pytest.fixture
def ticking_pauses(database: Database) -> ProjectPauses:
    # A monotonically increasing clock so ``active()``'s ``paused_at``
    # ordering is deterministic across multiple pauses in one test.
    counter = itertools.count()
    return ProjectPauses(
        database,
        events=EventStore(database),
        now=lambda: NOW + timedelta(seconds=next(counter)),
    )


def _event_count(database: Database, event_type: str) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ?", (event_type,)
        )
    )


def _row_count(database: Database) -> int:
    return int(database.scalar("SELECT COUNT(*) FROM project_pauses"))


def test_pause_creates_one_row_and_one_event(
    database: Database, pauses: ProjectPauses
) -> None:
    pause = pauses.pause("demo", reason="incident", actor="operator")

    assert pause == ProjectPause(
        project_key="demo",
        reason="incident",
        actor="operator",
        paused_at=NOW.isoformat(),
    )
    assert _row_count(database) == 1
    assert _event_count(database, "project.paused") == 1


def test_second_pause_is_idempotent_with_no_second_event(
    database: Database, pauses: ProjectPauses
) -> None:
    first = pauses.pause("demo", reason="incident", actor="operator")
    second = pauses.pause("demo", reason="different reason", actor="someone-else")

    assert second == first
    assert _row_count(database) == 1
    assert _event_count(database, "project.paused") == 1


def test_pause_takes_over_an_existing_daemon_path_pause(
    database: Database, pauses: ProjectPauses
) -> None:
    """INFRA-591: a daemon path pause (actor
    :data:`PROJECT_PATH_PAUSE_ACTOR`) is the one row a DIFFERENT actor's
    pause rewrites in place -- exactly the CLI ``pause`` intent
    (``cli.py``'s ``pause_project``) and the remote console's handler
    both call through :meth:`ProjectPauses.pause`. Without this the row
    stayed attributed to the daemon and the next path-return tick lifted
    it out from under the operator."""

    daemon = pauses.pause(
        "demo", reason="project_path_missing: gone", actor=PROJECT_PATH_PAUSE_ACTOR
    )
    assert daemon.actor == PROJECT_PATH_PAUSE_ACTOR

    taken_over = pauses.pause("demo", reason="incident", actor="operator")

    assert taken_over == ProjectPause(
        project_key="demo",
        reason="incident",
        actor="operator",
        paused_at=NOW.isoformat(),
    )
    assert _row_count(database) == 1
    assert _event_count(database, "project.paused") == 2


def test_pause_stays_idempotent_between_two_non_daemon_pauses(
    database: Database, pauses: ProjectPauses
) -> None:
    """The takeover is specific to the daemon's own actor -- two
    ordinary pauses (an operator, then a different operator, or an
    archive) still fold into the existing row exactly as before."""

    first = pauses.pause("demo", reason="incident", actor="operator")
    second = pauses.pause("demo", reason="archived", actor="archivist")

    assert second == first
    assert _row_count(database) == 1
    assert _event_count(database, "project.paused") == 1


def test_resume_deletes_and_journals_exactly_once(
    database: Database, pauses: ProjectPauses
) -> None:
    pauses.pause("demo", reason="incident", actor="operator")

    resumed = pauses.resume("demo", actor="operator")

    assert resumed == ProjectPause(
        project_key="demo",
        reason="incident",
        actor="operator",
        paused_at=NOW.isoformat(),
    )
    assert _row_count(database) == 0
    assert _event_count(database, "project.resumed") == 1

    # A second resume of the now-unpaused project changes nothing.
    again = pauses.resume("demo", actor="operator")
    assert again is None
    assert _row_count(database) == 0
    assert _event_count(database, "project.resumed") == 1


def test_resume_when_not_paused_returns_none_and_journals_nothing(
    database: Database, pauses: ProjectPauses
) -> None:
    resumed = pauses.resume("demo", actor="operator")

    assert resumed is None
    assert _row_count(database) == 0
    assert _event_count(database, "project.resumed") == 0


@pytest.mark.parametrize(
    "project_key,reason,actor",
    [
        ("", "incident", "operator"),
        ("demo", "", "operator"),
        ("demo", "incident", ""),
        ("   ", "incident", "operator"),
    ],
)
def test_pause_refuses_blank_fields(
    pauses: ProjectPauses, project_key: str, reason: str, actor: str
) -> None:
    with pytest.raises(ValueError):
        pauses.pause(project_key, reason=reason, actor=actor)


@pytest.mark.parametrize(
    "project_key,actor",
    [
        ("", "operator"),
        ("demo", ""),
        ("   ", "operator"),
    ],
)
def test_resume_refuses_blank_fields(
    pauses: ProjectPauses, project_key: str, actor: str
) -> None:
    with pytest.raises(ValueError):
        pauses.resume(project_key, actor=actor)


def test_active_and_paused_projects_shapes(ticking_pauses: ProjectPauses) -> None:
    pauses = ticking_pauses
    assert pauses.active() == []
    assert pauses.paused_projects() == frozenset()
    assert pauses.is_paused("demo") is False

    pauses.pause("demo", reason="incident", actor="operator")
    pauses.pause("other", reason="maintenance", actor="operator")

    assert pauses.is_paused("demo") is True
    assert pauses.paused_projects() == frozenset({"demo", "other"})
    active = pauses.active()
    assert [pause.project_key for pause in active] == ["demo", "other"]
    assert all(isinstance(pause, ProjectPause) for pause in active)

    pauses.resume("demo", actor="operator")
    assert pauses.paused_projects() == frozenset({"other"})
    assert pauses.is_paused("demo") is False
