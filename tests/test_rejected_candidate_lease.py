"""INFRA-472: a Sol-held worktree lease at a rejected candidate.

The live INFRA-382 shape (2026-09-18..22): the lease was handed to Sol for
candidate C; C's only wake was then rejected (by hand -- no code path
rejects a wake without returning the lease), leaving the lease ``sol`` at C
with the issue's newest ``corrections_required`` review at an OLDER sha P
(settled, then superseded). ``candidate submit`` of a descendant refused
"expected one outstanding wake", ``rework-lease-reconcile`` refused on the
sha mismatch (P vs C) and ``candidate-withdraw`` refused ``wake_not_pending``.

Every scenario runs through ``cli.main`` against a real git lane and the
real state database.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.test_candidate_submit_descendant import _insert, _Scenario, _scenario
from tests.test_cli import SUBMIT_NOW, base_arguments, invoke

_PREDECESSOR = "5" * 40


def _live_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, wake_state: str
) -> tuple[_Scenario, Any, Any]:
    """The INFRA-382 rows, plus the real and the scenario merge flows."""

    import hermes_orchestrator.cli as cli_module

    real_flow = cli_module._open_merge_flow
    scenario = _scenario(
        tmp_path, monkeypatch, wake_state=wake_state, verdict_state=None
    )
    stamp = (SUBMIT_NOW - timedelta(days=1)).isoformat()
    # The issue's newest corrections_required review is at an OLDER sha,
    # settled -- the proof ``rework-lease-reconcile`` starts from.
    _insert(
        scenario.database,
        "reviews",
        review_id="review:demo:prior-event",
        project_key="demo",
        issue_id="ENG-9",
        event_id="prior-event",
        repository="owner/demo",
        branch="feature/eng-9",
        pr_number=0,
        reviewed_sha=_PREDECESSOR,
        state="corrections_required",
        created_at=stamp,
        updated_at=stamp,
    )
    _insert(
        scenario.database,
        "submitted_verdicts",
        event_id="prior-event",
        project_key="demo",
        issue_id="ENG-9",
        candidate_sha=_PREDECESSOR,
        reviewed_thread_id="thr_demo",
        reviewed_generation=1,
        verdict_json="{}",
        state="settled",
        result_json=json.dumps({"kind": "corrections_required"}),
        created_at=stamp,
        updated_at=stamp,
    )
    return scenario, real_flow, cli_module._open_merge_flow


def _reconcile(
    scenario: _Scenario, monkeypatch: pytest.MonkeyPatch, real: Any, fake: Any
) -> Any:
    import hermes_orchestrator.cli as cli_module

    monkeypatch.setattr(cli_module, "_open_merge_flow", real)
    try:
        return invoke(
            [
                *base_arguments(scenario.configured),
                "rework-lease-reconcile",
                "--project",
                "demo",
                "--issue",
                "ENG-9",
                "--json",
            ]
        )
    finally:
        monkeypatch.setattr(cli_module, "_open_merge_flow", fake)


def _transfers(scenario: _Scenario) -> list[dict[str, Any]]:
    return [
        json.loads(row["payload_json"])
        for row in scenario.database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'worktree.writer_transferred' AND aggregate_id = ? ORDER BY rowid",
            (scenario.lease_id,),
        ).fetchall()
    ]


def test_rejected_candidate_lease_is_returned_then_submit_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario, real, fake = _live_shape(tmp_path, monkeypatch, wake_state="rejected")
    generation = scenario.leases.get(scenario.lease_id).writer_generation
    transfers = len(_transfers(scenario))

    returned = _reconcile(scenario, monkeypatch, real, fake)
    assert returned.exit_code == 0, returned.output
    payload = json.loads(returned.stdout)
    assert payload["status"] == "returned"
    assert payload["lease_id"] == scenario.lease_id
    assert payload["rejected_candidate_sha"] == scenario.ancestor
    lease = scenario.leases.get(scenario.lease_id)
    assert lease.writer_role == "fable"
    assert lease.writer_ref is None
    assert lease.submitted_candidate_sha is None
    assert lease.writer_generation == generation + 1
    # Exactly one journal event, through the ordinary transfer.
    journal = _transfers(scenario)
    assert len(journal) == transfers + 1
    assert journal[-1]["from_writer_role"] == "sol"
    assert journal[-1]["to_writer_role"] == "fable"
    # The rejected wake is untouched.
    assert scenario.wake()["state"] == "rejected"

    # Replay is a no-op: no write, no event.
    before = scenario.snapshot()
    again = _reconcile(scenario, monkeypatch, real, fake)
    assert again.exit_code == 0, again.output
    assert json.loads(again.stdout) == {"status": "already_returned"}
    assert scenario.snapshot() == before

    # And the next candidate submits through the ordinary path.
    accepted = scenario.submit()
    assert accepted.exit_code == 0, accepted.output
    assert json.loads(accepted.stdout)["candidate_sha"] == scenario.descendant
    lease = scenario.leases.get(scenario.lease_id)
    assert lease.writer_role == "sol"
    assert lease.submitted_candidate_sha == scenario.descendant
    scenario.database.close()


def test_submit_refusal_names_the_clearing_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario, _real, _fake = _live_shape(
        tmp_path, monkeypatch, wake_state="rejected"
    )
    before = scenario.snapshot()

    refused = scenario.submit()

    assert refused.exit_code != 0
    assert "ancestor_rejected" in refused.output
    assert (
        "hermes-orchestrator rework-lease-reconcile --project demo --issue ENG-9"
        in refused.output
    )
    assert scenario.snapshot() == before
    scenario.database.close()


@pytest.mark.parametrize("wake_state", ["pending", "delivered", "admitted"])
def test_sol_lease_with_an_outstanding_wake_is_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wake_state: str
) -> None:
    scenario, real, fake = _live_shape(tmp_path, monkeypatch, wake_state=wake_state)
    before = scenario.snapshot()

    refused = _reconcile(scenario, monkeypatch, real, fake)

    assert refused.exit_code == 1
    assert "not sol-owned at the reviewed sha" in refused.stderr
    assert scenario.snapshot() == before
    assert scenario.leases.get(scenario.lease_id).writer_role == "sol"
    scenario.database.close()


def test_rejected_wake_with_an_outstanding_successor_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario, real, fake = _live_shape(tmp_path, monkeypatch, wake_state="rejected")
    stamp = SUBMIT_NOW.isoformat()
    _insert(
        scenario.database,
        "wake_deliveries",
        project_key="demo",
        event_id="successor-event",
        status="FABLE_READY",
        issue_id="ENG-9",
        candidate_sha=scenario.descendant,
        base_sha=scenario.ancestor,
        branch="feature/eng-9",
        manifest_path="/nonexistent/successor.json",
        manifest_digest="b" * 64,
        manifest_mode=384,
        state="pending",
        created_at=stamp,
        updated_at=stamp,
    )
    before = scenario.snapshot()

    refused = _reconcile(scenario, monkeypatch, real, fake)

    assert refused.exit_code == 1
    assert scenario.snapshot() == before
    scenario.database.close()


def test_reconcile_pass_returns_the_rejected_candidate_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No operator step: the resume pass (startup, intake boundaries and
    ``merge-settle --project``) returns the lease, then leaves it alone."""

    import hermes_orchestrator.cli as cli_module

    scenario, real, _fake = _live_shape(tmp_path, monkeypatch, wake_state="rejected")
    monkeypatch.setattr(cli_module, "_open_merge_flow", real)
    settle = [*base_arguments(scenario.configured), "merge-settle", "--project", "demo"]

    first = invoke(settle)

    assert first.exit_code == 0, first.output
    lease = scenario.leases.get(scenario.lease_id)
    assert lease.writer_role == "fable"
    assert lease.submitted_candidate_sha is None
    before = scenario.snapshot()["worktree_leases"]
    second = invoke(settle)
    assert second.exit_code == 0, second.output
    assert scenario.snapshot()["worktree_leases"] == before
    scenario.database.close()


