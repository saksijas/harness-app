"""Verify the durable correction outbox that returns packets to the lead."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_outbox import (
    CorrectionConfirmationRefused,
    CorrectionPayloadError,
    CorrectionRecoveryRefused,
    LeadCorrectionOutbox,
    active_correction_reservation_in,
    canonical_packets_json,
    payload_digest,
    reserve_correction_binding_in,
    resolve_correction_by_recovery_in,
)
from hermes_orchestrator.manifests import MANIFEST_VERSION, CandidateManifest
from hermes_orchestrator.verdicts import CorrectionPacket

SHA = "a" * 40
# The width the receiving lead truncated an authoritative payload to
# (`cut -c1-2400`) before confirming three of four findings.
TRUNCATION = 2400
# Four findings, each with a distinguishing marker that must survive the
# supported fetch intact.
FINDINGS = (
    ("Critical", "F1-unbounded-retry"),
    ("Important", "F2-missing-index"),
    ("Important", "F3-silent-except"),
    ("Important", "F4-stale-cache-read"),
)


def packet(**overrides: object) -> CorrectionPacket:
    values: dict[str, object] = {
        "severity": "Critical",
        "repository": "j-paterson/demo",
        "branch": "feature/eng-9",
        "pr_number": 14,
        "reviewed_sha": SHA,
        "evidence": "tests fail",
        "acceptance_criterion": "tests pass",
        "required_correction": "fix",
        "required_tests": ("test_fix",),
    }
    values.update(overrides)
    return CorrectionPacket(**values)  # type: ignore[arg-type]


def four_findings() -> tuple[CorrectionPacket, ...]:
    """A genuinely large four-finding correction, as in the incident."""

    return tuple(
        packet(
            severity=severity,
            evidence=f"{marker}: " + f"reviewer evidence for {marker}. " * 40,
            acceptance_criterion=f"{marker} is covered by a regression test",
            required_correction=f"correct {marker} at its call site",
            required_tests=(f"test_{marker.replace('-', '_')}",),
        )
        for severity, marker in FINDINGS
    )


def acknowledged_events(database: Database) -> int:
    return int(
        database.scalar(  # type: ignore[arg-type]
            "SELECT count(*) FROM events "
            "WHERE event_type = 'lead_correction.acknowledged'"
        )
    )


def assert_untouched(database: Database, correction_id: str) -> None:
    """A refused confirmation leaves zero durable trace."""

    row = database.execute(
        "SELECT state, acknowledged_at FROM lead_corrections "
        "WHERE correction_id = ?",
        (correction_id,),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["acknowledged_at"] is None
    assert acknowledged_events(database) == 0


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def outbox(database: Database) -> LeadCorrectionOutbox:
    ids = iter(f"corr-{n}" for n in range(1, 10))
    return LeadCorrectionOutbox(
        database=database,
        events=EventStore(database),
        project_for_issue=lambda issue_id: "demo",
        ids=lambda: next(ids),
    )


def test_delivery_is_durable_and_pending(outbox: LeadCorrectionOutbox) -> None:
    delivered = outbox.deliver("ENG-9", (packet(),))
    assert delivered.correction_id == "corr-1"
    assert delivered.state == "pending"
    assert delivered.reviewed_sha == SHA
    assert outbox.pending("demo") == (delivered,)
    assert outbox.pending() == (delivered,)
    assert delivered.as_dict()["packets"][0]["severity"] == "Critical"


def test_ci_correction_authorizes_changed_head_without_special_status(
    outbox: LeadCorrectionOutbox,
) -> None:
    correction = outbox.deliver("ENG-9", (packet(),), source="ci_failure")
    candidate = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id="evt-corrected-head",
        status="FABLE_READY",
        candidate_sha="b" * 40,
        base_sha="c" * 40,
        branch="feature/eng-9",
        linear_issues=("ENG-9",),
        changed_files=("src/fix.py",),
        verification=(),
        blockers=(),
        created_at="2026-09-06T00:00:00+00:00",
    )

    assert (
        outbox.authorized_rework("demo", candidate, packet())
        == correction.correction_id
    )


def test_acknowledgement_is_explicit_and_idempotent(
    outbox: LeadCorrectionOutbox, database: Database
) -> None:
    delivered = outbox.deliver("ENG-9", (packet(),), source="qa_rejection")
    document = outbox.fetch(delivered.correction_id)
    acknowledged = outbox.acknowledge(
        delivered.correction_id,
        observed_count=document["declared_count"],
        payload_sha256=document["payload_sha256"],
    )
    assert acknowledged.state == "acknowledged"
    assert outbox.pending() == ()
    # Replaying the same complete, correct confirmation changes nothing.
    replayed = outbox.acknowledge(
        delivered.correction_id,
        observed_count=document["declared_count"],
        payload_sha256=document["payload_sha256"],
    )
    assert replayed.state == "acknowledged"
    assert acknowledged_events(database) == 1
    with pytest.raises(KeyError):
        outbox.acknowledge(
            "missing", observed_count=1, payload_sha256=document["payload_sha256"]
        )


def test_fetch_returns_the_whole_record_past_a_truncated_read(
    outbox: LeadCorrectionOutbox,
) -> None:
    """INFRA-193: the supported intake is complete by construction.

    The stored payload is far larger than the terminal window the
    receiving lead truncated it to, and the fetch returns every packet
    with every field — including the fourth finding that a `cut -c1-2400`
    read of `packets_json` silently dropped.
    """

    packets = four_findings()
    delivered = outbox.deliver("ENG-9", packets)

    document = outbox.fetch(delivered.correction_id)
    serialized = json.dumps(document, sort_keys=True)
    assert len(serialized) > TRUNCATION * 2

    assert document["declared_count"] == 4
    assert len(document["packets"]) == 4
    assert document["payload_sha256"] == payload_digest(packets)
    assert document["correction_id"] == delivered.correction_id
    assert document["state"] == "pending"
    for _, marker in FINDINGS:
        assert marker in serialized
    # The exact loss: the fourth finding lives beyond the truncation.
    assert "F4-stale-cache-read" not in serialized[:TRUNCATION]
    # Every field of the last packet survives, not just its marker.
    fourth = document["packets"][3]
    assert fourth["severity"] == "Important"
    assert fourth["required_tests"] == ["test_F4_stale_cache_read"]
    assert fourth["acceptance_criterion"].startswith("F4-stale-cache-read")
    assert fourth["evidence"].endswith("reviewer evidence for F4-stale-cache-read. ")


def test_confirmation_short_by_one_finding_is_refused(
    outbox: LeadCorrectionOutbox, database: Database
) -> None:
    """THE RECURRENCE: three findings read, four durably stored.

    A confirmation that reports one fewer packet than is stored is
    refused fail-closed — zero durable writes, still pending, still
    retryable once the whole record has actually been fetched.
    """

    delivered = outbox.deliver("ENG-9", four_findings())
    document = outbox.fetch(delivered.correction_id)

    with pytest.raises(CorrectionConfirmationRefused) as refusal:
        outbox.acknowledge(
            delivered.correction_id,
            observed_count=3,
            payload_sha256=document["payload_sha256"],
        )
    message = str(refusal.value)
    assert "declares 4 packets" in message
    assert "observed 3" in message
    # The refusal names the mismatch without dumping the payload.
    assert "F4-stale-cache-read" not in message

    assert_untouched(database, delivered.correction_id)
    assert [item.correction_id for item in outbox.pending("demo")] == [
        delivered.correction_id
    ]
    # Retryable: the complete, honest confirmation still lands.
    accepted = outbox.acknowledge(
        delivered.correction_id,
        observed_count=document["declared_count"],
        payload_sha256=document["payload_sha256"],
    )
    assert accepted.state == "acknowledged"
    assert acknowledged_events(database) == 1


def test_confirmation_with_a_wrong_digest_is_refused(
    outbox: LeadCorrectionOutbox, database: Database
) -> None:
    """A right count over the wrong bytes is still not a complete read."""

    delivered = outbox.deliver("ENG-9", four_findings())

    with pytest.raises(CorrectionConfirmationRefused) as refusal:
        outbox.acknowledge(
            delivered.correction_id,
            observed_count=4,
            payload_sha256="0" * 64,
        )
    message = str(refusal.value)
    assert "payload_sha256 mismatch" in message
    assert "F4-stale-cache-read" not in message

    assert_untouched(database, delivered.correction_id)


def test_fetch_fails_closed_on_a_malformed_stored_payload(
    outbox: LeadCorrectionOutbox, database: Database
) -> None:
    """A truncated or incomplete row yields no document at all."""

    delivered = outbox.deliver("ENG-9", four_findings())

    def store(payload: str) -> None:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE lead_corrections SET packets_json = ? "
                "WHERE correction_id = ?",
                (payload, delivered.correction_id),
            )

    store(canonical_packets_json(four_findings())[:TRUNCATION])
    with pytest.raises(CorrectionPayloadError, match="unparseable JSON"):
        outbox.fetch(delivered.correction_id)

    store(json.dumps([{"severity": "Critical"}]))
    with pytest.raises(CorrectionPayloadError, match="packet 0 is incomplete"):
        outbox.fetch(delivered.correction_id)

    store(json.dumps([]))
    with pytest.raises(CorrectionPayloadError, match="non-empty list"):
        outbox.fetch(delivered.correction_id)

    # Nothing partial is confirmable either.
    with pytest.raises(CorrectionPayloadError):
        outbox.acknowledge(
            delivered.correction_id, observed_count=1, payload_sha256="0" * 64
        )
    assert acknowledged_events(database) == 0


def stored_packet_dicts() -> list[dict[str, object]]:
    """The exact durable form of a one-packet correction."""

    return list(json.loads(canonical_packets_json((packet(),))))


def test_fetch_fails_closed_on_a_coerced_required_tests_string(
    outbox: LeadCorrectionOutbox, database: Database
) -> None:
    """A `required_tests` STRING is refused, never split into characters.

    Coercion is the third way to be wrong: neither a parse error nor the
    stored record, but a silent rewrite of it. `"test_x"` must not become
    the six single-character "tests" `["t","e","s","t","_","x"]`.
    """

    delivered = outbox.deliver("ENG-9", (packet(),))
    corrupted = stored_packet_dicts()
    corrupted[0]["required_tests"] = "test_x"
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_corrections SET packets_json = ? WHERE correction_id = ?",
            (json.dumps(corrupted), delivered.correction_id),
        )

    with pytest.raises(CorrectionPayloadError) as refusal:
        outbox.fetch(delivered.correction_id)
    message = str(refusal.value)
    assert "required_tests must be a list of strings" in message
    assert "no partial record is returned" in message
    # Zero partial document: nothing is returned, and the corruption the
    # coercing reconstruction produced never reaches a caller.
    assert "['t', 'e', 's', 't', '_', 'x']" not in message
    # get() and pending() fail closed identically, and no confirmation is
    # possible over the rewritten payload.
    with pytest.raises(CorrectionPayloadError):
        outbox.get(delivered.correction_id)
    with pytest.raises(CorrectionPayloadError):
        outbox.pending("demo")
    with pytest.raises(CorrectionPayloadError):
        outbox.acknowledge(
            delivered.correction_id, observed_count=1, payload_sha256="0" * 64
        )
    assert acknowledged_events(database) == 0


def test_fetch_fails_closed_on_an_unknown_stored_packet_field(
    outbox: LeadCorrectionOutbox, database: Database
) -> None:
    """An extra stored field is refused, never silently dropped.

    A field present in the durable row but absent from the fetched
    document would make the fetch a lossy summary of the record the lead
    delegates from.
    """

    delivered = outbox.deliver("ENG-9", (packet(),))
    corrupted = stored_packet_dicts()
    corrupted[0]["reviewer_note"] = "F5-unknown-field"
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_corrections SET packets_json = ? WHERE correction_id = ?",
            (json.dumps(corrupted), delivered.correction_id),
        )

    with pytest.raises(CorrectionPayloadError) as refusal:
        outbox.fetch(delivered.correction_id)
    message = str(refusal.value)
    assert "unknown field(s): reviewer_note" in message
    assert "no partial record is returned" in message

    with pytest.raises(CorrectionPayloadError):
        outbox.get(delivered.correction_id)
    with pytest.raises(CorrectionPayloadError):
        outbox.pending("demo")
    with pytest.raises(CorrectionPayloadError):
        outbox.acknowledge(
            delivered.correction_id, observed_count=1, payload_sha256="0" * 64
        )
    assert acknowledged_events(database) == 0


def test_fetch_fails_closed_on_wrong_stored_scalar_types(
    outbox: LeadCorrectionOutbox, database: Database
) -> None:
    """Wrong scalar types are rejected, not normalized into the record."""

    delivered = outbox.deliver("ENG-9", (packet(),))

    def store_field(field: str, value: object) -> None:
        corrupted = stored_packet_dicts()
        corrupted[0][field] = value
        with database.transaction() as connection:
            connection.execute(
                "UPDATE lead_corrections SET packets_json = ? "
                "WHERE correction_id = ?",
                (json.dumps(corrupted), delivered.correction_id),
            )

    store_field("pr_number", "14")
    with pytest.raises(CorrectionPayloadError, match="pr_number must be an integer"):
        outbox.fetch(delivered.correction_id)

    store_field("severity", 3)
    with pytest.raises(CorrectionPayloadError, match="field severity must be a string"):
        outbox.fetch(delivered.correction_id)

    store_field("required_tests", ["test_ok", 7])
    with pytest.raises(
        CorrectionPayloadError, match=r"required_tests\[1\] must be a string"
    ):
        outbox.fetch(delivered.correction_id)

    store_field("required_tests", {"0": "test_ok"})
    with pytest.raises(
        CorrectionPayloadError, match="required_tests must be a list of strings"
    ):
        outbox.fetch(delivered.correction_id)


@pytest.mark.parametrize(
    ("field", "corruption", "expectation"),
    [
        ("severity", "Bogus", "unknown severity"),
        ("reviewed_sha", "x", "invalid reviewed_sha"),
        ("evidence", "", "invalid evidence"),
        ("required_tests", [], "invalid required_tests"),
        ("required_tests", [""], "invalid required_tests"),
    ],
)
def test_fetch_fails_closed_on_stored_packet_value_violations(
    outbox: LeadCorrectionOutbox,
    database: Database,
    field: str,
    corruption: object,
    expectation: str,
) -> None:
    """A stored packet the strict verdict schema would reject is refused.

    Right keys and right Python types are not the schema: the severity
    vocabulary, the 40-hex reviewed SHA, the non-empty required text and
    the non-empty list of non-empty required tests are `CorrectionPacket`
    VALUE constraints. A durable packet violating one is as malformed as
    an unparseable row, and the fetch must return no document at all
    rather than hand the lead a finding no reviewer could have written.
    """

    delivered = outbox.deliver("ENG-9", (packet(),))
    corrupted = stored_packet_dicts()
    corrupted[0][field] = corruption
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_corrections SET packets_json = ? WHERE correction_id = ?",
            (json.dumps(corrupted), delivered.correction_id),
        )

    with pytest.raises(CorrectionPayloadError, match=expectation) as refusal:
        outbox.fetch(delivered.correction_id)
    assert "no partial record is returned" in str(refusal.value)
    # get() and pending() fail closed identically, and no confirmation is
    # possible over the invalid payload: zero partial document anywhere.
    with pytest.raises(CorrectionPayloadError):
        outbox.get(delivered.correction_id)
    with pytest.raises(CorrectionPayloadError):
        outbox.pending("demo")
    with pytest.raises(CorrectionPayloadError):
        outbox.acknowledge(
            delivered.correction_id,
            observed_count=1,
            payload_sha256=payload_digest((packet(),)),
        )
    assert_untouched(database, delivered.correction_id)


def test_delivery_requires_one_bound_candidate(outbox: LeadCorrectionOutbox) -> None:
    with pytest.raises(ValueError, match="at least one"):
        outbox.deliver("ENG-9", ())
    with pytest.raises(ValueError, match="same candidate"):
        outbox.deliver("ENG-9", (packet(), packet(reviewed_sha="b" * 40)))


def test_deliver_in_persists_on_the_callers_connection_and_rolls_back_with_it(
    outbox: LeadCorrectionOutbox, database: Database
) -> None:
    """INFRA-222 reopen: ``deliver_in`` lets a larger settlement
    transaction (``ReviewService.record_verdict_in``, and through it
    ``MergerTurnService``'s atomic rework settlement) journal the
    canonical ``lead_corrections`` row on ITS OWN connection -- durable
    only when that caller's own transaction commits, and rolled back
    with it otherwise. Notification is a strictly separate, explicit
    post-commit step (``notify``): ``deliver_in`` itself never signals
    subscribers.
    """

    notified: list[str] = []
    outbox.subscribe(lambda correction: notified.append(correction.correction_id))

    with database.transaction() as connection:
        correction = outbox.deliver_in(connection, "ENG-9", (packet(),))
    assert correction.correction_id == "corr-1"
    assert correction.state == "pending"
    assert outbox.pending("demo") == (correction,)
    # No notification runs inside (or immediately after) ``deliver_in``
    # itself -- the caller decides exactly when, post-commit.
    assert notified == []
    outbox.notify(correction)
    assert notified == [correction.correction_id]
    # A second ``notify`` for the identical correction is the caller's
    # own responsibility to avoid; ``notify`` itself is not the dedup
    # boundary -- the durable row (and ``deliver``'s dedup-on-insert) is.

    # A caller whose OWN transaction fails AFTER calling ``deliver_in``
    # rolls the insert (and its ``lead_correction.queued`` event) back
    # with it -- nothing durable survives, and no listener ever sees it.
    with (
        pytest.raises(RuntimeError, match="boom"),
        database.transaction() as connection,
    ):
        outbox.deliver_in(connection, "ENG-10", (packet(reviewed_sha="b" * 40),))
        raise RuntimeError("boom")
    assert outbox.pending("demo") == (correction,)
    row = database.execute(
        "SELECT 1 FROM lead_corrections WHERE issue_id = 'ENG-10'"
    ).fetchone()
    assert row is None
    journaled = database.execute(
        "SELECT 1 FROM events WHERE event_type = 'lead_correction.queued' "
        "AND aggregate_id = 'ENG-10'"
    ).fetchone()
    assert journaled is None
    assert notified == [correction.correction_id]

    # ``deliver_in`` dedups against an existing pending row exactly like
    # ``deliver`` -- a second call for the same candidate returns the
    # SAME correction rather than inserting again.
    with database.transaction() as connection:
        deduped = outbox.deliver_in(connection, "ENG-9", (packet(),))
    assert deduped.correction_id == correction.correction_id
    assert outbox.pending("demo") == (correction,)


# --- INFRA-375 correction fa0aa94f: ``resolve_correction_by_recovery_in``,
# the escalated-origin CI-repair recovery's own resolution primitive --
# never a reservation or a replacement candidate, unlike
# ``retire_correction_in``.


def test_resolve_correction_by_recovery_in_resolves_with_typed_provenance(
    outbox: LeadCorrectionOutbox, database: Database
) -> None:
    correction = outbox.deliver("ENG-9", (packet(),), source="ci_failure")
    assert correction.state == "pending"

    with database.transaction() as connection:
        outcome = resolve_correction_by_recovery_in(
            connection,
            outbox._events,
            project_key="demo",
            correction_id=correction.correction_id,
            issue_id="ENG-9",
            branch=correction.branch,
            reviewed_sha=correction.reviewed_sha,
            payload_sha256=correction.payload_sha256,
            resolution_reason="ci_repair_recovered",
            corrective_merge_sha="b" * 40,
            custody_id="custody-1",
            now=datetime(2026, 9, 18, tzinfo=UTC),
        )
    assert outcome.replayed is False
    assert outbox.get(correction.correction_id).state == "resolved"
    events = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'lead_correction.resolved' AND aggregate_id = ?",
        (correction.correction_id,),
    ).fetchall()
    assert len(events) == 1
    payload = json.loads(events[0]["payload_json"])
    assert payload["resolution_reason"] == "ci_repair_recovered"
    assert payload["corrective_merge_sha"] == "b" * 40
    assert payload["custody_id"] == "custody-1"
    # No reservation vocabulary leaks into a recovery's own resolution.
    assert "replacement_candidate_sha" not in payload
    assert "reservation_event_id" not in payload


def test_resolve_correction_by_recovery_in_replay_is_a_zero_write_no_op(
    outbox: LeadCorrectionOutbox, database: Database
) -> None:
    correction = outbox.deliver("ENG-9", (packet(),), source="ci_failure")
    kwargs = dict(
        project_key="demo",
        correction_id=correction.correction_id,
        issue_id="ENG-9",
        branch=correction.branch,
        reviewed_sha=correction.reviewed_sha,
        payload_sha256=correction.payload_sha256,
        resolution_reason="ci_repair_recovered",
        corrective_merge_sha="b" * 40,
        custody_id="custody-1",
        now=datetime(2026, 9, 18, tzinfo=UTC),
    )
    with database.transaction() as connection:
        resolve_correction_by_recovery_in(connection, outbox._events, **kwargs)
    events_before = database.scalar("SELECT COUNT(*) FROM events")

    with database.transaction() as connection:
        replay = resolve_correction_by_recovery_in(
            connection, outbox._events, **kwargs
        )
    assert replay.replayed is True
    assert database.scalar("SELECT COUNT(*) FROM events") == events_before


def test_resolve_correction_by_recovery_in_refuses_an_active_reservation(
    outbox: LeadCorrectionOutbox, database: Database
) -> None:
    """INFRA-375 correction 40365d03: a DIFFERENT replacement candidate
    durably reserved this EXACT correction (``reserve_correction_binding_
    in`` -- the same durable compare-and-set the production submission
    boundary uses BEFORE its own manifest publication and writer
    handoff) before any recovery ever ran. A recovery never holds a
    reservation of its own, so this refuses with zero writes -- the
    correction stays exactly as reserved, never resolved out from under
    the live reservation -- and a replay of the same refused call is
    equally a zero-write no-op."""

    correction = outbox.deliver("ENG-9", (packet(),), source="ci_failure")
    replacement_sha = "9" * 40
    binding = {
        "correctionId": correction.correction_id,
        "reviewedSha": correction.reviewed_sha,
        "payloadSha256": correction.payload_sha256,
        "projectKey": "demo",
        "issueId": "ENG-9",
        "branch": correction.branch,
        "replacementCandidateSha": replacement_sha,
    }
    with database.transaction() as connection:
        reservation = reserve_correction_binding_in(
            connection,
            outbox._events,
            binding=binding,
            candidate_sha=replacement_sha,
            replacement_event_id="evt-replacement-reservation",
            now=datetime(2026, 9, 18, tzinfo=UTC),
        )
    assert reservation.replayed is False

    kwargs = dict(
        project_key="demo",
        correction_id=correction.correction_id,
        issue_id="ENG-9",
        branch=correction.branch,
        reviewed_sha=correction.reviewed_sha,
        payload_sha256=correction.payload_sha256,
        resolution_reason="ci_repair_recovered",
        corrective_merge_sha="b" * 40,
        custody_id="custody-1",
        now=datetime(2026, 9, 18, tzinfo=UTC),
    )
    events_before = database.scalar("SELECT COUNT(*) FROM events")
    for _ in range(2):
        with (
            pytest.raises(CorrectionRecoveryRefused, match="is reserved by"),
            database.transaction() as connection,
        ):
            resolve_correction_by_recovery_in(connection, outbox._events, **kwargs)
        assert database.scalar("SELECT COUNT(*) FROM events") == events_before

    assert outbox.get(correction.correction_id).state == "pending"
    still_active = active_correction_reservation_in(
        database, project_key="demo", correction_id=correction.correction_id
    )
    assert still_active is not None
    assert still_active.candidate_sha == replacement_sha


def test_resolve_correction_by_recovery_in_refuses_a_different_recovery_identity(
    outbox: LeadCorrectionOutbox, database: Database
) -> None:
    """A correction already resolved by a DIFFERENT recovery identity (a
    different corrective merge sha or custody id) is refused, never
    silently treated as a replay of THIS recovery."""

    correction = outbox.deliver("ENG-9", (packet(),), source="ci_failure")
    with database.transaction() as connection:
        resolve_correction_by_recovery_in(
            connection,
            outbox._events,
            project_key="demo",
            correction_id=correction.correction_id,
            issue_id="ENG-9",
            branch=correction.branch,
            reviewed_sha=correction.reviewed_sha,
            payload_sha256=correction.payload_sha256,
            resolution_reason="ci_repair_recovered",
            corrective_merge_sha="b" * 40,
            custody_id="custody-1",
            now=datetime(2026, 9, 18, tzinfo=UTC),
        )

    with (
        pytest.raises(CorrectionRecoveryRefused, match="different identity"),
        database.transaction() as connection,
    ):
        resolve_correction_by_recovery_in(
            connection,
            outbox._events,
            project_key="demo",
            correction_id=correction.correction_id,
            issue_id="ENG-9",
            branch=correction.branch,
            reviewed_sha=correction.reviewed_sha,
            payload_sha256=correction.payload_sha256,
            resolution_reason="ci_repair_recovered",
            corrective_merge_sha="c" * 40,
            custody_id="custody-2",
            now=datetime(2026, 9, 18, tzinfo=UTC),
        )


def test_resolve_correction_by_recovery_in_refuses_stale_and_unknown_identity(
    outbox: LeadCorrectionOutbox, database: Database
) -> None:
    correction = outbox.deliver("ENG-9", (packet(),), source="ci_failure")

    with (
        pytest.raises(CorrectionRecoveryRefused, match="no correction"),
        database.transaction() as connection,
    ):
        resolve_correction_by_recovery_in(
            connection,
            outbox._events,
            project_key="demo",
            correction_id="does-not-exist",
            issue_id="ENG-9",
            branch=correction.branch,
            reviewed_sha=correction.reviewed_sha,
            payload_sha256=correction.payload_sha256,
            resolution_reason="ci_repair_recovered",
            corrective_merge_sha="b" * 40,
            custody_id="custody-1",
            now=datetime(2026, 9, 18, tzinfo=UTC),
        )

    with (
        pytest.raises(CorrectionRecoveryRefused, match="issue_id"),
        database.transaction() as connection,
    ):
        resolve_correction_by_recovery_in(
            connection,
            outbox._events,
            project_key="demo",
            correction_id=correction.correction_id,
            issue_id="ENG-99",
            branch=correction.branch,
            reviewed_sha=correction.reviewed_sha,
            payload_sha256=correction.payload_sha256,
            resolution_reason="ci_repair_recovered",
            corrective_merge_sha="b" * 40,
            custody_id="custody-1",
            now=datetime(2026, 9, 18, tzinfo=UTC),
        )
    assert outbox.get(correction.correction_id).state == "pending"


# ---------------------------------------------------------------------------
# INFRA-313 (slice B): a reviewer return plans a graph-visible rework packet
# ---------------------------------------------------------------------------

REWORK_SESSION = "33333333-3333-4333-8333-333333333333"


def seed_rework_preconditions(
    database: Database,
    tmp_path: Path,
    *,
    issue_id: str = "ENG-9",
    cell: bool = True,
    lease: bool = True,
    materialize_lane: bool = True,
) -> str:
    """The durable facts a rework packet is bound to: the corrected
    issue (``in_development``, as it is after a return), the project's
    active development cell, and the issue lane's live lease at a REAL
    directory (``SubagentPackets.create`` refuses a path that does not
    exist). Returns the lane path."""

    from tests.test_project_work_graph import text_worktree_identity

    lane = tmp_path / f"lane-{issue_id.lower()}"
    if materialize_lane:
        lane.mkdir(exist_ok=True)
    stamp = "2026-09-19T00:00:00+00:00"
    with database.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO admitted_issues("
            "issue_id, project_key, priority, state, admitted_at, updated_at"
            ") VALUES (?, 'demo', 1, 'in_development', ?, ?)",
            (issue_id, stamp, stamp),
        )
        if cell:
            connection.execute(
                "INSERT OR IGNORE INTO project_cells("
                "cell_id, project_key, state, profile_alias, session_id, "
                "lane_role, created_at, updated_at) VALUES "
                "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
                (REWORK_SESSION, stamp, stamp),
            )
        if lease:
            connection.execute(
                "INSERT INTO worktree_leases("
                "lease_id, project_key, issue_id, repo_path, path, branch, "
                "remote, state, acquired_at, updated_at, worktree_identity) "
                "VALUES (?, 'demo', ?, '/repo', ?, 'feature/eng-9', 'origin', "
                "'active', ?, ?, ?)",
                (
                    f"lease-{issue_id}",
                    issue_id,
                    str(lane),
                    stamp,
                    stamp,
                    text_worktree_identity(str(lane)),
                ),
            )
    return str(lane)


def rework_rows(database: Database, correction_id: str = "corr-1") -> dict:
    row = database.execute(
        "SELECT * FROM subagent_packets WHERE packet_id = ?",
        (f"rework:{correction_id}",),
    ).fetchone()
    return {} if row is None else dict(row)


def event_count(database: Database, event_type: str | None = None) -> int:
    if event_type is None:
        return int(database.scalar("SELECT COUNT(*) FROM events"))
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ?", (event_type,)
        )
    )


def queued_rework_payload(database: Database, correction_id: str = "corr-1") -> dict:
    row = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'lead_correction.queued' AND correlation_id = ?",
        (correction_id,),
    ).fetchone()
    return json.loads(str(row["payload_json"]))["rework_packet"]


def test_delivery_plans_the_rework_packet_in_the_delivery_transaction(
    outbox: LeadCorrectionOutbox, database: Database, tmp_path: Path
) -> None:
    """INFRA-313: ``deliver_in`` (the production insert every
    corrections_required verdict runs through) plans exactly ONE
    ``planned`` ``subagent_packets`` row -- ``rework:<correction_id>``,
    bound to the active development cell and the issue lane's lease
    path -- through the packet ledger's own ``create``, in the SAME
    transaction as the ``lead_corrections`` insert, and journals the
    outcome on the ``lead_correction.queued`` event."""

    from hermes_orchestrator.lead_outbox import (
        REWORK_PACKET_KIND,
        REWORK_PACKET_PLANNED_EVENT,
        rework_packet_id,
    )

    lane = seed_rework_preconditions(database, tmp_path)

    delivered = outbox.deliver("ENG-9", (packet(),))

    assert delivered.correction_id == "corr-1"
    assert rework_packet_id("corr-1") == "rework:corr-1"
    row = rework_rows(database)
    assert row["packet_id"] == "rework:corr-1"
    assert row["issue_id"] == "ENG-9"
    assert row["project_key"] == "demo"
    assert row["cell_id"] == "cell-1"
    assert row["session_id"] == REWORK_SESSION
    assert row["generation"] == 1
    assert row["model_tier"] == "sonnet"
    assert row["effort"] == "medium"
    assert row["state"] == "planned"
    assert row["worktree"] == lane
    assert row["worktree_identity"] is not None
    # Scope: the correction packet declares no file list, so the
    # declared tests are the scope (``test_fix`` is not path-like, so it
    # is carried verbatim).
    assert json.loads(row["allowed_files_json"]) == ["test_fix"]
    assert row["red_test"] == "test_fix"
    assert json.loads(row["verification_json"]) == ["test_fix"]
    assert row["invariants"].startswith(
        f"rework of correction corr-1 (reviewed {SHA}): tests pass"
    )
    assert row["resource_note"] == (
        f"{REWORK_PACKET_KIND}: correction corr-1 (codex_review) reviewed "
        f"{SHA} on feature/eng-9 PR #14; lane {lane}"
    )
    parent_edge = database.execute(
        "SELECT project_key FROM work_edges WHERE from_node = "
        "'packet:rework:corr-1' AND to_node = 'issue:ENG-9' AND kind = 'parent'"
    ).fetchone()
    assert parent_edge is not None and parent_edge["project_key"] == "demo"

    assert event_count(database, "subagent_packet.planned") == 1
    assert event_count(database, REWORK_PACKET_PLANNED_EVENT) == 1
    planned = database.execute(
        "SELECT aggregate_id, correlation_id, payload_json FROM events "
        "WHERE event_type = ?",
        (REWORK_PACKET_PLANNED_EVENT,),
    ).fetchone()
    assert planned["aggregate_id"] == "corr-1"
    assert planned["correlation_id"] == "rework:corr-1"
    assert json.loads(planned["payload_json"]) == {
        "kind": REWORK_PACKET_KIND,
        "packet_id": "rework:corr-1",
        "project_key": "demo",
        "issue_id": "ENG-9",
        "source": "codex_review",
        "reviewed_sha": SHA,
        "branch": "feature/eng-9",
        "worktree": lane,
        "lease_id": "lease-ENG-9",
        "cell_id": "cell-1",
        "session_id": REWORK_SESSION,
        "allowed_files": ["test_fix"],
    }
    assert queued_rework_payload(database) == {
        "packet_id": "rework:corr-1",
        "state": "planned",
        "planned": True,
        "replayed": False,
        "refusal": None,
        "detail": None,
    }
    # The delivery itself is byte-for-byte what it was: pending, one
    # correction, notify-able.
    assert outbox.pending("demo") == (delivered,)


def test_a_replayed_delivery_creates_no_second_rework_packet(
    outbox: LeadCorrectionOutbox, database: Database, tmp_path: Path
) -> None:
    seed_rework_preconditions(database, tmp_path)
    delivered = outbox.deliver("ENG-9", (packet(),))
    packets_before = database.scalar("SELECT COUNT(*) FROM subagent_packets")
    edges_before = database.scalar("SELECT COUNT(*) FROM work_edges")
    events_before = event_count(database)

    with database.transaction() as connection:
        replayed = outbox.deliver_in(connection, "ENG-9", (packet(),))
    again = outbox.deliver("ENG-9", (packet(),))

    assert replayed == delivered == again
    assert database.scalar("SELECT COUNT(*) FROM subagent_packets") == packets_before
    assert database.scalar("SELECT COUNT(*) FROM work_edges") == edges_before
    assert event_count(database) == events_before
    assert rework_rows(database)["state"] == "planned"
    # The plan read for an existing packet is a typed replay, zero writes.
    with database.transaction() as connection:
        plan = outbox.plan_rework_packet_in(connection, delivered)
    assert plan.replayed is True and plan.planned is False
    assert plan.state == "planned" and plan.refusal is None
    assert event_count(database) == events_before


def test_delivery_without_a_lane_refuses_typed_and_still_delivers(
    outbox: LeadCorrectionOutbox, database: Database, tmp_path: Path
) -> None:
    """No live lease for the issue: the correction is delivered exactly
    as before this change (pending, queued event, notify-able) and the
    rework packet is refused typed -- ``rework_lane_missing`` -- with
    zero packet writes. Once a lane exists, a replayed delivery of the
    same correction converges on the packet rather than staying
    packet-less forever."""

    from hermes_orchestrator.lead_outbox import (
        REWORK_LANE_MISSING,
        rework_packet_refusal_in,
    )
    from tests.test_project_work_graph import text_worktree_identity

    seed_rework_preconditions(database, tmp_path, lease=False)

    delivered = outbox.deliver("ENG-9", (packet(),))

    assert delivered.state == "pending"
    assert outbox.pending("demo") == (delivered,)
    assert rework_rows(database) == {}
    assert event_count(database, "subagent_packet.planned") == 0
    payload = queued_rework_payload(database)
    assert payload["refusal"] == REWORK_LANE_MISSING
    assert payload["packet_id"] == "rework:corr-1"
    assert payload["planned"] is False and payload["state"] is None
    assert "no live worktree lease" in payload["detail"]
    refusal = rework_packet_refusal_in(database, project_key="demo", issue_id="ENG-9")
    assert refusal is not None and refusal[0] == REWORK_LANE_MISSING

    lane = tmp_path / "late-lane"
    lane.mkdir()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, "
            "remote, state, acquired_at, updated_at, worktree_identity) "
            "VALUES ('lease-late', 'demo', 'ENG-9', '/repo', ?, 'feature/eng-9', "
            "'origin', 'active', ?, ?, ?)",
            (str(lane), delivered.created_at, delivered.created_at,
             text_worktree_identity(str(lane))),
        )
    assert (
        rework_packet_refusal_in(database, project_key="demo", issue_id="ENG-9")
        is None
    )
    converged = outbox.deliver("ENG-9", (packet(),))
    assert converged == delivered
    assert rework_rows(database)["worktree"] == str(lane)
    assert event_count(database, "subagent_packet.planned") == 1


def test_delivery_refuses_typed_without_a_development_cell_or_a_lane_on_disk(
    outbox: LeadCorrectionOutbox, database: Database, tmp_path: Path
) -> None:
    from hermes_orchestrator.lead_outbox import (
        REWORK_CELL_MISSING,
        REWORK_WORKTREE_UNPROVABLE,
    )

    seed_rework_preconditions(database, tmp_path, cell=False)
    delivered = outbox.deliver("ENG-9", (packet(),))
    assert delivered.state == "pending"
    assert rework_rows(database) == {}
    assert queued_rework_payload(database)["refusal"] == REWORK_CELL_MISSING

    seed_rework_preconditions(
        database, tmp_path, issue_id="ENG-10", materialize_lane=False
    )
    second = outbox.deliver("ENG-10", (packet(reviewed_sha="b" * 40),))
    assert second.state == "pending"
    assert rework_rows(database, second.correction_id) == {}
    assert (
        queued_rework_payload(database, second.correction_id)["refusal"]
        == REWORK_WORKTREE_UNPROVABLE
    )
    assert event_count(database, "subagent_packet.planned") == 0


def test_a_failed_delivery_transaction_rolls_the_rework_packet_back_with_it(
    outbox: LeadCorrectionOutbox, database: Database, tmp_path: Path
) -> None:
    seed_rework_preconditions(database, tmp_path)

    with (
        pytest.raises(RuntimeError, match="boom"),
        database.transaction() as connection,
    ):
        outbox.deliver_in(connection, "ENG-9", (packet(),))
        assert rework_rows(database)["state"] == "planned"
        raise RuntimeError("boom")

    assert outbox.pending("demo") == ()
    assert rework_rows(database) == {}
    assert database.scalar("SELECT COUNT(*) FROM subagent_packets") == 0
    assert database.scalar("SELECT COUNT(*) FROM work_edges") == 0
    assert event_count(database) == 0


def _reserve_and_retire_kwargs(
    outbox: LeadCorrectionOutbox, database: Database, correction: object
) -> dict:
    replacement_sha = "9" * 40
    binding = {
        "correctionId": correction.correction_id,  # type: ignore[attr-defined]
        "reviewedSha": correction.reviewed_sha,  # type: ignore[attr-defined]
        "payloadSha256": correction.payload_sha256,  # type: ignore[attr-defined]
        "projectKey": "demo",
        "issueId": "ENG-9",
        "branch": correction.branch,  # type: ignore[attr-defined]
        "replacementCandidateSha": replacement_sha,
    }
    with database.transaction() as connection:
        reserve_correction_binding_in(
            connection,
            outbox._events,
            binding=binding,
            candidate_sha=replacement_sha,
            replacement_event_id="evt-replacement",
            now=datetime(2026, 9, 19, tzinfo=UTC),
        )
    return dict(
        project_key="demo",
        correction_id=correction.correction_id,  # type: ignore[attr-defined]
        issue_id="ENG-9",
        branch=correction.branch,  # type: ignore[attr-defined]
        reviewed_sha=correction.reviewed_sha,  # type: ignore[attr-defined]
        payload_sha256=correction.payload_sha256,  # type: ignore[attr-defined]
        replacement_candidate_sha=replacement_sha,
        replacement_event_id="evt-replacement",
        now=datetime(2026, 9, 19, tzinfo=UTC),
    )


def test_retiring_a_correction_retires_its_rework_packet_exactly_once(
    outbox: LeadCorrectionOutbox, database: Database, tmp_path: Path
) -> None:
    """The replacement candidate's registration retires the correction
    (``retire_correction_in``, called by ``codex_merger.register_wake``
    in the wake-registration transaction): the SAME call settles the
    still-planned rework packet through the ledger's own ``retire``
    CAS -- ``rejected`` with one ``subagent_packet.retired`` event --
    and a replay of the retirement writes nothing more."""

    from hermes_orchestrator.lead_outbox import retire_correction_in

    seed_rework_preconditions(database, tmp_path)
    correction = outbox.deliver("ENG-9", (packet(),))
    kwargs = _reserve_and_retire_kwargs(outbox, database, correction)

    with database.transaction() as connection:
        outcome = retire_correction_in(connection, outbox._events, **kwargs)

    assert outcome.replayed is False
    assert outcome.rework_packet_state == "rejected"
    assert rework_rows(database)["state"] == "rejected"
    assert outbox.get(correction.correction_id).state == "resolved"
    retired = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'subagent_packet.retired' AND aggregate_id = 'rework:corr-1'"
    ).fetchall()
    assert len(retired) == 1
    assert json.loads(retired[0]["payload_json"]) == {
        "reason": f"correction corr-1 retired by replacement candidate {'9' * 40}",
        "retired_from": "planned",
        "never_reserved": True,
    }
    events_before = event_count(database)

    with database.transaction() as connection:
        replay = retire_correction_in(connection, outbox._events, **kwargs)

    assert replay.replayed is True
    assert replay.rework_packet_state == "rejected"
    assert event_count(database) == events_before


def test_a_rework_packet_the_lead_already_reserved_keeps_its_own_lifecycle(
    outbox: LeadCorrectionOutbox, database: Database, tmp_path: Path
) -> None:
    from hermes_orchestrator.lead_outbox import retire_correction_in
    from hermes_orchestrator.subagent_packets import SubagentPackets

    seed_rework_preconditions(database, tmp_path)
    correction = outbox.deliver("ENG-9", (packet(),))
    ledger = SubagentPackets(database, events=outbox._events)
    reserved = ledger.reserve(
        "rework:corr-1", session_id=REWORK_SESSION, tool_use_id="tool-use-1"
    )
    assert reserved.state == "reserved"
    kwargs = _reserve_and_retire_kwargs(outbox, database, correction)

    with database.transaction() as connection:
        outcome = retire_correction_in(connection, outbox._events, **kwargs)

    assert outcome.rework_packet_state == "reserved"
    assert rework_rows(database)["state"] == "reserved"
    assert event_count(database, "subagent_packet.retired") == 0
    assert outbox.get(correction.correction_id).state == "resolved"


def test_recovery_resolution_retires_the_rework_packet_exactly_once(
    outbox: LeadCorrectionOutbox, database: Database, tmp_path: Path
) -> None:
    seed_rework_preconditions(database, tmp_path)
    correction = outbox.deliver("ENG-9", (packet(),), source="ci_failure")
    kwargs = dict(
        project_key="demo",
        correction_id=correction.correction_id,
        issue_id="ENG-9",
        branch=correction.branch,
        reviewed_sha=correction.reviewed_sha,
        payload_sha256=correction.payload_sha256,
        resolution_reason="ci_repair_recovered",
        corrective_merge_sha="b" * 40,
        custody_id="custody-1",
        now=datetime(2026, 9, 19, tzinfo=UTC),
    )

    with database.transaction() as connection:
        outcome = resolve_correction_by_recovery_in(
            connection, outbox._events, **kwargs
        )
    assert outcome.rework_packet_state == "rejected"
    assert rework_rows(database)["state"] == "rejected"
    assert event_count(database, "subagent_packet.retired") == 1
    events_before = event_count(database)

    with database.transaction() as connection:
        replay = resolve_correction_by_recovery_in(
            connection, outbox._events, **kwargs
        )
    assert replay.replayed is True and replay.rework_packet_state == "rejected"
    assert event_count(database) == events_before


def test_retire_rework_packets_for_issue_in_settles_planned_rework_once(
    outbox: LeadCorrectionOutbox, database: Database, tmp_path: Path
) -> None:
    """The supported settlement for an issue that goes terminal without
    a replacement candidate retiring its corrections: every planned
    rework packet under the issue is retired through the ledger's CAS,
    once; a reserved one is left alone; a replay retires nothing."""

    from hermes_orchestrator.lead_outbox import retire_rework_packets_for_issue_in
    from hermes_orchestrator.subagent_packets import SubagentPackets

    seed_rework_preconditions(database, tmp_path)
    outbox.deliver("ENG-9", (packet(),))
    outbox.deliver("ENG-9", (packet(reviewed_sha="b" * 40),), source="ci_failure")
    SubagentPackets(database, events=outbox._events).reserve(
        "rework:corr-2", session_id=REWORK_SESSION, tool_use_id="tool-use-2"
    )
    now = datetime(2026, 9, 19, tzinfo=UTC)

    with database.transaction() as connection:
        retired = retire_rework_packets_for_issue_in(
            connection,
            outbox._events,
            project_key="demo",
            issue_id="ENG-9",
            now=now,
            reason="issue ENG-9 completed",
        )
    assert retired == ("rework:corr-1",)
    assert rework_rows(database, "corr-1")["state"] == "rejected"
    assert rework_rows(database, "corr-2")["state"] == "reserved"
    events_before = event_count(database)

    with database.transaction() as connection:
        again = retire_rework_packets_for_issue_in(
            connection,
            outbox._events,
            project_key="demo",
            issue_id="ENG-9",
            now=now,
            reason="issue ENG-9 completed",
        )
    assert again == ()
    assert event_count(database) == events_before


def test_rework_packet_scope_prefers_path_like_declared_tests() -> None:
    from hermes_orchestrator.lead_outbox import LeadCorrection, rework_packet_scope

    def correction(*tests: str) -> LeadCorrection:
        return LeadCorrection(
            correction_id="corr-x",
            project_key="demo",
            issue_id="ENG-9",
            source="codex_review",
            repository="j-paterson/demo",
            branch="feature/eng-9",
            pr_number=14,
            reviewed_sha=SHA,
            packets=(packet(required_tests=tests),),
            state="pending",
            created_at="2026-09-19T00:00:00+00:00",
        )

    assert rework_packet_scope(
        correction("tests/test_a.py::test_one", "tests/test_a.py::test_two", "test_x")
    ) == ("tests/test_a.py",)
    assert rework_packet_scope(correction("test_x", "test_y", "test_x")) == (
        "test_x",
        "test_y",
    )
    assert rework_packet_scope(correction(" ", "")) == (".hermes/rework/corr-x",)


def test_the_rework_markers_are_the_graphs_continuation_markers() -> None:
    """INFRA-313 (slice C): ``project_work_graph.continuation_lane_identity``
    classifies a rework packet by the SAME two durable markers this
    module writes -- the ``rework:`` id prefix and the
    ``correction_rework:`` note prefix -- so the graph owns its copy and
    this pins the two spellings together."""

    from hermes_orchestrator import project_work_graph
    from hermes_orchestrator.lead_outbox import (
        REWORK_PACKET_ID_PREFIX,
        REWORK_PACKET_KIND,
    )

    assert project_work_graph.REWORK_PACKET_ID_PREFIX == REWORK_PACKET_ID_PREFIX
    note_prefix = f"{REWORK_PACKET_KIND}:"
    assert note_prefix == project_work_graph.REWORK_PACKET_NOTE_PREFIX
    assert project_work_graph.continuation_lane_identity(
        packet_id=REWORK_PACKET_ID_PREFIX + "corr-1",
        resource_note=f"{REWORK_PACKET_KIND}: correction corr-1",
        worktree_identity="wt:phys:abc",
        lane_identities=("wt:phys:abc",),
        correction_is_live=True,
    ) == "wt:phys:abc"


# --- INFRA-596: ``resolve_corrections_for_issue_done_in``, the ONE shared
# done-issue resolver (the Done write, the cleanup sweep and INFRA-470's
# ``retire_terminal_issue_ci_corrections``) -- it resolves through
# ``resolve_correction_by_recovery_in`` with the ``issue_terminal`` reason,
# over every open correction of the issue.


def test_resolve_corrections_for_issue_done_in_resolves_a_pending_correction(
    outbox: LeadCorrectionOutbox, database: Database
) -> None:
    from hermes_orchestrator.lead_outbox import (
        ISSUE_TERMINAL_RESOLUTION_REASON,
        resolve_corrections_for_issue_done_in,
    )

    correction = outbox.deliver("ENG-9", (packet(),))
    assert correction.state == "pending"

    with database.transaction() as connection:
        resolved = resolve_corrections_for_issue_done_in(
            connection,
            outbox._events,
            project_key="demo",
            issue_id="ENG-9",
            now=datetime(2026, 9, 29, tzinfo=UTC),
        )
    assert resolved.resolved == (correction.correction_id,)
    assert resolved.holds == ()
    assert outbox.get(correction.correction_id).state == "resolved"

    events = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'lead_correction.resolved' AND aggregate_id = ?",
        (correction.correction_id,),
    ).fetchall()
    assert len(events) == 1
    payload = json.loads(events[0]["payload_json"])
    assert payload["resolution_reason"] == ISSUE_TERMINAL_RESOLUTION_REASON
    assert payload["predecessor_state"] == "pending"


def test_resolve_corrections_for_issue_done_in_resolves_every_open_correction(
    outbox: LeadCorrectionOutbox, database: Database
) -> None:
    """An issue can carry more than one open correction (e.g. an
    acknowledged one plus a fresh pending one); all resolve together."""

    from hermes_orchestrator.lead_outbox import resolve_corrections_for_issue_done_in

    first = outbox.deliver("ENG-9", (packet(),))
    second = outbox.deliver("ENG-9", (packet(reviewed_sha="b" * 40),))
    outbox.acknowledge(
        first.correction_id,
        observed_count=len(first.packets),
        payload_sha256=first.payload_sha256,
    )
    assert outbox.get(first.correction_id).state == "acknowledged"
    assert outbox.get(second.correction_id).state == "pending"

    with database.transaction() as connection:
        resolved = resolve_corrections_for_issue_done_in(
            connection,
            outbox._events,
            project_key="demo",
            issue_id="ENG-9",
            now=datetime(2026, 9, 29, tzinfo=UTC),
        )
    assert set(resolved.resolved) == {first.correction_id, second.correction_id}
    assert outbox.get(first.correction_id).state == "resolved"
    assert outbox.get(second.correction_id).state == "resolved"


def test_resolve_corrections_for_issue_done_in_replay_is_a_zero_write_no_op(
    outbox: LeadCorrectionOutbox, database: Database
) -> None:
    from hermes_orchestrator.lead_outbox import resolve_corrections_for_issue_done_in

    outbox.deliver("ENG-9", (packet(),))
    kwargs = dict(
        project_key="demo",
        issue_id="ENG-9",
        now=datetime(2026, 9, 29, tzinfo=UTC),
    )
    with database.transaction() as connection:
        first = resolve_corrections_for_issue_done_in(
            connection, outbox._events, **kwargs
        )
    assert len(first.resolved) == 1
    events_before = database.scalar("SELECT COUNT(*) FROM events")

    with database.transaction() as connection:
        replay = resolve_corrections_for_issue_done_in(
            connection, outbox._events, **kwargs
        )
    assert replay.resolved == () and replay.holds == ()
    assert database.scalar("SELECT COUNT(*) FROM events") == events_before


def test_resolve_corrections_for_issue_done_in_releases_a_reservation_then_resolves(
    outbox: LeadCorrectionOutbox, database: Database
) -> None:
    """INFRA-596 F1: the issue is done, so no replacement can land for a
    reserved correction any more. Like INFRA-470, the resolver releases
    the reservation (reason ``issue_terminal: <issue> is done``) and then
    resolves -- the correction is never left open forever."""

    correction = outbox.deliver("ENG-9", (packet(),))
    replacement_sha = "9" * 40
    binding = {
        "correctionId": correction.correction_id,
        "reviewedSha": correction.reviewed_sha,
        "payloadSha256": correction.payload_sha256,
        "projectKey": "demo",
        "issueId": "ENG-9",
        "branch": correction.branch,
        "replacementCandidateSha": replacement_sha,
    }
    with database.transaction() as connection:
        reserve_correction_binding_in(
            connection,
            outbox._events,
            binding=binding,
            candidate_sha=replacement_sha,
            replacement_event_id="evt-replacement-reservation",
            now=datetime(2026, 9, 29, tzinfo=UTC),
        )

    from hermes_orchestrator.lead_outbox import (
        CORRECTION_RESERVATION_RELEASED_EVENT,
        resolve_corrections_for_issue_done_in,
    )

    with database.transaction() as connection:
        resolved = resolve_corrections_for_issue_done_in(
            connection,
            outbox._events,
            project_key="demo",
            issue_id="ENG-9",
            now=datetime(2026, 9, 29, tzinfo=UTC),
        )
    assert resolved.resolved == (correction.correction_id,)
    assert outbox.get(correction.correction_id).state == "resolved"
    assert (
        active_correction_reservation_in(
            database, project_key="demo", correction_id=correction.correction_id
        )
        is None
    )
    released = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? AND aggregate_id = ?",
        (CORRECTION_RESERVATION_RELEASED_EVENT, correction.correction_id),
    ).fetchall()
    assert len(released) == 1
    released_payload = json.loads(released[0]["payload_json"])
    assert released_payload["reason"] == "issue_terminal: ENG-9 is done"
    assert released_payload["released_candidate_sha"] == replacement_sha


def test_summary_plain_round_trips_through_fetch_and_old_records_load(
    outbox: LeadCorrectionOutbox,
) -> None:
    """INFRA-623: ``summary_plain`` is optional; a packet without it keeps
    its old stored form and digest, and one with it comes back intact."""

    plain = packet(required_tests=("test_a",))
    with_summary = packet(
        required_tests=("test_b",), summary_plain="Retries never stop; cap them."
    )
    old = outbox.deliver("ENG-1", (plain,))
    new = outbox.deliver("ENG-2", (with_summary,))

    old_doc = outbox.fetch(old.correction_id)
    new_doc = outbox.fetch(new.correction_id)
    assert "summary_plain" not in old_doc["packets"][0]
    assert old_doc["payload_sha256"] == payload_digest((plain,))
    assert new_doc["packets"][0]["summary_plain"] == "Retries never stop; cap them."
    assert new_doc["payload_sha256"] == payload_digest((with_summary,))
    without = packet(required_tests=("test_b",))
    assert new_doc["payload_sha256"] != payload_digest((without,))
