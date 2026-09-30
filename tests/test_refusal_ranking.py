"""INFRA-561 correction b433f4cd packet 3: the checked-in ranking helper
reproduces the notes' table from a schema-shaped event journal."""

from __future__ import annotations

from pathlib import Path

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from tests.refusal_ranking import (
    RANKING_QUERY,
    literal_sites,
    rank,
    read_only_payloads,
    table,
)


def _journal(path: Path) -> None:
    database = Database.open(path)
    try:
        store = EventStore(database)
        payloads = (
            # A top-level code, twice in one event: counts once.
            {"reason": "no_active_lead", "echo": "no_active_lead"},
            # A code nested under a cause field, at depth.
            {"outcome": {"cause": {"code": "no_active_lead"}}},
            # In a list.
            {"refusals": ["workspace_not_found"]},
            # Prose that merely mentions a code is never an exact value.
            {"text": "the lead had no_active_lead earlier"},
            # A registered, non-pending code is not ranked.
            {"reason": "not_in_the_pending_list"},
        )
        with database.transaction() as connection:
            for index, payload in enumerate(payloads):
                store.append(
                    connection,
                    EventInput(
                        event_type="lead_restart.refused",
                        aggregate_type="cell",
                        aggregate_id=f"cell-{index}",
                        payload=payload,
                    ),
                )
    finally:
        database.close()


def test_the_ranking_counts_exact_values_at_any_depth_read_only(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state.db"
    _journal(path)
    before = path.read_bytes()

    ranking = rank(
        read_only_payloads(path), {"no_active_lead", "workspace_not_found", "unused"}
    )

    assert RANKING_QUERY == "SELECT payload_json FROM events"
    assert ranking == [("no_active_lead", 2), ("workspace_not_found", 1)]
    assert path.read_bytes() == before
    rendered = table(ranking, {"no_active_lead"}, {"no_active_lead": 3})
    assert rendered.splitlines() == [
        "| rank | code | live events | literal sites | status |",
        "|---|---|---|---|---|",
        "| 1 | no_active_lead | 2 | 3 | registered |",
        "| 2 | workspace_not_found | 1 | 0 | pending |",
    ]


def test_literal_sites_count_quoted_source_lines_outside_the_registry(
    tmp_path: Path,
) -> None:
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "a.py").write_text(
        'raise X("seat_unbound")\nif r == "seat_unbound": pass\n# seat_unbound\n',
        encoding="utf-8",
    )
    (package / "refusals.py").write_text('Refusal("seat_unbound")\n', encoding="utf-8")

    assert literal_sites(["seat_unbound", "other"], package) == {
        "seat_unbound": 2,
        "other": 0,
    }
