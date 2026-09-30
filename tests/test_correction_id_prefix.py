"""INFRA-481: ``candidate submit --correction`` accepts an unambiguous prefix.

A prefix resolves only when it matches exactly ONE unresolved correction
on the submission's own project/issue/branch -- the same set
``correction_binding_required`` lists as the legitimate parents -- so it
cannot bind the wrong one. Zero or several matches refuse, saying the
full 32-character id is required and listing the unresolved ids.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_outbox import (
    CORRECTION_BINDING_ABSENT,
    CorrectionBindingRefused,
    LeadCorrectionOutbox,
    prove_correction_binding,
)
from hermes_orchestrator.verdicts import CorrectionPacket

NOW = datetime(2026, 9, 22, 18, tzinfo=UTC)
BRANCH = "feature/infra-394"
ISSUE = "INFRA-394"
CANDIDATE = "c" * 40
FIRST = "249efd800f6c4fba9e4f53c1d25d2b10"
SECOND = "249efd8aa0000000000000000000beef"


def _seed(database: Database, correction_id: str, reviewed_sha: str) -> None:
    outbox = LeadCorrectionOutbox(
        database=database,
        events=EventStore(database),
        project_for_issue=lambda _issue: "demo",
        now=lambda: NOW,
        ids=iter([correction_id]).__next__,
    )
    packet = CorrectionPacket(
        severity="Critical",
        repository="j-paterson/demo",
        branch=BRANCH,
        pr_number=394,
        reviewed_sha=reviewed_sha,
        evidence="evidence",
        acceptance_criterion="criterion",
        required_correction="correction",
        required_tests=("test_regression",),
    )
    with database.transaction() as connection:
        created = outbox.deliver_in(connection, ISSUE, (packet,))
    assert created.correction_id == correction_id


def _prove(database: Database, correction_id: str) -> dict[str, str] | None:
    with database.transaction() as connection:
        return prove_correction_binding(
            connection,
            project_key="demo",
            issue_id=ISSUE,
            branch=BRANCH,
            candidate_sha=CANDIDATE,
            correction_id=correction_id,
            is_ancestor=lambda _commit, _descendant: True,
        )


@pytest.fixture
def database(tmp_path: Path) -> Database:
    value = Database.open(tmp_path / "state.db")
    _seed(value, FIRST, "a" * 40)
    return value


def test_unique_prefix_resolves_to_the_full_id(database: Database) -> None:
    binding = _prove(database, FIRST[:10])

    assert binding is not None
    assert binding["correctionId"] == FIRST
    assert binding["reviewedSha"] == "a" * 40
    # Byte-identical to the binding the full id proves.
    assert binding == _prove(database, FIRST)


def test_ambiguous_prefix_refuses_naming_the_full_id_requirement(
    database: Database,
) -> None:
    _seed(database, SECOND, "b" * 40)

    with pytest.raises(CorrectionBindingRefused) as excinfo:
        _prove(database, "249efd8")

    assert excinfo.value.code == CORRECTION_BINDING_ABSENT
    assert "full 32-character id" in excinfo.value.detail
    assert FIRST in excinfo.value.detail
    assert SECOND in excinfo.value.detail
    # A longer, unique prefix of either one still resolves.
    assert _prove(database, "249efd80")["correctionId"] == FIRST  # type: ignore[index]


def test_unmatched_prefix_refuses_naming_the_full_id_requirement(
    database: Database,
) -> None:
    with pytest.raises(CorrectionBindingRefused) as excinfo:
        _prove(database, "fffffff")

    assert excinfo.value.code == CORRECTION_BINDING_ABSENT
    assert "full 32-character id" in excinfo.value.detail
    assert FIRST in excinfo.value.detail


def test_prefix_of_a_resolved_correction_does_not_resolve(
    database: Database,
) -> None:
    """Only UNRESOLVED corrections are prefix candidates."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_corrections SET state = 'resolved' WHERE correction_id = ?",
            (FIRST,),
        )

    with pytest.raises(CorrectionBindingRefused) as excinfo:
        _prove(database, FIRST[:10])

    assert excinfo.value.code == CORRECTION_BINDING_ABSENT
    assert "unresolved on 'INFRA-394' 'feature/infra-394': none" in (
        excinfo.value.detail
    )
