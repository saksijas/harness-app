"""An approved candidate that meets a full merge window WAITS and is merged
by the next periodic pass -- it never goes terminal while its open pull
request holds the project's one pull-request slot.

The incident (INFRA-410, PR #328): the approval's admission found two
unresolved ``ci_merge_ledger`` entries, the wake was released ``deferred``
and the verdict settled, and -- because admission runs BEFORE any review or
settlement row is written -- nothing periodic ever selected the candidate
again. Its pull request held the slot for nine hours until the Builder
re-ran ``candidate submit`` for the same sha.

Every scenario runs through the production-shaped seat flow: the wakes are
dispatched, admitted and re-driven by ``cli._run_daemon``'s own maintenance
tick, and the listing is read through ``cli.main``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.ci_window import CiCheck
from tests.integration.test_reviewer_flow_runtime_parity import (
    Candidate,
    ProductionShapedFlow,
    _events_of,
    candidate_sha,
    merge_sha_for,
)
from tests.test_cli import invoke

PROJECT = "alpha"


@pytest.fixture
def flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    harness = ProductionShapedFlow(tmp_path, {PROJECT: "claude"}, monkeypatch)
    # Production's window: two unresolved merged candidates.
    harness.window._max_unresolved = 2
    assert harness.bind_reviewer(PROJECT).exit_code == 0
    try:
        yield harness
    finally:
        harness.close()


def _to_the_reviewer(flow: ProductionShapedFlow, candidate: Candidate) -> None:
    """Daemon ticks alone: dispatch, the seat fetches, the admission commits."""

    flow.daemon_tick()
    assert flow.seat_receives(PROJECT) != []
    flow.daemon_tick()
    assert flow.wake(candidate)["state"] == "delivered"


def _waiting_behind_a_full_window(
    flow: ProductionShapedFlow,
) -> tuple[Candidate, Candidate, Any]:
    """Four candidates arrive together (as live: every intake boundary is
    spent before the earlier ones merge). Two merge and fill the window;
    the third is approved into the full window; the fourth is queued."""

    emitted = [
        flow.emit(
            PROJECT,
            f"ALP-10{index}",
            candidate_sha(PROJECT, index),
            pr_number=40 + index,
        )
        for index in (1, 2, 3, 4)
    ]
    for candidate in emitted[:2]:
        _to_the_reviewer(flow, candidate)
        assert flow.submit(candidate).kind == "merged"
    assert len(flow.window.unresolved_items(PROJECT)) == 2
    third, fourth = emitted[2], emitted[3]
    _to_the_reviewer(flow, third)
    return third, fourth, flow.submit(third)


def _merged_heads(flow: ProductionShapedFlow) -> list[str]:
    return [call["expected_head_sha"] for call in flow.world.github.merge_calls]


def _free_the_window(flow: ProductionShapedFlow) -> None:
    """One prior pipeline succeeds and the CI settlement tick's own ledger
    read (``CiSettlementTick.tick_project`` -> ``reconcile_at_intake``)
    records it."""

    first = merge_sha_for(candidate_sha(PROJECT, 1))
    flow.world.ci.results[first] = CiCheck(outcome="success", reason="ok")
    flow.window.reconcile_at_intake(PROJECT)
    assert flow.window.has_capacity(PROJECT)


def _listing(flow: ProductionShapedFlow) -> dict[str, Any]:
    result = invoke(
        [
            "--repo-root",
            str(flow.root),
            "--state-dir",
            str(flow.state_dir),
            "wake-deliver-administrative",
            "--project",
            PROJECT,
            "--list-pending",
            "--json",
        ]
    )
    assert result.exit_code == 0, result.stderr
    return json.loads(result.stdout)["pending"]


def test_an_approval_into_a_full_window_waits_and_the_next_tick_merges_it(
    flow: ProductionShapedFlow,
) -> None:
    third, fourth, outcome = _waiting_behind_a_full_window(flow)

    # Approved, nothing merged, nothing terminal: the wake still holds the
    # Reviewer and the verdict is kept for the re-drive.
    assert outcome.kind == "merge_window_waiting", outcome
    assert "no resubmission is needed" in outcome.reason
    assert flow.wake(third)["state"] == "delivered"
    (verdict,) = flow.rows(
        "submitted_verdicts", "WHERE event_id = ?", (third.event.event_id,)
    )
    assert verdict["state"] == "submitted"
    assert third.sha not in _merged_heads(flow)
    assert flow.turns.outstanding_wake(PROJECT) == (third.event, "delivered")

    # While it waits, ticks change nothing and the queued candidate behind
    # it is neither published nor dispatched: the slot is still held.
    published_before = list(flow.world.publisher.calls)
    for _ in range(2):
        flow.daemon_tick()
    assert flow.wake(third)["state"] == "delivered"
    assert third.sha not in _merged_heads(flow)
    assert flow.wake(fourth)["state"] == "pending"
    assert flow.wake(fourth)["dispatch_key"] is None
    assert flow.world.publisher.calls == published_before
    assert flow.transport_inputs(fourth) == 0

    _free_the_window(flow)
    # The NEXT periodic pass merges it: no human, no resubmission, the
    # same event and the same persisted verdict.
    flow.stage(PROJECT, third.issue_id, third.sha, pr_number=third.pr_number)
    flow.daemon_tick()

    assert _merged_heads(flow).count(third.sha) == 1
    assert flow.wake(third)["state"] == "completed"
    (review,) = flow.rows("reviews", "WHERE reviewed_sha = ?", (third.sha,))
    assert review["state"] == "merged"
    (settlement,) = flow.rows(
        "merge_settlements", "WHERE event_id = ?", (third.event.event_id,)
    )
    assert settlement["state"] == "settled"
    (verdict,) = flow.rows(
        "submitted_verdicts", "WHERE event_id = ?", (third.event.event_id,)
    )
    assert verdict["state"] == "settled"
    assert json.loads(verdict["result_json"])["kind"] == "merged"
    assert len(_events_of(flow, "merger.merge_window_waiting")) == 1

    # The slot is free: the queued candidate goes out on the ticks after.
    flow.stage(PROJECT, fourth.issue_id, fourth.sha, pr_number=fourth.pr_number)
    flow.daemon_tick()
    assert flow.wake(fourth)["dispatch_key"] is not None
    assert flow.transport_inputs(fourth) == 1
    assert _events_of(flow, "merger.seat_tick_failed") == []


def test_list_pending_names_the_waiting_candidate_and_its_clearing_action(
    flow: ProductionShapedFlow,
) -> None:
    third, fourth, _outcome = _waiting_behind_a_full_window(flow)

    listing = _listing(flow)

    # The queued candidate is the one undelivered wake, as before ...
    assert [wake["event_id"] for wake in listing["wakes"]] == [fourth.event.event_id]
    # ... and the candidate that holds the slot is named with why it waits
    # and what clears it.
    (holding,) = listing["holding"]
    assert holding["event_id"] == third.event.event_id
    assert holding["issue_id"] == third.issue_id
    assert holding["candidate_sha"] == third.sha
    assert holding["state"] == "delivered"
    assert holding["waiting"] == "merge_window_full"
    assert "2 unresolved now" in holding["clearing"]
    assert f"ci-settle --project {PROJECT}" in holding["clearing"]
    assert f"merger-turn --project {PROJECT}" in holding["clearing"]
    assert "Do not resubmit" in holding["clearing"]
    # A window that never frees names the command that says why, the
    # existing command that RESOLVES such a row, and the descendant route
    # (INFRA-420).
    assert "observation_errors" in holding["clearing"]
    assert "ci-repair-begin" in holding["clearing"]
    assert "--unresolved-merge-sha" in holding["clearing"]
    assert "ci-repair-merged" in holding["clearing"]
    assert "A pushed descendant may be submitted" in holding["clearing"]

    _free_the_window(flow)
    flow.stage(PROJECT, third.issue_id, third.sha, pr_number=third.pr_number)
    flow.daemon_tick()
    assert _listing(flow)["holding"] == []


def test_a_builder_resubmitting_the_same_sha_meanwhile_never_merges_twice(
    flow: ProductionShapedFlow,
) -> None:
    """The workaround used live stays harmless: a same-sha ``candidate
    submit`` while the approval waits changes nothing, and one made after
    the re-drive merged it merges nothing again."""

    third, _fourth, outcome = _waiting_behind_a_full_window(flow)
    assert outcome.kind == "merge_window_waiting", outcome
    waiting = flow.wake(third)

    flow.emit(PROJECT, third.issue_id, third.sha, pr_number=third.pr_number)

    assert flow.wake(third) == waiting
    assert (
        len(flow.rows("wake_deliveries", "WHERE candidate_sha = ?", (third.sha,))) == 1
    )
    assert third.sha not in _merged_heads(flow)

    _free_the_window(flow)
    flow.stage(PROJECT, third.issue_id, third.sha, pr_number=third.pr_number)
    flow.daemon_tick()
    assert _merged_heads(flow).count(third.sha) == 1

    flow.emit(PROJECT, third.issue_id, third.sha, pr_number=third.pr_number)
    for _ in range(2):
        flow.daemon_tick()
    assert _merged_heads(flow).count(third.sha) == 1
    assert len(flow.rows("reviews", "WHERE reviewed_sha = ?", (third.sha,))) == 1


def test_a_descendant_accepted_onto_the_waiting_ancestor_is_never_merged_by_the_old_approval(  # noqa: E501
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-420: the Builder pushes a descendant B while approved A waits
    for the merge window. ``candidate submit`` accepts B and retires A's
    wake AND verdict in one transaction; when the window frees, the
    periodic pass that would have merged A finds nothing to select -- zero
    merge calls for A -- and B goes through its own review."""

    import hermes_orchestrator.cli as cli_module
    import hermes_orchestrator.git as git_module

    third, _fourth, outcome = _waiting_behind_a_full_window(flow)
    assert outcome.kind == "merge_window_waiting", outcome
    merges_before = len(flow.world.github.merge_calls)

    # As production's emitter does at submission: the Reviewer owns the
    # lane for the exact submitted sha.
    (lease,) = [
        row for row in flow.leases.active(PROJECT) if row.issue_id == third.issue_id
    ]
    flow.leases.transfer_writer(
        lease.lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="reviewer",
        observed_head=third.sha,
        tree_clean=True,
        submitted_candidate_sha=third.sha,
    )

    # The Builder pushes descendant B onto the same branch and pull request
    # and runs ``candidate submit`` through ``cli.main``.
    descendant = candidate_sha(PROJECT, 3, round_index=2)
    flow.stage(PROJECT, third.issue_id, descendant, pr_number=third.pr_number)
    runner = flow.world.git_runner
    runner.responses[("merge-base", "--is-ancestor", third.sha, descendant)] = ""
    # ``candidate submit`` freezes from the LANE's checkout, which the
    # emitter first proves belongs to the project repository.
    lane_path = flow.root / "worktrees" / third.issue_id
    runner.responses[("rev-parse", "--path-format=absolute", "--show-toplevel")] = (
        f"{lane_path}\n"
    )
    for checkout in (lane_path, flow.settings.projects[PROJECT].repo_path):
        runner.common_dirs[checkout] = "/project/.git"
        runner.common_dirs[checkout.resolve()] = "/project/.git"
    monkeypatch.setattr(
        git_module, "SubprocessGitRunner", lambda: flow.world.git_runner
    )
    monkeypatch.setattr(
        cli_module, "_open_merge_flow", lambda _settings, _runtime: flow.merge_flow
    )
    submitted = invoke(
        [
            "--repo-root",
            str(flow.root),
            "--state-dir",
            str(flow.state_dir),
            "candidate",
            "submit",
            third.issue_id,
            "--json",
        ]
    )
    assert submitted.exit_code == 0, submitted.output
    payload = json.loads(submitted.stdout)
    assert payload["candidate_sha"] == descendant

    # A is retired whole: no outstanding wake, no submitted verdict.
    assert flow.wake(third)["state"] == "completed"
    (verdict,) = flow.rows(
        "submitted_verdicts", "WHERE event_id = ?", (third.event.event_id,)
    )
    assert verdict["state"] == "settled"
    assert json.loads(verdict["result_json"])["kind"] == "superseded_by_descendant"
    assert len(_events_of(flow, "candidate.superseded_by_descendant")) == 1
    (replacement,) = flow.rows(
        "wake_deliveries", "WHERE candidate_sha = ?", (descendant,)
    )
    assert replacement["state"] == "pending"

    # The window frees. The periodic passes that merged A in the tests
    # above now select nothing for it: A never merges.
    _free_the_window(flow)
    for _ in range(3):
        flow.daemon_tick()
    assert len(flow.world.github.merge_calls) == merges_before
    assert third.sha not in _merged_heads(flow)
    assert flow.rows("reviews", "WHERE reviewed_sha = ?", (third.sha,)) == []
    assert flow.rows("merge_settlements", "WHERE candidate_sha = ?", (third.sha,)) == []
    assert flow.wake(third)["state"] == "completed"

    # B proceeds through NORMAL review: dispatched by those ticks, fetched
    # by the seat, admitted, and merged only on its OWN approval.
    replacement_event = replacement["event_id"]
    assert flow.seat_receives(PROJECT) != []
    flow.daemon_tick()
    (replacement,) = flow.rows(
        "wake_deliveries", "WHERE event_id = ?", (replacement_event,)
    )
    assert replacement["state"] == "delivered"
    assert descendant not in _merged_heads(flow)
    outstanding = flow.turns.outstanding_wake(PROJECT)
    assert outstanding is not None and outstanding[0].event_id == replacement_event
    reviewed = Candidate(
        project_key=PROJECT,
        issue_id=third.issue_id,
        sha=descendant,
        branch=third.branch,
        pr_number=third.pr_number,
        event=outstanding[0],
        delivery=None,
    )
    assert flow.submit(reviewed).kind == "merged"
    assert _merged_heads(flow)[merges_before:] == [descendant]
    assert third.sha not in _merged_heads(flow)
    assert _events_of(flow, "merger.seat_tick_failed") == []
