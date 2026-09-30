"""Dispatch-window latency and attribution ledger tests (INFRA-253)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.dispatch_metrics import DispatchMetrics
from hermes_orchestrator.events import EventStore

SESSION = "11111111-2222-4333-8444-555555555555"
START = datetime(2026, 8, 30, 12, tzinfo=UTC)


class Clock:
    """An injectable, manually-advanced ``now`` for deterministic latency."""

    def __init__(self, start: datetime) -> None:
        self.value = start

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value = self.value + timedelta(seconds=seconds)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def clock() -> Clock:
    return Clock(START)


@pytest.fixture
def metrics(database: Database, clock: Clock) -> DispatchMetrics:
    return DispatchMetrics(database, events=EventStore(database), now=clock)


def open_close(
    metrics: DispatchMetrics,
    clock: Clock,
    *,
    cell_id: str,
    latency_seconds: float,
    project_key: str = "demo",
) -> None:
    """Open a window for ``cell_id`` and close it exactly
    ``latency_seconds`` later, on a fresh clock tick each time."""

    metrics.open_window(
        project_key=project_key,
        cell_id=cell_id,
        session_id=SESSION,
        opened_by="child.completed",
    )
    clock.advance(latency_seconds)
    metrics.close_window(cell_id=cell_id, closed_by="packet.reserved")


class TestOpenWindow:
    def test_opens_a_window_with_the_given_fields(
        self, metrics: DispatchMetrics
    ) -> None:
        window = metrics.open_window(
            project_key="demo",
            cell_id="cell-a",
            session_id=SESSION,
            opened_by="child.completed",
            opened_ref="packet-1",
        )

        assert window.project_key == "demo"
        assert window.cell_id == "cell-a"
        assert window.session_id == SESSION
        assert window.opened_by == "child.completed"
        assert window.opened_ref == "packet-1"
        assert window.opened_at == START.isoformat()
        assert window.is_open
        assert window.closed_at is None
        assert window.nudges == 0
        assert window.conflicts == 0
        assert window.rework == 0

    def test_is_idempotent_per_cell(
        self, metrics: DispatchMetrics, database: Database
    ) -> None:
        first = metrics.open_window(
            project_key="demo",
            cell_id="cell-a",
            session_id=SESSION,
            opened_by="child.completed",
        )
        second = metrics.open_window(
            project_key="demo",
            cell_id="cell-a",
            session_id=SESSION,
            opened_by="packet.accepted",
            opened_ref="ignored",
        )

        assert second == first
        assert second.opened_by == "child.completed"

        events = EventStore(database).list_after(0)
        opened_events = [
            e for e in events if e.event_type == "dispatch_window.opened"
        ]
        assert len(opened_events) == 1

    def test_a_second_cell_opens_its_own_window(
        self, metrics: DispatchMetrics
    ) -> None:
        first = metrics.open_window(
            project_key="demo",
            cell_id="cell-a",
            session_id=SESSION,
            opened_by="child.completed",
        )
        second = metrics.open_window(
            project_key="demo",
            cell_id="cell-b",
            session_id=SESSION,
            opened_by="work_ready",
        )

        assert first.window_id != second.window_id


class TestCloseWindow:
    def test_computes_latency_and_attribution_and_emits_event(
        self,
        metrics: DispatchMetrics,
        clock: Clock,
        database: Database,
    ) -> None:
        opened = metrics.open_window(
            project_key="demo",
            cell_id="cell-a",
            session_id=SESSION,
            opened_by="child.completed",
        )
        clock.advance(45)

        closed = metrics.close_window(
            cell_id="cell-a",
            closed_by="packet.reserved",
            closed_ref="packet-9",
            software_revision="deadbeef",
            package_hash="sha256:abc",
            cohort="canary",
            runtime="fable-5.1",
        )

        assert closed is not None
        assert closed.window_id == opened.window_id
        assert closed.closed_by == "packet.reserved"
        assert closed.closed_ref == "packet-9"
        assert closed.latency_seconds == pytest.approx(45.0)
        assert closed.software_revision == "deadbeef"
        assert closed.package_hash == "sha256:abc"
        assert closed.cohort == "canary"
        assert closed.runtime == "fable-5.1"
        assert not closed.is_open

        events = EventStore(database).list_after(0)
        closed_events = [
            e for e in events if e.event_type == "dispatch_window.closed"
        ]
        assert len(closed_events) == 1
        payload = closed_events[0].payload
        assert payload == {
            "latency_seconds": pytest.approx(45.0),
            "opened_by": "child.completed",
            "closed_by": "packet.reserved",
            "nudges": 0,
            "conflicts": 0,
            "rework": 0,
        }

    def test_returns_none_and_does_nothing_when_no_open_window_exists(
        self, metrics: DispatchMetrics, database: Database
    ) -> None:
        result = metrics.close_window(cell_id="cell-missing", closed_by="x")

        assert result is None
        events = EventStore(database).list_after(0)
        assert events == []

    def test_a_second_close_after_an_earlier_close_is_a_noop(
        self, metrics: DispatchMetrics, clock: Clock
    ) -> None:
        metrics.open_window(
            project_key="demo",
            cell_id="cell-a",
            session_id=SESSION,
            opened_by="child.completed",
        )
        clock.advance(10)
        first = metrics.close_window(cell_id="cell-a", closed_by="a")
        assert first is not None

        second = metrics.close_window(cell_id="cell-a", closed_by="b")

        assert second is None

    def test_a_cell_can_reopen_after_closing(
        self, metrics: DispatchMetrics, clock: Clock
    ) -> None:
        metrics.open_window(
            project_key="demo",
            cell_id="cell-a",
            session_id=SESSION,
            opened_by="child.completed",
        )
        clock.advance(5)
        metrics.close_window(cell_id="cell-a", closed_by="packet.reserved")

        reopened = metrics.open_window(
            project_key="demo",
            cell_id="cell-a",
            session_id=SESSION,
            opened_by="review.returned",
        )

        assert reopened.is_open
        assert reopened.opened_by == "review.returned"


class TestCounters:
    def test_nudge_conflict_and_rework_increment_the_open_window(
        self, metrics: DispatchMetrics
    ) -> None:
        metrics.open_window(
            project_key="demo",
            cell_id="cell-a",
            session_id=SESSION,
            opened_by="child.completed",
        )

        after_nudge = metrics.record_nudge("cell-a", ref="nudge-1")
        after_conflict = metrics.record_conflict(
            "cell-a", reason="lease contention"
        )
        after_rework = metrics.record_rework("cell-a", ref="rework-1")

        assert after_nudge is not None and after_nudge.nudges == 1
        assert after_conflict is not None and after_conflict.conflicts == 1
        assert after_rework is not None and after_rework.rework == 1

        window = metrics.open_for_cell("cell-a")
        assert window is not None
        assert (window.nudges, window.conflicts, window.rework) == (1, 1, 1)

    def test_counters_with_no_open_window_return_none_without_error(
        self, metrics: DispatchMetrics
    ) -> None:
        assert metrics.record_nudge("cell-missing") is None
        assert metrics.record_conflict("cell-missing", reason="x") is None
        assert metrics.record_rework("cell-missing") is None

    def test_close_carries_the_accrued_counters_into_the_closed_event(
        self, metrics: DispatchMetrics, clock: Clock, database: Database
    ) -> None:
        metrics.open_window(
            project_key="demo",
            cell_id="cell-a",
            session_id=SESSION,
            opened_by="child.completed",
        )
        metrics.record_nudge("cell-a")
        metrics.record_nudge("cell-a")
        metrics.record_conflict("cell-a", reason="x")
        clock.advance(1)

        closed = metrics.close_window(cell_id="cell-a", closed_by="y")

        assert closed is not None
        assert closed.nudges == 2
        assert closed.conflicts == 1
        assert closed.rework == 0
        payload = EventStore(database).list_after(0)[-1].payload
        assert payload["nudges"] == 2
        assert payload["conflicts"] == 1


class TestSummary:
    def test_below_minimum_windows_meets_target_is_none(
        self, metrics: DispatchMetrics, clock: Clock
    ) -> None:
        for index in range(9):
            open_close(
                metrics, clock, cell_id=f"cell-{index}", latency_seconds=10
            )

        summary = metrics.summary("demo")

        assert summary.windows_closed == 9
        assert summary.adequate_evidence is False
        assert summary.meets_target is None
        assert summary.fraction_within_target == pytest.approx(1.0)

    def test_ten_windows_nine_within_target_meets_the_ninety_percent_bar(
        self, metrics: DispatchMetrics, clock: Clock
    ) -> None:
        for index in range(9):
            open_close(
                metrics, clock, cell_id=f"cell-{index}", latency_seconds=30
            )
        open_close(
            metrics, clock, cell_id="cell-slow", latency_seconds=300
        )

        summary = metrics.summary("demo", target_seconds=120.0)

        assert summary.windows_closed == 10
        assert summary.within_target == 9
        assert summary.fraction_within_target == pytest.approx(0.9)
        assert summary.adequate_evidence is True
        assert summary.meets_target is True

    def test_ten_windows_eight_within_target_misses_the_bar(
        self, metrics: DispatchMetrics, clock: Clock
    ) -> None:
        for index in range(8):
            open_close(
                metrics, clock, cell_id=f"cell-{index}", latency_seconds=30
            )
        for index in range(2):
            open_close(
                metrics,
                clock,
                cell_id=f"cell-slow-{index}",
                latency_seconds=300,
            )

        summary = metrics.summary("demo", target_seconds=120.0)

        assert summary.windows_closed == 10
        assert summary.within_target == 8
        assert summary.fraction_within_target == pytest.approx(0.8)
        assert summary.adequate_evidence is True
        assert summary.meets_target is False

    def test_p50_and_p90_latency_and_open_window_count(
        self, metrics: DispatchMetrics, clock: Clock
    ) -> None:
        latencies = [10, 20, 30, 40, 50, 60, 70, 80, 90, 100]
        for index, latency in enumerate(latencies):
            open_close(
                metrics, clock, cell_id=f"cell-{index}", latency_seconds=latency
            )
        metrics.open_window(
            project_key="demo",
            cell_id="cell-open",
            session_id=SESSION,
            opened_by="child.completed",
        )

        summary = metrics.summary("demo")

        assert summary.windows_open == 1
        assert summary.p50_latency_seconds == pytest.approx(55.0)
        assert summary.p90_latency_seconds == pytest.approx(91.0)

    def test_no_windows_at_all_has_no_fraction_and_no_verdict(
        self, metrics: DispatchMetrics
    ) -> None:
        summary = metrics.summary("empty-project")

        assert summary.windows_closed == 0
        assert summary.windows_open == 0
        assert summary.fraction_within_target is None
        assert summary.adequate_evidence is False
        assert summary.meets_target is None
        assert summary.p50_latency_seconds is None
        assert summary.p90_latency_seconds is None

    def test_summary_never_mixes_projects(
        self, metrics: DispatchMetrics, clock: Clock
    ) -> None:
        open_close(
            metrics,
            clock,
            cell_id="cell-a",
            latency_seconds=10,
            project_key="project-a",
        )
        open_close(
            metrics,
            clock,
            cell_id="cell-b",
            latency_seconds=10,
            project_key="project-b",
        )

        summary = metrics.summary("project-a", minimum_windows=1)

        assert summary.windows_closed == 1

    def test_nudges_conflicts_and_rework_totals_include_open_windows(
        self, metrics: DispatchMetrics
    ) -> None:
        metrics.open_window(
            project_key="demo",
            cell_id="cell-a",
            session_id=SESSION,
            opened_by="child.completed",
        )
        metrics.record_nudge("cell-a")
        metrics.record_conflict("cell-a", reason="x")
        metrics.record_rework("cell-a")

        summary = metrics.summary("demo")

        assert summary.nudges_total == 1
        assert summary.conflicts_total == 1
        assert summary.rework_total == 1


class TestGetAndOpenForCell:
    def test_get_returns_the_stored_window(
        self, metrics: DispatchMetrics
    ) -> None:
        window = metrics.open_window(
            project_key="demo",
            cell_id="cell-a",
            session_id=SESSION,
            opened_by="child.completed",
        )

        assert metrics.get(window.window_id) == window

    def test_get_unknown_window_id_raises_key_error(
        self, metrics: DispatchMetrics
    ) -> None:
        with pytest.raises(KeyError):
            metrics.get("does-not-exist")

    def test_open_for_cell_is_none_without_an_open_window(
        self, metrics: DispatchMetrics
    ) -> None:
        assert metrics.open_for_cell("cell-nothing") is None
