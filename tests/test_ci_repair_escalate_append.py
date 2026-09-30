"""INFRA-550 (correction ce026a94 packet 2): a second ``ci-repair-escalate``
for a merge whose correction is still open appends the new finding to that
correction instead of refusing.

Driven through the real ``ci-repair-escalate`` CLI entry point over the
production-shaped merge flow ``tests/test_cli.py``'s CI custody tests use.
The second finding reaches the ledger through the real late-failure writer
(``CiWindow.merge_late_failures_in``), the same way a GitHub pull-request
check that fails after the first failure was recorded does.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.channel_hub import ChannelCapabilities, ChannelHub
from hermes_orchestrator.ci_window import LateFailureRead
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.events import EventInput
from hermes_orchestrator.lead_outbox import (
    CORRECTION_FINDING_APPENDED_EVENT,
    CorrectionConfirmationRefused,
    correction_reservation_event_id,
)
from hermes_orchestrator.reviews import escalation_reason_key
from tests.test_cli import (
    _ci_custody_dumps,
    _ci_custody_flow,
    _ci_custody_namespace,
    base_arguments,
    invoke,
)

CORRECTION_READY = "HERMES_CORRECTION_READY"
SESSION = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def custody(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    import hermes_orchestrator.cli as cli_module

    flow, _review_id, merge_sha = _ci_custody_flow(tmp_path)
    monkeypatch.setattr(
        cli_module,
        "_open_merge_flow",
        lambda settings, runtime: _ci_custody_namespace(flow),
    )
    try:
        yield flow, merge_sha
    finally:
        flow.close()


def _escalate(configured_repo: tuple[Path, Path], merge_sha: str, reason: str) -> Any:
    return invoke(
        [
            *base_arguments(configured_repo),
            "ci-repair-escalate",
            "--project",
            "demo",
            "--merge-sha",
            merge_sha,
            "--reason",
            reason,
            "--json",
        ]
    )


def _first_escalation(
    configured_repo: tuple[Path, Path], flow: Any, merge_sha: str
) -> dict[str, Any]:
    result = _escalate(configured_repo, merge_sha, "unit tests fail after merge")
    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["state"] == "escalated"
    return flow.outbox.fetch(payload["correction_id"])


def _record_second_failure(flow: Any, merge_sha: str) -> None:
    """The preview-hydrate check fails after the first failure was
    recorded: folded into the stored failure by the real late-failure
    writer, as a new root-cause group."""

    packet_json = str(
        flow.database.scalar(
            "SELECT packet_json FROM ci_merge_ledger WHERE project_key = 'demo' "
            "AND merge_sha = ?",
            (merge_sha,),
        )
    )
    read = LateFailureRead(
        merge_sha=merge_sha,
        packet_json=packet_json,
        checks=(
            (
                "github_pull_request",
                CiCheck(
                    outcome="failure",
                    reason="check preview-hydrate failed",
                    evidence=("check preview-hydrate: failure",),
                ),
            ),
        ),
    )
    with flow.database.transaction() as connection:
        merged = flow.window.merge_late_failures_in(connection, "demo", read)
    assert merged is not None and len(merged.added_groups) == 1


def _appended_events(flow: Any) -> list[dict[str, Any]]:
    rows = flow.database.execute(
        "SELECT aggregate_id, payload_json FROM events WHERE event_type = ? "
        "ORDER BY rowid",
        (CORRECTION_FINDING_APPENDED_EVENT,),
    ).fetchall()
    return [
        {"aggregate_id": str(row["aggregate_id"]), **json.loads(row["payload_json"])}
        for row in rows
    ]


def _correction_row(flow: Any, correction_id: str) -> Any:
    return flow.database.execute(
        "SELECT state, acknowledged_at FROM lead_corrections WHERE correction_id = ?",
        (correction_id,),
    ).fetchone()


def test_a_second_escalation_appends_to_a_pending_correction(
    configured_repo: tuple[Path, Path], custody: Any
) -> None:
    flow, merge_sha = custody
    first = _first_escalation(configured_repo, flow, merge_sha)
    correction_id = first["correction_id"]
    notified: list[Any] = []
    flow.outbox.subscribe(notified.append)
    _record_second_failure(flow, merge_sha)

    result = _escalate(configured_repo, merge_sha, "preview-hydrate also fails")

    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    fetched = flow.outbox.fetch(correction_id)
    assert payload == {
        "project_key": "demo",
        "merge_sha": merge_sha,
        "issue_id": "ENG-9",
        "correction_id": correction_id,
        "state": "appended",
        "declared_count": 3,
        "payload_sha256": fetched["payload_sha256"],
    }
    # The same correction id, the ledger's new group and the Reviewer's
    # reason, a new digest.
    assert fetched["state"] == "pending"
    assert fetched["declared_count"] == 3
    assert fetched["packets"][0] == first["packets"][0]
    appended = fetched["packets"][1]
    assert "preview-hydrate" in appended["evidence"]
    assert appended["required_tests"]
    assert appended["reviewed_sha"] == first["reviewed_sha"]
    reason = fetched["packets"][2]
    assert reason["group_key"] == escalation_reason_key(
        merge_sha, "preview-hydrate also fails"
    )
    assert "preview-hydrate also fails" in reason["evidence"]
    assert reason["required_tests"]
    assert fetched["payload_sha256"] != first["payload_sha256"]
    (event,) = _appended_events(flow)
    assert event["aggregate_id"] == correction_id
    assert event["old_payload_sha256"] == first["payload_sha256"]
    assert event["new_payload_sha256"] == fetched["payload_sha256"]
    assert event["added_count"] == 2
    assert event["prior_state"] == "pending"
    assert event["merge_sha"] == merge_sha
    assert len(notified) == 1
    # The first escalation's own writes are not redone.
    assert flow.merger.ci_repair_wake("demo", merge_sha).state == "escalated"
    escalated = flow.database.scalar(
        "SELECT count(*) FROM events WHERE event_type = 'review.ci_escalated'"
    )
    assert int(escalated) == 1

    # An acknowledgement that read only the first finding is refused.
    for observed in (1, 3):
        with pytest.raises(CorrectionConfirmationRefused):
            flow.outbox.acknowledge(
                correction_id,
                observed_count=observed,
                payload_sha256=first["payload_sha256"],
            )
    assert _correction_row(flow, correction_id)["state"] == "pending"
    flow.outbox.acknowledge(
        correction_id, observed_count=3, payload_sha256=fetched["payload_sha256"]
    )
    assert _correction_row(flow, correction_id)["state"] == "acknowledged"


def _hub(flow: Any, socket_dir: str) -> ChannelHub:
    return ChannelHub(
        database=flow.database,
        bindings=CmuxSurfaceBindings(database=flow.database, events=flow.events),
        capabilities=ChannelCapabilities(
            database=flow.database, state_dir=Path(socket_dir) / "state"
        ),
        socket_path=Path(socket_dir) / "hub.sock",
    )


def _assert_rearmed(flow: Any, correction_id: str, *, intake_attempts: int) -> None:
    (channel,) = flow.database.execute(
        "SELECT state, published_at, acked_at FROM channel_events "
        "WHERE kind = ? AND packet_id = ?",
        (CORRECTION_READY, correction_id),
    ).fetchall()
    assert tuple(channel) == ("pending", None, None)
    (intake,) = flow.database.execute(
        "SELECT delivery_id, state, attempts, offer_token, offered_at, "
        "delivered_at FROM lead_intake_deliveries WHERE kind = ? "
        "AND packet_id = ?",
        (CORRECTION_READY, correction_id),
    ).fetchall()
    assert tuple(intake) == ("d" * 32, "claimed", intake_attempts, None, None, None)


def test_an_acknowledged_correction_returns_to_pending_with_a_rearmed_wake(
    configured_repo: tuple[Path, Path], custody: Any
) -> None:
    flow, merge_sha = custody
    first = _first_escalation(configured_repo, flow, merge_sha)
    correction_id = first["correction_id"]
    with tempfile.TemporaryDirectory() as socket_dir:
        hub = _hub(flow, socket_dir)

        def publish() -> str:
            return asyncio.run(
                hub.publish(
                    kind=CORRECTION_READY,
                    packet_id=correction_id,
                    cell_id="cell-append",
                    session_id=SESSION,
                )
            )

        # The first correction-ready wake is delivered and spent: the
        # channel event acked, the Stop-hook offer delivered.
        assert publish() == "pending"
        stamp = flow.clock.isoformat()
        flow.database.execute(
            "UPDATE channel_events SET state = 'acked', acked_at = ?, "
            "updated_at = ? WHERE kind = ? AND packet_id = ?",
            (stamp, stamp, CORRECTION_READY, correction_id),
        )
        flow.database.execute(
            "INSERT INTO lead_intake_deliveries(delivery_id, kind, packet_id, "
            "cell_id, session_id, surface_uuid, state, attempts, claimed_at, "
            "updated_at, delivered_at) VALUES (?, ?, ?, 'cell-append', ?, "
            "'33333333-3333-4333-8333-333333333333', 'delivered', 1, ?, ?, ?)",
            ("d" * 32, CORRECTION_READY, correction_id, SESSION, stamp, stamp, stamp),
        )
        flow.outbox.acknowledge(
            correction_id,
            observed_count=first["declared_count"],
            payload_sha256=first["payload_sha256"],
        )
        assert _correction_row(flow, correction_id)["state"] == "acknowledged"
        # A spent wake never replays by itself.
        assert publish() == "deduplicated"
        notified: list[Any] = []
        flow.outbox.subscribe(notified.append)
        _record_second_failure(flow, merge_sha)

        result = _escalate(configured_repo, merge_sha, "preview-hydrate also fails")

        assert result.exit_code == 0, result.stderr
        row = _correction_row(flow, correction_id)
        assert row["state"] == "pending"
        assert row["acknowledged_at"] is None
        fetched = flow.outbox.fetch(correction_id)
        assert fetched["declared_count"] == 3
        (event,) = _appended_events(flow)
        assert event["prior_state"] == "acknowledged"
        # The spent delivery rows are re-armed in place (same ids, attempts
        # kept), so the existing correction-ready paths deliver the grown
        # correction again.
        _assert_rearmed(flow, correction_id, intake_attempts=1)
        assert len(notified) == 1 and notified[0].correction_id == correction_id
        assert publish() == "pending"
        _assert_rearmed(flow, correction_id, intake_attempts=1)
        # The stale acknowledgement cannot close the grown correction.
        with pytest.raises(CorrectionConfirmationRefused):
            flow.outbox.acknowledge(
                correction_id,
                observed_count=first["declared_count"],
                payload_sha256=first["payload_sha256"],
            )


def test_a_replayed_append_adds_nothing(
    configured_repo: tuple[Path, Path], custody: Any
) -> None:
    flow, merge_sha = custody
    first = _first_escalation(configured_repo, flow, merge_sha)
    _record_second_failure(flow, merge_sha)
    appended = _escalate(configured_repo, merge_sha, "preview-hydrate also fails")
    assert appended.exit_code == 0, appended.stderr
    notified: list[Any] = []
    flow.outbox.subscribe(notified.append)
    before = _ci_custody_dumps(flow)

    replay = _escalate(configured_repo, merge_sha, "preview-hydrate also fails")

    assert replay.exit_code == 0, replay.stderr
    replayed = json.loads(replay.stdout)
    assert replayed == {**json.loads(appended.stdout), "state": "unchanged"}
    assert _ci_custody_dumps(flow) == before
    assert notified == []
    assert flow.outbox.fetch(first["correction_id"])["declared_count"] == 3
    assert len(_appended_events(flow)) == 1


@pytest.mark.parametrize("closed_state", ["resolved", "superseded"])
def test_a_closed_correction_refuses_and_names_the_next_command(
    configured_repo: tuple[Path, Path], custody: Any, closed_state: str
) -> None:
    flow, merge_sha = custody
    first = _first_escalation(configured_repo, flow, merge_sha)
    flow.database.execute(
        "UPDATE lead_corrections SET state = ? WHERE correction_id = ?",
        (closed_state, first["correction_id"]),
    )
    _record_second_failure(flow, merge_sha)
    before = _ci_custody_dumps(flow)

    result = _escalate(configured_repo, merge_sha, "preview-hydrate also fails")

    assert result.exit_code == 1
    refusal = json.loads(result.stdout)
    assert refusal["code"] == "correction_closed"
    assert first["correction_id"] in refusal["error"]
    assert repr(closed_state) in refusal["error"]
    assert "ci-repair-escalate --project demo --merge-sha" in refusal["error"]
    assert _ci_custody_dumps(flow) == before
    assert _appended_events(flow) == []


def test_the_first_escalation_replay_is_unchanged(
    configured_repo: tuple[Path, Path], custody: Any
) -> None:
    """No new finding: the first escalation's own reason replayed (with
    different whitespace) adds nothing and reports ``unchanged``."""

    flow, merge_sha = custody
    first = _first_escalation(configured_repo, flow, merge_sha)
    before = _ci_custody_dumps(flow)

    result = _escalate(configured_repo, merge_sha, "unit  tests fail\nafter merge")

    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["state"] == "unchanged"
    assert payload["correction_id"] == first["correction_id"]
    assert payload["payload_sha256"] == first["payload_sha256"]
    assert _ci_custody_dumps(flow) == before


@pytest.mark.parametrize("competitor", ["acknowledge", "resolve"])
def test_an_append_that_loses_to_a_competing_mutation_refuses_typed(
    configured_repo: tuple[Path, Path],
    custody: Any,
    monkeypatch: pytest.MonkeyPatch,
    competitor: str,
) -> None:
    """The lead's acknowledgement (or a resolution) lands between the
    append's read and its write: the compare-and-set loses, the command
    refuses ``correction_changed`` with zero writes, and a retry
    appends against the record as it now stands."""

    flow, merge_sha = custody
    first = _first_escalation(configured_repo, flow, merge_sha)
    correction_id = first["correction_id"]
    _record_second_failure(flow, merge_sha)
    lead = flow.reviews._lead
    original = lead.append_packets_in

    def racing(connection: Any, snapshot: Any, *args: Any, **kwargs: Any) -> Any:
        if competitor == "acknowledge":
            assert lead.acknowledge_in(
                connection,
                correction_id,
                observed_count=snapshot.declared_count,
                payload_sha256=snapshot.payload_sha256,
            )
        else:
            connection.execute(
                "UPDATE lead_corrections SET state = 'resolved' "
                "WHERE correction_id = ?",
                (correction_id,),
            )
        return original(connection, snapshot, *args, **kwargs)

    monkeypatch.setattr(lead, "append_packets_in", racing)
    before = _ci_custody_dumps(flow)

    lost = _escalate(configured_repo, merge_sha, "preview-hydrate also fails")

    assert lost.exit_code == 1
    assert json.loads(lost.stdout)["code"] == "correction_changed"
    assert _ci_custody_dumps(flow) == before
    assert flow.outbox.fetch(correction_id)["declared_count"] == 1

    # The competitor commits on its own; the retry then sees it.
    monkeypatch.setattr(lead, "append_packets_in", original)
    if competitor == "acknowledge":
        flow.outbox.acknowledge(
            correction_id,
            observed_count=first["declared_count"],
            payload_sha256=first["payload_sha256"],
        )
        retry = _escalate(configured_repo, merge_sha, "preview-hydrate also fails")
        assert retry.exit_code == 0, retry.stderr
        assert json.loads(retry.stdout)["declared_count"] == 3
        assert _correction_row(flow, correction_id)["state"] == "pending"
    else:
        flow.database.execute(
            "UPDATE lead_corrections SET state = 'resolved' WHERE correction_id = ?",
            (correction_id,),
        )
        retry = _escalate(configured_repo, merge_sha, "preview-hydrate also fails")
        assert retry.exit_code == 1
        assert json.loads(retry.stdout)["code"] == "correction_closed"


def test_a_reason_only_escalation_appends_to_an_acknowledged_correction(
    configured_repo: tuple[Path, Path], custody: Any
) -> None:
    """Critic M1, the live shape: the correction is acknowledged, the
    ledger row has moved on to ``corrected`` and no new ledger failure
    exists. The Reviewer's new ``--reason`` alone still appends one packet
    the lead's fetch returns; the same reason replays ``unchanged`` and a
    different reason appends another."""

    flow, merge_sha = custody
    first = _first_escalation(configured_repo, flow, merge_sha)
    correction_id = first["correction_id"]
    flow.outbox.acknowledge(
        correction_id,
        observed_count=first["declared_count"],
        payload_sha256=first["payload_sha256"],
    )
    flow.database.execute(
        "UPDATE ci_merge_ledger SET state = 'corrected' WHERE project_key = 'demo' "
        "AND merge_sha = ?",
        (merge_sha,),
    )
    reason = "integration smoke still fails on the merged tree"

    result = _escalate(configured_repo, merge_sha, reason)

    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["state"] == "appended"
    assert payload["correction_id"] == correction_id
    fetched = flow.outbox.fetch(correction_id)
    assert fetched["state"] == "pending"
    assert fetched["declared_count"] == first["declared_count"] + 1
    assert fetched["packets"][: first["declared_count"]] == first["packets"]
    packet = fetched["packets"][-1]
    assert packet["group_key"] == escalation_reason_key(merge_sha, reason)
    assert reason in packet["evidence"]
    assert packet["required_tests"]
    assert packet["reviewed_sha"] == first["reviewed_sha"]
    (event,) = _appended_events(flow)
    assert event["prior_state"] == "acknowledged"
    assert event["added_count"] == 1
    ledger_state = flow.database.scalar(
        "SELECT state FROM ci_merge_ledger WHERE project_key = 'demo' "
        "AND merge_sha = ?",
        (merge_sha,),
    )
    assert ledger_state == "corrected"

    before = _ci_custody_dumps(flow)
    replay = _escalate(configured_repo, merge_sha, f"  {reason} ")
    assert replay.exit_code == 0, replay.stderr
    assert json.loads(replay.stdout)["state"] == "unchanged"
    assert _ci_custody_dumps(flow) == before

    other = _escalate(configured_repo, merge_sha, "the migration check fails too")
    assert other.exit_code == 0, other.stderr
    assert json.loads(other.stdout)["state"] == "appended"
    grown = flow.outbox.fetch(correction_id)
    assert grown["declared_count"] == first["declared_count"] + 2
    assert grown["packets"][-1]["group_key"] == escalation_reason_key(
        merge_sha, "the migration check fails too"
    )


def test_an_append_refuses_while_a_candidate_holds_the_reservation(
    configured_repo: tuple[Path, Path], custody: Any
) -> None:
    """Critic S1: a replacement candidate already reserved the correction.
    Appending would move the correction under a candidate built against
    the old payload, so the command refuses typed with zero writes and
    names the reservation and the candidate."""

    flow, merge_sha = custody
    first = _first_escalation(configured_repo, flow, merge_sha)
    correction_id = first["correction_id"]
    candidate_sha = "c" * 40
    reservation_id = correction_reservation_event_id("demo", correction_id, 0)
    with flow.database.transaction() as connection:
        flow.events.append(
            connection,
            EventInput(
                event_id=reservation_id,
                event_type="lead_correction.reserved",
                aggregate_type="lead_correction",
                aggregate_id=correction_id,
                payload={
                    "project_key": "demo",
                    "replacement_candidate_sha": candidate_sha,
                    "replacement_event_id": "replacement-event-1",
                },
            ),
        )
    _record_second_failure(flow, merge_sha)
    notified: list[Any] = []
    flow.outbox.subscribe(notified.append)
    before = _ci_custody_dumps(flow)

    result = _escalate(configured_repo, merge_sha, "preview-hydrate also fails")

    assert result.exit_code == 1
    refusal = json.loads(result.stdout)
    assert refusal["code"] == "correction_reserved_by_candidate"
    assert candidate_sha in refusal["error"]
    assert reservation_id in refusal["error"]
    assert "submit-review --candidate-sha" in refusal["error"]
    assert _ci_custody_dumps(flow) == before
    assert _appended_events(flow) == []
    assert notified == []
    assert flow.outbox.fetch(correction_id)["packets"] == first["packets"]


def test_a_published_and_offered_wake_is_rearmed_in_place(
    configured_repo: tuple[Path, Path], custody: Any
) -> None:
    """Critic S2: a wake still in flight (channel event published, intake
    row offered) is reset in place -- same row ids, attempts kept -- not
    deleted, so the watchdog's receipts stay unique and delivery restarts
    from the first step."""

    flow, merge_sha = custody
    first = _first_escalation(configured_repo, flow, merge_sha)
    correction_id = first["correction_id"]
    with tempfile.TemporaryDirectory() as socket_dir:
        hub = _hub(flow, socket_dir)
        assert (
            asyncio.run(
                hub.publish(
                    kind=CORRECTION_READY,
                    packet_id=correction_id,
                    cell_id="cell-append",
                    session_id=SESSION,
                )
            )
            == "pending"
        )
        stamp = flow.clock.isoformat()
        event_id = flow.database.scalar(
            "SELECT event_id FROM channel_events WHERE kind = ? AND packet_id = ?",
            (CORRECTION_READY, correction_id),
        )
        flow.database.execute(
            "UPDATE channel_events SET state = 'published', published_at = ?, "
            "attempts = 2, updated_at = ? WHERE event_id = ?",
            (stamp, stamp, event_id),
        )
        flow.database.execute(
            "INSERT INTO lead_intake_deliveries(delivery_id, kind, packet_id, "
            "cell_id, session_id, surface_uuid, state, attempts, claimed_at, "
            "updated_at, offer_token, offered_at) VALUES (?, ?, ?, "
            "'cell-append', ?, '33333333-3333-4333-8333-333333333333', "
            "'offered', 3, ?, ?, 'token-1', ?)",
            ("d" * 32, CORRECTION_READY, correction_id, SESSION, stamp, stamp, stamp),
        )
        _record_second_failure(flow, merge_sha)

        result = _escalate(configured_repo, merge_sha, "preview-hydrate also fails")

        assert result.exit_code == 0, result.stderr
        _assert_rearmed(flow, correction_id, intake_attempts=3)
        rows = flow.database.execute(
            "SELECT event_id, attempts FROM channel_events WHERE kind = ? "
            "AND packet_id = ?",
            (CORRECTION_READY, correction_id),
        ).fetchall()
        assert [tuple(row) for row in rows] == [(event_id, 2)]