@pytest.mark.parametrize(
    ("stored", "mint_legacy"),
    [
        # State A reading a row a flipped (state B) binary wrote: rollback.
        ("reviewer", True),
        # The flip itself over a legacy row, and pure state B.
        ("sol", False),
        ("reviewer", False),
    ],
)
def test_rework_reconcile_and_resubmit_across_writer_role_spellings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: str, mint_legacy: bool
) -> None:
    """INFRA-518: ``rework-lease-reconcile`` returns a reviewer-held lease
    whichever spelling the row carries, the CAS matches it, the journal
    records the stored spelling it moved FROM and the minted one it moved
    TO, replay is a no-op, and ``candidate submit`` hands it back."""

    from hermes_orchestrator import writer_roles

    monkeypatch.setattr(
        writer_roles,
        "MINTED_WRITER_ROLES",
        dict(writer_roles.LEGACY_WRITER_SPELLINGS)
        if mint_legacy
        else {role: role for role in writer_roles.WRITER_ROLES},
    )
    builder = "fable" if mint_legacy else "builder"
    reviewer = "sol" if mint_legacy else "reviewer"
    scenario, real, fake = _live_shape(tmp_path, monkeypatch, wake_state="rejected")
    with scenario.database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET writer_role = ? WHERE lease_id = ?",
            (stored, scenario.lease_id),
        )
    generation = scenario.leases.get(scenario.lease_id).writer_generation

    returned = _reconcile(scenario, monkeypatch, real, fake)

    assert returned.exit_code == 0, returned.output
    assert json.loads(returned.stdout)["status"] == "returned"
    lease = scenario.leases.get(scenario.lease_id)
    assert lease.writer_role == builder
    assert lease.writer_generation == generation + 1
    journal = _transfers(scenario)
    assert journal[-1]["from_writer_role"] == stored
    assert journal[-1]["to_writer_role"] == builder

    before = scenario.snapshot()
    again = _reconcile(scenario, monkeypatch, real, fake)
    assert json.loads(again.stdout) == {"status": "already_returned"}
    assert scenario.snapshot() == before

    # ``candidate submit`` over the builder lease in the OTHER spelling
    # from the one this binary mints (a row the other binary wrote).
    other_builder = "builder" if mint_legacy else "fable"
    with scenario.database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET writer_role = ? WHERE lease_id = ?",
            (other_builder, scenario.lease_id),
        )
    accepted = scenario.submit()
    assert accepted.exit_code == 0, accepted.output
    lease = scenario.leases.get(scenario.lease_id)
    assert lease.writer_role == reviewer
    assert lease.submitted_candidate_sha == scenario.descendant
    assert _transfers(scenario)[-1]["from_writer_role"] == other_builder
    assert _transfers(scenario)[-1]["to_writer_role"] == reviewer
    scenario.database.close()
