from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.hermes_tools import _ALLOWED_INTENTS, HermesCommandService
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.subagent_packets import SubagentPackets


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def command_service(database: Database) -> HermesCommandService:
    queue = QueueService(database, EventStore(database), {"demo"})
    return HermesCommandService(queue)


def _seed_active_cell(
    database: Database,
    *,
    cell_id: str = "cell-demo",
    project_key: str = "demo",
    session_id: str = "11111111-2222-4333-8444-555555555555",
) -> None:
    """INFRA-359 (correction d1dc74cc, P1): ``SubagentPackets.reserve``
    now refuses unless the packet's exact ``(cell_id, session_id)`` is
    an ACTIVE ``project_cells`` row of the same project."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO project_cells(cell_id, project_key, "
            "state, profile_alias, session_id, created_at, updated_at) "
            "VALUES (?, ?, 'active', 'max-a', ?, '2026-09-01T00:00:00+00:00', "
            "'2026-09-01T00:00:00+00:00')",
            (cell_id, project_key, session_id),
        )


def test_hermes_cannot_discover_work(command_service: HermesCommandService) -> None:
    result = command_service.execute({"intent": "scan_linear"})

    assert result.code == "intent_not_allowed"


def test_approve_handoff_is_not_an_accepted_intent(
    command_service: HermesCommandService,
) -> None:
    result = command_service.execute(
        {"intent": "approve_handoff", "handoff_id": "demo-handoff"}
    )

    assert result.code == "intent_not_allowed"
    assert "approve_handoff" not in _ALLOWED_INTENTS


def test_queue_intent_requires_issue_and_instruction(
    command_service: HermesCommandService,
) -> None:
    result = command_service.execute(
        {"intent": "queue_issue", "issue_id": "ENG-9", "project_key": "demo"}
    )

    assert result.code == "operator_instruction_required"


def test_queue_intent_admits_only_supplied_issue(
    command_service: HermesCommandService,
) -> None:
    result = command_service.execute(
        {
            "intent": "queue_issue",
            "issue_id": "ENG-9",
            "project_key": "demo",
            "priority": 1,
            "operator_instruction_id": "chat-9",
        }
    )

    assert result.code == "queued"
    assert result.state == {
        "issue_id": "ENG-9",
        "project_key": "demo",
        "priority": 1,
        "state": "queued",
    }


def test_unknown_command_fields_fail_closed(
    command_service: HermesCommandService,
) -> None:
    result = command_service.execute(
        {"intent": "status", "include_account_emails": True}
    )

    assert result.code == "invalid_command"


def test_queue_intent_records_explicit_qa_origin(database: Database) -> None:
    from hermes_orchestrator.qa import QaRouter

    queue = QueueService(database, EventStore(database), {"demo"})
    router = QaRouter(database=database, events=EventStore(database))
    service = HermesCommandService(queue, qa=router)

    result = service.execute(
        {
            "intent": "queue_issue",
            "issue_id": "ENG-10",
            "project_key": "demo",
            "priority": 1,
            "operator_instruction_id": "chat-10",
            "qa_origin": "ryan_assigned",
        }
    )

    assert result.code == "queued"
    assert result.state["qa_origin"] == "ryan_assigned"
    assert router.origin_of("ENG-10").kind == "ryan_assigned"


def test_qa_origin_without_router_fails_closed(
    command_service: HermesCommandService,
) -> None:
    result = command_service.execute(
        {
            "intent": "queue_issue",
            "issue_id": "ENG-10",
            "project_key": "demo",
            "priority": 1,
            "operator_instruction_id": "chat-10",
            "qa_origin": "operator_designated",
        }
    )
    assert result.code == "qa_routing_unavailable"


def test_qa_origin_is_never_inferred(command_service: HermesCommandService) -> None:
    result = command_service.execute(
        {
            "intent": "queue_issue",
            "issue_id": "ENG-10",
            "project_key": "demo",
            "priority": 1,
            "operator_instruction_id": "chat-10",
            "qa_origin": "assignee_is_ryan",
        }
    )
    assert result.code == "invalid_command"


def test_new_review_intents_route_to_handlers(database: Database) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    calls: list[tuple[str, object]] = []

    def pending(command: object) -> dict[str, object]:
        calls.append(("pending", command))
        return {"corrections": []}

    def rejecting(command: object) -> dict[str, object]:
        raise ValueError("issue ENG-9 has no merged review to reject")

    service = HermesCommandService(
        queue, handlers={"pending_corrections": pending, "qa_reject": rejecting}
    )
    listed = service.execute({"intent": "pending_corrections"})
    assert listed.code == "accepted"
    assert listed.state == {"corrections": []}
    rejected = service.execute(
        {"intent": "qa_reject", "issue_id": "ENG-9", "reason": "r", "evidence": "e"}
    )
    assert rejected.code == "rejected"
    assert "no merged review" in str(rejected.state["reason"])
    missing = service.execute(
        {
            "intent": "ack_correction",
            "correction_id": "c",
            "observed_count": 4,
            "payload_sha256": "0" * 64,
        }
    )
    assert missing.code == "intent_unavailable"
    invalid = service.execute({"intent": "qa_reject", "issue_id": "ENG-9"})
    assert invalid.code == "invalid_command"


def test_correction_intake_intents_are_strict(database: Database) -> None:
    """INFRA-193: confirmation must carry proof of a complete read.

    ``fetch_correction`` is a routed intent, and ``ack_correction``
    cannot even parse without both ``observed_count`` and a nonblank
    ``payload_sha256`` — a truncated glance has no shape that validates.
    """

    queue = QueueService(database, EventStore(database), {"demo"})
    seen: list[object] = []

    def fetch(command: object) -> dict[str, object]:
        seen.append(command)
        return {"declared_count": 4, "payload_sha256": "a" * 64}

    def ack(command: object) -> dict[str, object]:
        seen.append(command)
        return {"state": "acknowledged"}

    service = HermesCommandService(
        queue, handlers={"fetch_correction": fetch, "ack_correction": ack}
    )
    assert service.supports("fetch_correction")

    fetched = service.execute(
        {"intent": "fetch_correction", "correction_id": "corr-1"}
    )
    assert fetched.code == "accepted"
    assert fetched.state["declared_count"] == 4
    assert seen[0].correction_id == "corr-1"

    # The old id-alone confirmation no longer validates at all.
    assert (
        service.execute(
            {"intent": "ack_correction", "correction_id": "corr-1"}
        ).code
        == "invalid_command"
    )
    for omitted in ("observed_count", "payload_sha256"):
        raw = {
            "intent": "ack_correction",
            "correction_id": "corr-1",
            "observed_count": 4,
            "payload_sha256": "a" * 64,
        }
        del raw[omitted]
        assert service.execute(raw).code == "invalid_command"
    blank = service.execute(
        {
            "intent": "ack_correction",
            "correction_id": "corr-1",
            "observed_count": 4,
            "payload_sha256": "   ",
        }
    )
    assert blank.code == "invalid_command"

    accepted = service.execute(
        {
            "intent": "ack_correction",
            "correction_id": "corr-1",
            "observed_count": 4,
            "payload_sha256": "a" * 64,
        }
    )
    assert accepted.code == "accepted"
    assert seen[-1].observed_count == 4
    assert seen[-1].payload_sha256 == "a" * 64


def test_stall_intents_are_strict_and_routed(database: Database) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    seen: list[object] = []

    def report(command: object) -> dict[str, object]:
        seen.append(command)
        return {"stalled": True, "mode": "ask_operator"}

    service = HermesCommandService(queue, handlers={"report_stall": report})
    result = service.execute(
        {
            "intent": "report_stall",
            "project_key": "demo",
            "repeated_failure": "uv run pytest -q",
        }
    )
    assert result.code == "accepted" and result.state["mode"] == "ask_operator"
    assert seen[0].repeated_failure == "uv run pytest -q"
    invalid = service.execute(
        {
            "intent": "approve_playbook",
            "consultation_id": "c",
            "actions": [],
            "verification": "v",
            "timeout_seconds": 10,
            "rollback": "r",
        }
    )
    assert invalid.code == "invalid_command"
    unavailable = service.execute({"intent": "pending_consultations"})
    assert unavailable.code == "intent_unavailable"


def test_remote_capability_intents_are_strict_and_routed(database: Database) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    seen: list[object] = []

    def record(command: object) -> dict[str, object]:
        seen.append(command)
        return {"handled": True}

    service = HermesCommandService(
        queue,
        handlers={
            "approve_stall": record,
            "request_checkpoint": record,
            "request_cleanup": record,
        },
    )
    for intent in ("approve_stall", "request_checkpoint", "request_cleanup"):
        result = service.execute({"intent": intent, "project_key": "demo"})
        assert result.code == "accepted", intent
        assert result.state == {"handled": True}
        invalid = service.execute(
            {"intent": intent, "project_key": "demo", "extra": "field"}
        )
        assert invalid.code == "invalid_command", intent
        missing = service.execute({"intent": intent})
        assert missing.code == "invalid_command", intent
    assert [command.project_key for command in seen] == ["demo", "demo", "demo"]


def test_remote_capability_intents_without_handlers_are_unavailable(
    command_service: HermesCommandService,
) -> None:
    for intent in ("approve_stall", "request_checkpoint", "request_cleanup"):
        result = command_service.execute({"intent": intent, "project_key": "demo"})
        assert result.code == "intent_unavailable", intent


def test_pending_wakes_and_ack_wake_are_strict_and_routed(database: Database) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    calls: list[tuple[str, object]] = []

    def pending(command: object) -> dict[str, object]:
        calls.append(("pending", command))
        return {"wakes": []}

    def ack(command: object) -> dict[str, object]:
        calls.append(("ack", command))
        return {"acknowledged": True}

    service = HermesCommandService(
        queue, handlers={"pending_wakes": pending, "ack_wake": ack}
    )
    listed = service.execute({"intent": "pending_wakes"})
    assert listed.code == "accepted"
    assert listed.state == {"wakes": []}
    assert calls[0][1].project_key is None

    acked = service.execute({"intent": "ack_wake", "wake_id": "w-1"})
    assert acked.code == "accepted"
    assert acked.state == {"acknowledged": True}
    assert calls[1][1].wake_id == "w-1"

    invalid = service.execute({"intent": "ack_wake"})
    assert invalid.code == "invalid_command"


def test_ack_wake_accepts_an_optional_consumer(database: Database) -> None:
    # INFRA-181: the consumer identifies which live surface durably
    # resumed and is acknowledging the wake.
    queue = QueueService(database, EventStore(database), {"demo"})
    calls: list[object] = []

    def ack(command: object) -> dict[str, object]:
        calls.append(command)
        return {"acknowledged": True}

    service = HermesCommandService(queue, handlers={"ack_wake": ack})

    acked = service.execute(
        {
            "intent": "ack_wake",
            "wake_id": "w-1",
            "consumer": "cmux:ws/surf:orch",
        }
    )

    assert acked.code == "accepted"
    assert calls[0].consumer == "cmux:ws/surf:orch"

    without_consumer = service.execute({"intent": "ack_wake", "wake_id": "w-2"})
    assert without_consumer.code == "accepted"
    assert calls[1].consumer is None


def test_pending_wakes_and_ack_wake_without_handlers_are_unavailable(
    command_service: HermesCommandService,
) -> None:
    missing_pending = command_service.execute({"intent": "pending_wakes"})
    assert missing_pending.code == "intent_unavailable"
    missing_ack = command_service.execute({"intent": "ack_wake", "wake_id": "w-1"})
    assert missing_ack.code == "intent_unavailable"


def test_supports_reflects_pending_wakes_and_ack_wake(database: Database) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    bare = HermesCommandService(queue)
    assert not bare.supports("pending_wakes")
    assert not bare.supports("ack_wake")

    wired = HermesCommandService(
        queue, handlers={"pending_wakes": lambda c: {}, "ack_wake": lambda c: {}}
    )
    assert wired.supports("pending_wakes")
    assert wired.supports("ack_wake")


def test_supports_reflects_inline_and_wired_intents(database: Database) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    bare = HermesCommandService(queue)
    assert bare.supports("queue_issue")
    assert bare.supports("status")
    assert bare.supports("reprioritize")
    assert not bare.supports("approve_stall")
    assert not bare.supports("shell")
    assert not bare.supports("scan_linear")

    wired = HermesCommandService(queue, handlers={"approve_stall": lambda c: {}})
    assert wired.supports("approve_stall")
    assert not wired.supports("request_cleanup")


def test_packet_intents_are_strict_and_routed(database: Database) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    seen: list[object] = []

    def created(command: object) -> dict[str, object]:
        seen.append(command)
        return {"packet_id": "p-1", "state": "planned"}

    def accepted(command: object) -> dict[str, object]:
        seen.append(command)
        return {"packet_id": command.packet_id, "state": "accepted"}

    def rejected(command: object) -> dict[str, object]:
        seen.append(command)
        return {"packet_id": command.packet_id, "state": "rejected"}

    def direct_exception(command: object) -> dict[str, object]:
        seen.append(command)
        if len(command.expected_files) > 2 or command.expected_lines > 30:
            raise ValueError("direct-work exception exceeds the reviewer-fix scale")
        return {"packet_id": "p-2", "state": "accepted"}

    service = HermesCommandService(
        queue,
        handlers={
            "create_packet": created,
            "accept_packet": accepted,
            "reject_packet": rejected,
            "record_direct_exception": direct_exception,
        },
    )

    create_result = service.execute(
        {
            "intent": "create_packet",
            "issue_id": "ENG-9",
            "model_tier": "sonnet",
            "effort": "high",
            "allowed_files": ["src/app.py"],
            "worktree": "/repo",
            "red_test": "pytest -k red",
            "verification": ["pytest -q"],
            "invariants": "no other files change",
            "resource_note": "one sonnet slot",
        }
    )
    assert create_result.code == "accepted"
    assert create_result.state == {"packet_id": "p-1", "state": "planned"}
    assert seen[0].allowed_files == ["src/app.py"]
    assert seen[0].depends_on == []

    invalid_create = service.execute(
        {
            "intent": "create_packet",
            "issue_id": "ENG-9",
            "model_tier": "sonnet",
            "effort": "high",
            "allowed_files": ["src/app.py"],
            "worktree": "/repo",
            "red_test": "pytest -k red",
            "verification": ["pytest -q"],
            "invariants": "no other files change",
            "resource_note": "one sonnet slot",
            "extra_field": "nope",
        }
    )
    assert invalid_create.code == "invalid_command"

    accept_result = service.execute(
        {"intent": "accept_packet", "packet_id": "p-1", "evidence": {"diff": "clean"}}
    )
    assert accept_result.code == "accepted"
    assert accept_result.state == {"packet_id": "p-1", "state": "accepted"}

    reject_result = service.execute(
        {"intent": "reject_packet", "packet_id": "p-1", "reason": "scope creep"}
    )
    assert reject_result.code == "accepted"
    assert reject_result.state == {"packet_id": "p-1", "state": "rejected"}

    within_scale = service.execute(
        {
            "intent": "record_direct_exception",
            "issue_id": "ENG-9",
            "reason": "one-line typo fix",
            "expected_files": ["src/app.py"],
            "expected_lines": 5,
            "verification": "pytest -q",
        }
    )
    assert within_scale.code == "accepted"
    assert within_scale.state == {"packet_id": "p-2", "state": "accepted"}
    assert seen[-1].worktree is None

    with_worktree = service.execute(
        {
            "intent": "record_direct_exception",
            "issue_id": "ENG-9",
            "reason": "one-line typo fix in a named worktree",
            "expected_files": ["src/app.py"],
            "expected_lines": 5,
            "verification": "pytest -q",
            "worktree": "/repo/worktrees/eng-9",
        }
    )
    assert with_worktree.code == "accepted"
    assert seen[-1].worktree == "/repo/worktrees/eng-9"

    over_scale = service.execute(
        {
            "intent": "record_direct_exception",
            "issue_id": "ENG-9",
            "reason": "too much for a direct exception",
            "expected_files": ["a.py", "b.py", "c.py"],
            "expected_lines": 5,
            "verification": "pytest -q",
        }
    )
    assert over_scale.code == "rejected"
    assert "reviewer-fix scale" in str(over_scale.state["reason"])

    over_lines = service.execute(
        {
            "intent": "record_direct_exception",
            "issue_id": "ENG-9",
            "reason": "too many lines for a direct exception",
            "expected_files": ["a.py"],
            "expected_lines": 31,
            "verification": "pytest -q",
        }
    )
    assert over_lines.code == "rejected"
    assert "reviewer-fix scale" in str(over_lines.state["reason"])

    invalid_lines = service.execute(
        {
            "intent": "record_direct_exception",
            "issue_id": "ENG-9",
            "reason": "zero lines is not a real exception",
            "expected_files": ["a.py"],
            "expected_lines": 0,
            "verification": "pytest -q",
        }
    )
    assert invalid_lines.code == "invalid_command"

    invalid_files = service.execute(
        {
            "intent": "record_direct_exception",
            "issue_id": "ENG-9",
            "reason": "no files at all",
            "expected_files": [],
            "expected_lines": 5,
            "verification": "pytest -q",
        }
    )
    assert invalid_files.code == "invalid_command"


def test_accept_packet_intent_surfaces_a_boundary_refusal_with_exact_paths(
    database: Database,
) -> None:
    """INFRA-256: a packet whose worktree grew an out-of-claim change
    after it returned refuses at accept() with ``PacketRefused`` --
    this proves that refusal reaches the operator through the SAME
    generic ValueError-to-'rejected' path every other ``PacketRefused``
    already uses here (see ``HermesCommandService.execute``), naming
    the exact offending path rather than a generic message."""

    calls = {"n": 0}

    def changed_paths(worktree: str) -> frozenset[str]:
        calls["n"] += 1
        if calls["n"] == 1:
            # Clean at settle() time -- only the allowed file changed.
            return frozenset({"src/hermes_orchestrator/foo.py"})
        # A stray, out-of-claim edit shows up by the time accept()
        # independently re-derives the changed-path set.
        return frozenset(
            {"src/hermes_orchestrator/foo.py", "tests/test_config.py"}
        )

    packets = SubagentPackets(
        database, events=EventStore(database), changed_paths=changed_paths
    )
    packet = packets.create(
        issue_id="ENG-9",
        project_key="demo",
        cell_id="cell-demo",
        session_id="11111111-2222-4333-8444-555555555555",
        generation=1,
        model_tier="sonnet",
        effort="high",
        allowed_files=("src/hermes_orchestrator/foo.py",),
        worktree="/work/demo",
        red_test="pytest -k red",
        verification=("pytest -q",),
        invariants="never touch other files",
        resource_note="one sonnet slot",
    )
    _seed_active_cell(database)
    packets.reserve(
        packet.packet_id,
        session_id="11111111-2222-4333-8444-555555555555",
        tool_use_id="tool-use-a",
    )
    packets.settle(packet.packet_id, outcome="completed", tool_use_id="tool-use-a")

    def accept_packet(command: object) -> dict[str, object]:
        return packets.accept(command.packet_id, evidence=command.evidence)  # type: ignore[attr-defined]

    queue = QueueService(database, EventStore(database), {"demo"})
    service = HermesCommandService(queue, handlers={"accept_packet": accept_packet})

    result = service.execute(
        {
            "intent": "accept_packet",
            "packet_id": packet.packet_id,
            "evidence": {"diff": "clean"},
        }
    )

    assert result.code == "rejected"
    reason = str(result.state["reason"])
    assert packet.packet_id in reason
    assert "accept" in reason
    assert "tests/test_config.py" in reason
    assert packets.get(packet.packet_id).state == "returned"


def test_packet_intents_without_handlers_are_unavailable(
    command_service: HermesCommandService,
) -> None:
    for intent, payload in (
        (
            "create_packet",
            {
                "issue_id": "ENG-9",
                "model_tier": "sonnet",
                "effort": "high",
                "allowed_files": ["a.py"],
                "worktree": "/repo",
                "red_test": "r",
                "verification": ["v"],
                "invariants": "i",
                "resource_note": "n",
            },
        ),
        ("accept_packet", {"packet_id": "p-1", "evidence": {}}),
        ("reject_packet", {"packet_id": "p-1", "reason": "r"}),
        (
            "record_direct_exception",
            {
                "issue_id": "ENG-9",
                "reason": "r",
                "expected_files": ["a.py"],
                "expected_lines": 5,
                "verification": "v",
            },
        ),
    ):
        result = command_service.execute({"intent": intent, **payload})
        assert result.code == "intent_unavailable", intent


def test_report_provider_limit_is_not_an_accepted_intent(
    database: Database,
) -> None:
    """INFRA-302: the caller-text capacity report surface was deleted.

    The only ingestion path for a seat's provider-limit observation is
    now the daemon's code-owned ``CmuxSeatCapacitySweep`` ->
    ``ProjectCellService.report_provider_limit``. A caller-supplied
    ``report_provider_limit`` command must refuse like any other
    unknown intent, without invoking a handler even if one happens to
    be registered under that name, and without writing anything."""

    queue = QueueService(database, EventStore(database), {"demo"})
    seen: list[object] = []

    def report(command: object) -> dict[str, object]:
        seen.append(command)
        return {"state": "handoff_required", "limit_kind": "monthly_spend"}

    service = HermesCommandService(queue, handlers={"report_provider_limit": report})
    payload = {
        "intent": "report_provider_limit",
        "cell_id": "cell-1",
        "session_id": "11111111-1111-4111-8111-111111111111",
        "observed_text": "You've hit your monthly spend limit",
    }

    result = service.execute(payload)

    assert result.code == "intent_not_allowed"
    assert "report_provider_limit" not in _ALLOWED_INTENTS
    assert seen == []


def test_acceptance_intents_are_strict_and_routed(database: Database) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    seen: list[object] = []

    def required(command: object) -> dict[str, object]:
        seen.append(command)
        return {"issue_id": command.issue_id, "state": "pending"}

    def satisfied(command: object) -> dict[str, object]:
        seen.append(command)
        return {"issue_id": command.issue_id, "state": "satisfied"}

    service = HermesCommandService(
        queue,
        handlers={"require_acceptance": required, "satisfy_acceptance": satisfied},
    )

    require_result = service.execute(
        {
            "intent": "require_acceptance",
            "issue_id": "ENG-9",
            "instruction_id": "chat-9",
            "predicates": ["tests pass"],
        }
    )
    assert require_result.code == "accepted"
    assert require_result.state == {"issue_id": "ENG-9", "state": "pending"}
    assert seen[0].predicates == ["tests pass"]

    satisfy_result = service.execute(
        {
            "intent": "satisfy_acceptance",
            "issue_id": "ENG-9",
            "evidence": {"tests pass": "pytest output attached"},
        }
    )
    assert satisfy_result.code == "accepted"
    assert satisfy_result.state == {"issue_id": "ENG-9", "state": "satisfied"}
    assert seen[1].evidence == {"tests pass": "pytest output attached"}

    invalid_require_empty = service.execute(
        {
            "intent": "require_acceptance",
            "issue_id": "ENG-9",
            "instruction_id": "chat-9",
            "predicates": [],
        }
    )
    assert invalid_require_empty.code == "invalid_command"

    invalid_require_blank = service.execute(
        {
            "intent": "require_acceptance",
            "issue_id": "ENG-9",
            "instruction_id": "chat-9",
            "predicates": [""],
        }
    )
    assert invalid_require_blank.code == "invalid_command"

    invalid_satisfy_empty = service.execute(
        {"intent": "satisfy_acceptance", "issue_id": "ENG-9", "evidence": {}}
    )
    assert invalid_satisfy_empty.code == "invalid_command"

    invalid_satisfy_blank = service.execute(
        {
            "intent": "satisfy_acceptance",
            "issue_id": "ENG-9",
            "evidence": {"tests pass": ""},
        }
    )
    assert invalid_satisfy_blank.code == "invalid_command"


def test_acceptance_conflict_surfaces_as_a_rejection(database: Database) -> None:
    from hermes_orchestrator.acceptance import AcceptanceGateConflict

    queue = QueueService(database, EventStore(database), {"demo"})

    def refusing(command: object) -> dict[str, object]:
        raise AcceptanceGateConflict(
            f"acceptance gate for {command.issue_id} is already satisfied; "
            "it cannot be re-required"
        )

    service = HermesCommandService(queue, handlers={"require_acceptance": refusing})
    result = service.execute(
        {
            "intent": "require_acceptance",
            "issue_id": "ENG-9",
            "instruction_id": "chat-9",
            "predicates": ["tests pass"],
        }
    )
    assert result.code == "rejected"
    assert "already satisfied" in str(result.state["reason"])


def test_acceptance_intents_without_handlers_are_unavailable(
    command_service: HermesCommandService,
) -> None:
    missing_require = command_service.execute(
        {
            "intent": "require_acceptance",
            "issue_id": "ENG-9",
            "instruction_id": "chat-9",
            "predicates": ["tests pass"],
        }
    )
    assert missing_require.code == "intent_unavailable"

    missing_satisfy = command_service.execute(
        {
            "intent": "satisfy_acceptance",
            "issue_id": "ENG-9",
            "evidence": {"tests pass": "evidence"},
        }
    )
    assert missing_satisfy.code == "intent_unavailable"


def test_supports_reflects_acceptance_intents(database: Database) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    bare = HermesCommandService(queue)
    assert not bare.supports("require_acceptance")
    assert not bare.supports("satisfy_acceptance")

    wired = HermesCommandService(
        queue,
        handlers={
            "require_acceptance": lambda c: {},
            "satisfy_acceptance": lambda c: {},
        },
    )
    assert wired.supports("require_acceptance")
    assert wired.supports("satisfy_acceptance")


class _FakeLinearReads:
    """A stand-in for ``LinearReadPort`` that returns a fixed status."""

    def __init__(self, status: str) -> None:
        self._status = status
        self.calls: list[str] = []

    def get_issue(self, issue_id: str) -> object:
        self.calls.append(issue_id)
        return SimpleNamespace(status=self._status)


def _done_issue(queue: QueueService, issue_id: str = "ENG-9") -> None:
    queue.admit(
        AdmissionRequest(
            issue_id=issue_id,
            project_key="demo",
            linear_priority=2,
            admitted_by="operator",
            instruction_id=f"chat-{issue_id}-original",
        )
    )
    queue.complete(
        issue_id,
        reason="linear_completed",
        evidence=f"https://linear.example/{issue_id}",
    )


def test_queue_issue_reactivates_done_issue_with_non_terminal_linear(
    database: Database,
) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    _done_issue(queue)
    linear = _FakeLinearReads("In Development")
    service = HermesCommandService(queue, linear_reads=linear)

    result = service.execute(
        {
            "intent": "queue_issue",
            "issue_id": "ENG-9",
            "project_key": "demo",
            "priority": 1,
            "operator_instruction_id": "chat-reopen",
        }
    )

    assert result.code == "queued"
    assert result.state == {
        "issue_id": "ENG-9",
        "project_key": "demo",
        "priority": 1,
        "state": "queued",
        "reactivated": True,
    }
    assert linear.calls == ["ENG-9"]


def test_queue_issue_on_done_issue_without_linear_reads_is_denied(
    database: Database,
) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    _done_issue(queue)
    service = HermesCommandService(queue)

    result = service.execute(
        {
            "intent": "queue_issue",
            "issue_id": "ENG-9",
            "project_key": "demo",
            "priority": 1,
            "operator_instruction_id": "chat-reopen",
        }
    )

    assert result.code == "admission_denied"
    assert result.state == {"reason": "reactivation requires a Linear read"}


def test_queue_issue_reactivation_is_idempotent(database: Database) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    _done_issue(queue)
    service = HermesCommandService(
        queue, linear_reads=_FakeLinearReads("In Development")
    )
    command = {
        "intent": "queue_issue",
        "issue_id": "ENG-9",
        "project_key": "demo",
        "priority": 1,
        "operator_instruction_id": "chat-reopen",
    }

    first = service.execute(command)
    second = service.execute(command)

    # The first call denies plain ``admit`` ("already admitted") and
    # reactivates instead. The replay is idempotent end-to-end: the row
    # it left behind now satisfies plain ``admit``'s own idempotency
    # check directly, so the second call never touches reactivation at
    # all -- it is simply, correctly, already exactly what was asked
    # for. Either way the reported queue state is identical.
    assert first.code == second.code == "queued"
    assert first.state["reactivated"] is True
    for state in (first.state, second.state):
        assert state["issue_id"] == "ENG-9"
        assert state["project_key"] == "demo"
        assert state["priority"] == 1
        assert state["state"] == "queued"
    count = database.execute(
        "SELECT count(*) AS n FROM events WHERE event_type = 'issue.reactivated'"
    ).fetchone()
    assert count["n"] == 1


def test_queue_issue_on_active_issue_still_denied(database: Database) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    queue.admit(
        AdmissionRequest(
            issue_id="ENG-9",
            project_key="demo",
            linear_priority=2,
            admitted_by="operator",
            instruction_id="chat-9",
        )
    )
    service = HermesCommandService(
        queue, linear_reads=_FakeLinearReads("In Development")
    )

    result = service.execute(
        {
            "intent": "queue_issue",
            "issue_id": "ENG-9",
            "project_key": "demo",
            "priority": 1,
            "operator_instruction_id": "chat-again",
        }
    )

    assert result.code == "admission_denied"
    assert result.state == {"reason": "issue ENG-9 is already admitted"}


def _raise_decision_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "intent": "raise_operator_decision",
        "issue_id": "ENG-9",
        "requesting_role": "lead",
        "question": "Rename the public API or keep the deprecated alias?",
        "authority_reason": "breaks a documented external contract",
        "facts": ["three external callers use the old name"],
        "options": [
            {"label": "rename", "tradeoffs": "breaks callers immediately"},
            {"label": "alias", "tradeoffs": "carries dead code forward"},
        ],
        "recommendation": "keep the alias for one release",
        "delay_impact": "blocks the migration packet",
        "paused_scope": "the migration packet",
    }
    payload.update(overrides)
    return payload


def test_raise_operator_decision_is_strict_and_routed(database: Database) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    seen: list[object] = []

    def raised(command: object) -> dict[str, object]:
        seen.append(command)
        return {"decision_id": "dec-1", "created": True, "pending": 1, "summary": "s"}

    service = HermesCommandService(
        queue, handlers={"raise_operator_decision": raised}
    )

    result = service.execute(_raise_decision_payload())
    assert result.code == "accepted"
    assert result.state == {
        "decision_id": "dec-1",
        "created": True,
        "pending": 1,
        "summary": "s",
    }
    assert seen[0].urgency == 2
    assert seen[0].category == "authority"
    assert seen[0].request_key is None
    assert seen[0].facts == ["three external callers use the old name"]
    assert seen[0].options[0].label == "rename"

    with_overrides = service.execute(
        _raise_decision_payload(urgency=0, category="authority", request_key="k-1")
    )
    assert with_overrides.code == "accepted"
    assert seen[1].urgency == 0
    assert seen[1].request_key == "k-1"


def test_raise_operator_decision_refuses_malformed_payloads(
    database: Database,
) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    service = HermesCommandService(
        queue, handlers={"raise_operator_decision": lambda c: {}}
    )

    urgency_too_high = service.execute(_raise_decision_payload(urgency=4))
    assert urgency_too_high.code == "invalid_command"

    urgency_negative = service.execute(_raise_decision_payload(urgency=-1))
    assert urgency_negative.code == "invalid_command"

    empty_options = service.execute(_raise_decision_payload(options=[]))
    assert empty_options.code == "invalid_command"

    blank_question = service.execute(_raise_decision_payload(question="   "))
    assert blank_question.code == "invalid_command"

    blank_option_label = service.execute(
        _raise_decision_payload(options=[{"label": "  ", "tradeoffs": "x"}])
    )
    assert blank_option_label.code == "invalid_command"

    extra_field = service.execute(_raise_decision_payload(unexpected="nope"))
    assert extra_field.code == "invalid_command"


def test_pending_and_next_operator_decisions_are_strict_and_routed(
    database: Database,
) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    calls: list[tuple[str, object]] = []

    def pending(command: object) -> dict[str, object]:
        calls.append(("pending", command))
        return {"decisions": []}

    def nxt(command: object) -> dict[str, object]:
        calls.append(("next", command))
        return {"decision": None, "pending": 0}

    service = HermesCommandService(
        queue,
        handlers={
            "pending_operator_decisions": pending,
            "next_operator_decision": nxt,
        },
    )

    pending_result = service.execute({"intent": "pending_operator_decisions"})
    assert pending_result.code == "accepted"
    assert pending_result.state == {"decisions": []}
    assert calls[0][1].project_key is None

    scoped = service.execute(
        {"intent": "pending_operator_decisions", "project_key": "demo"}
    )
    assert scoped.code == "accepted"
    assert calls[1][1].project_key == "demo"

    next_result = service.execute({"intent": "next_operator_decision"})
    assert next_result.code == "accepted"
    assert next_result.state == {"decision": None, "pending": 0}
    assert calls[2][1].project_key is None

    invalid = service.execute(
        {"intent": "pending_operator_decisions", "unexpected": "nope"}
    )
    assert invalid.code == "invalid_command"


def test_operator_decision_intents_without_handlers_are_unavailable(
    command_service: HermesCommandService,
) -> None:
    for intent, payload in (
        ("raise_operator_decision", _raise_decision_payload()),
        ("pending_operator_decisions", {}),
        ("next_operator_decision", {}),
    ):
        result = command_service.execute({**payload, "intent": intent})
        assert result.code == "intent_unavailable", intent


def test_supports_reflects_operator_decision_intents(database: Database) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    bare = HermesCommandService(queue)
    assert not bare.supports("raise_operator_decision")
    assert not bare.supports("pending_operator_decisions")
    assert not bare.supports("next_operator_decision")

    wired = HermesCommandService(
        queue,
        handlers={
            "raise_operator_decision": lambda c: {},
            "pending_operator_decisions": lambda c: {},
            "next_operator_decision": lambda c: {},
        },
    )
    assert wired.supports("raise_operator_decision")
    assert wired.supports("pending_operator_decisions")
    assert wired.supports("next_operator_decision")


def test_apply_operator_decision_answer_and_next_action_are_optional_but_strict(
    database: Database,
) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    seen: list[object] = []

    def applied(command: object) -> dict[str, object]:
        seen.append(command)
        return {"decision_id": command.decision_id, "status": command.status}

    service = HermesCommandService(
        queue, handlers={"apply_operator_decision": applied}
    )

    legacy = service.execute(
        {
            "intent": "apply_operator_decision",
            "decision_id": "dec-1",
            "status": "approved",
            "source_message": "go ahead",
        }
    )
    assert legacy.code == "accepted"
    assert seen[0].answer is None
    assert seen[0].next_action is None

    with_answer = service.execute(
        {
            "intent": "apply_operator_decision",
            "decision_id": "dec-1",
            "status": "approved",
            "source_message": "go ahead",
            "answer": "use the alias",
            "next_action": "resume the migration packet",
        }
    )
    assert with_answer.code == "accepted"
    assert seen[1].answer == "use the alias"
    assert seen[1].next_action == "resume the migration packet"

    blank_answer = service.execute(
        {
            "intent": "apply_operator_decision",
            "decision_id": "dec-1",
            "status": "approved",
            "source_message": "go ahead",
            "answer": "   ",
        }
    )
    assert blank_answer.code == "invalid_command"


def test_instruction_intents_are_allowed_and_unavailable_without_handlers(
    command_service: HermesCommandService,
) -> None:
    """INFRA-250: the three instruction-lifecycle intents parse cleanly
    (proving the command models are wired into the allowlist and the
    discriminated union) but reach no code until cli.py registers a
    handler -- that wiring is a separate packet's responsibility."""

    for intent in (
        "fetch_instruction",
        "instruction_disposition",
        "pending_instructions",
    ):
        assert intent in _ALLOWED_INTENTS

    for intent, payload in (
        ("fetch_instruction", {"operation_id": "op-1"}),
        (
            "instruction_disposition",
            {"operation_id": "op-1", "disposition": "accepted"},
        ),
        ("pending_instructions", {}),
    ):
        result = command_service.execute({"intent": intent, **payload})
        assert result.code == "intent_unavailable", intent


def test_fetch_instruction_rejects_missing_or_extra_fields(
    command_service: HermesCommandService,
) -> None:
    missing = command_service.execute({"intent": "fetch_instruction"})
    assert missing.code == "invalid_command"

    extra = command_service.execute(
        {
            "intent": "fetch_instruction",
            "operation_id": "op-1",
            "session_id": "sneaking-identity-in",
        }
    )
    assert extra.code == "invalid_command"


def test_instruction_disposition_rejects_unknown_disposition_and_extra_fields(
    command_service: HermesCommandService,
) -> None:
    unknown = command_service.execute(
        {
            "intent": "instruction_disposition",
            "operation_id": "op-1",
            "disposition": "ignored",
        }
    )
    assert unknown.code == "invalid_command"

    extra = command_service.execute(
        {
            "intent": "instruction_disposition",
            "operation_id": "op-1",
            "disposition": "accepted",
            "note": "done",
            "session_id": "sneaking-identity-in",
        }
    )
    assert extra.code == "invalid_command"


def test_instruction_disposition_accepts_an_optional_note(
    command_service: HermesCommandService,
) -> None:
    without_note = command_service.execute(
        {
            "intent": "instruction_disposition",
            "operation_id": "op-1",
            "disposition": "refused",
        }
    )
    assert without_note.code == "intent_unavailable"

    with_note = command_service.execute(
        {
            "intent": "instruction_disposition",
            "operation_id": "op-1",
            "disposition": "failed",
            "note": "the target session moved on",
        }
    )
    assert with_note.code == "intent_unavailable"


def test_pending_instructions_rejects_any_field(
    command_service: HermesCommandService,
) -> None:
    result = command_service.execute(
        {"intent": "pending_instructions", "project_key": "demo"}
    )
    assert result.code == "invalid_command"


def test_instruction_intents_are_wired_handler_intents(database: Database) -> None:
    """A registered handler receives the parsed, typed command."""

    queue = QueueService(database, EventStore(database), {"demo"})
    seen: list[object] = []

    def fetch(command: object) -> dict[str, object]:
        seen.append(command)
        return {"instruction": "do the thing"}

    wired = HermesCommandService(queue, handlers={"fetch_instruction": fetch})
    result = wired.execute(
        {"intent": "fetch_instruction", "operation_id": "op-1"}
    )

    assert result.code == "accepted"
    assert result.state == {"instruction": "do the thing"}
    assert seen[0].operation_id == "op-1"


def test_reconcile_input_is_allowed_and_unavailable_without_a_handler(
    command_service: HermesCommandService,
) -> None:
    """INFRA-327 (Sol correction 86cf9b6c C05): ``reconcile_input``
    parses cleanly (wired into the allowlist and the discriminated
    union) but reaches no code until cli.py registers a handler."""

    assert "reconcile_input" in _ALLOWED_INTENTS

    result = command_service.execute(
        {
            "intent": "reconcile_input",
            "operation_id": "op-1",
            "session_id": "11111111-1111-4111-8111-111111111111",
            "disposition": "no_change",
        }
    )
    assert result.code == "intent_unavailable"


def test_reconcile_input_accepts_every_disposition_and_optional_fields(
    command_service: HermesCommandService,
) -> None:
    for disposition in ("superseded", "paused", "cancelled", "no_change", "stale"):
        result = command_service.execute(
            {
                "intent": "reconcile_input",
                "operation_id": "op-1",
                "session_id": "11111111-1111-4111-8111-111111111111",
                "disposition": disposition,
            }
        )
        assert result.code == "intent_unavailable", disposition

    with_optional = command_service.execute(
        {
            "intent": "reconcile_input",
            "operation_id": "op-1",
            "session_id": "11111111-1111-4111-8111-111111111111",
            "disposition": "superseded",
            "reference": "asn-2",
            "note": "corrected per the native prompt",
        }
    )
    assert with_optional.code == "intent_unavailable"


def test_reconcile_input_rejects_unknown_disposition_and_extra_fields(
    command_service: HermesCommandService,
) -> None:
    unknown = command_service.execute(
        {
            "intent": "reconcile_input",
            "operation_id": "op-1",
            "session_id": "11111111-1111-4111-8111-111111111111",
            "disposition": "ignored",
        }
    )
    assert unknown.code == "invalid_command"

    missing = command_service.execute(
        {
            "intent": "reconcile_input",
            "session_id": "11111111-1111-4111-8111-111111111111",
            "disposition": "no_change",
        }
    )
    assert missing.code == "invalid_command"

    extra = command_service.execute(
        {
            "intent": "reconcile_input",
            "operation_id": "op-1",
            "session_id": "11111111-1111-4111-8111-111111111111",
            "disposition": "no_change",
            "actor": "sneaking-identity-in",
        }
    )
    assert extra.code == "invalid_command"


def test_reconcile_input_is_wired_handler_intent(database: Database) -> None:
    """A registered handler receives the parsed, typed command."""

    queue = QueueService(database, EventStore(database), {"demo"})
    seen: list[object] = []

    def reconcile(command: object) -> dict[str, object]:
        seen.append(command)
        return {"operation_id": command.operation_id, "unreconciled_inputs": []}

    wired = HermesCommandService(queue, handlers={"reconcile_input": reconcile})
    result = wired.execute(
        {
            "intent": "reconcile_input",
            "operation_id": "op-1",
            "session_id": "11111111-1111-4111-8111-111111111111",
            "disposition": "no_change",
        }
    )

    assert result.code == "accepted"
    assert result.state == {"operation_id": "op-1", "unreconciled_inputs": []}
    assert seen[0].operation_id == "op-1"
    assert seen[0].disposition == "no_change"


def test_system_status_parses_and_routes_to_its_registered_handler(
    database: Database,
) -> None:
    """INFRA-330: read-only -- a registered handler receives the parsed
    ``SystemStatusCommand`` and its result comes straight back as the
    accepted state."""

    queue = QueueService(database, EventStore(database), {"demo"})
    seen: list[object] = []

    def status(command: object) -> dict[str, object]:
        seen.append(command)
        return {"intent": "on", "phase": "on", "execution_allowed": True}

    wired = HermesCommandService(queue, handlers={"system_status": status})
    result = wired.execute({"intent": "system_status"})

    assert result.code == "accepted"
    assert result.state == {
        "intent": "on",
        "phase": "on",
        "execution_allowed": True,
    }
    assert len(seen) == 1


def test_system_status_is_unavailable_without_a_registered_handler(
    command_service: HermesCommandService,
) -> None:
    result = command_service.execute({"intent": "system_status"})

    assert result.code == "intent_unavailable"


def test_system_status_rejects_extra_fields(
    command_service: HermesCommandService,
) -> None:
    result = command_service.execute(
        {"intent": "system_status", "processes": ["p-1"]}
    )

    assert result.code == "invalid_command"


def test_system_wind_down_and_resume_are_not_valid_hermes_intents(
    command_service: HermesCommandService,
) -> None:
    """INFRA-330: wind-down/resume is an operator action -- the CLI
    ``system-wind-down``/``system-resume`` subcommands -- never a
    lead-issued hermes-command. Every plausible intent name for it
    refuses before a handler is ever consulted, and none of them is
    the pre-existing project-scoped ``resume`` intent."""

    for intent in ("system_wind_down", "wind_down", "system_resume", "resume_system"):
        assert intent not in _ALLOWED_INTENTS
        result = command_service.execute({"intent": intent})
        assert result.code == "intent_not_allowed"


# --- INFRA-399: the requesting-authority handle on delegation intents ---
#
# ``requested_by`` is INFRA-410's exact ``RequesterRef`` shape, recorded
# on the EXISTING journal event payload of each intent where "who asked"
# was previously lost. Three properties are proven here and nowhere
# reinterpreted: the requester round-trips into the payload; a payload
# written WITHOUT it is byte-identical to today's; and a malformed one
# is a typed refusal with zero writes. Nothing is ever refused for a
# MISSING requester -- that is the first assertion of every pair below.


def _admitted_event_payload(database: Database, issue_id: str) -> str:
    row = database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'issue.admitted' "
        "AND aggregate_id = ?",
        (issue_id,),
    ).fetchone()
    assert row is not None
    return str(row["payload_json"])


def _reprioritized_event_payload(database: Database, issue_id: str) -> str:
    row = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'issue.reprioritized' AND aggregate_id = ?",
        (issue_id,),
    ).fetchone()
    assert row is not None
    return str(row["payload_json"])


def _queue_issue(
    command_service: HermesCommandService, issue_id: str, **extra: object
) -> object:
    return command_service.execute(
        {
            "intent": "queue_issue",
            "issue_id": issue_id,
            "project_key": "demo",
            "priority": 2,
            "operator_instruction_id": f"op-{issue_id}",
            **extra,
        }
    )


def test_queue_issue_without_a_requester_is_never_refused_and_is_byte_identical(
    command_service: HermesCommandService, database: Database
) -> None:
    """INFRA-399: an omitted requester refuses NOTHING (provenance is a
    record, never an authority check) and leaves the ``issue.admitted``
    payload byte-for-byte what it has always been -- the field is simply
    absent, not present-and-null."""

    result = _queue_issue(command_service, "INFRA-399A")

    assert result.code == "queued"
    payload = _admitted_event_payload(database, "INFRA-399A")
    assert "requested_by" not in payload
    assert payload == (
        '{"dependency_ready":true,"overlap_risk":0,"priority":2,'
        '"project_key":"demo"}'
    )


def test_queue_issue_records_the_requester_on_the_existing_admitted_event(
    command_service: HermesCommandService, database: Database
) -> None:
    """INFRA-399: the Coordinator's handle rides the EXISTING event --
    no new table, no new column, no migration. ``admitted_by`` stays the
    fixed authority marker ``QueueService._validate_admission`` requires,
    and the event's own ``actor`` is untouched: this records who ASKED,
    not who is authorized."""

    result = _queue_issue(
        command_service, "INFRA-399B", requested_by="coordinator"
    )

    assert result.code == "queued"
    payload = _admitted_event_payload(database, "INFRA-399B")
    assert payload == (
        '{"dependency_ready":true,"overlap_risk":0,"priority":2,'
        '"project_key":"demo","requested_by":"coordinator"}'
    )

    row = database.execute(
        "SELECT actor FROM events WHERE event_type = 'issue.admitted' "
        "AND aggregate_id = ?",
        ("INFRA-399B",),
    ).fetchone()
    assert str(row["actor"]) == "operator"


def test_queue_issue_refuses_a_malformed_requester_with_zero_writes(
    command_service: HermesCommandService, database: Database
) -> None:
    """INFRA-399 reusing INFRA-410's validation verbatim: a requester
    that is a sentence rather than a bounded token never parses, so the
    intent refuses at the boundary and admits nothing."""

    result = _queue_issue(
        command_service,
        "INFRA-399C",
        requested_by="the coordinator asked for this",
    )

    assert result.code == "invalid_command"
    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM admitted_issues WHERE issue_id = ?",
            ("INFRA-399C",),
        ).fetchone()["n"]
        == 0
    )
    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM events WHERE aggregate_id = ?",
            ("INFRA-399C",),
        ).fetchone()["n"]
        == 0
    )


def test_reprioritize_without_a_requester_keeps_its_payload_byte_identical(
    command_service: HermesCommandService, database: Database
) -> None:
    """INFRA-399: same contract on the queue-edit intent."""

    assert _queue_issue(command_service, "INFRA-399D").code == "queued"
    result = command_service.execute(
        {"intent": "reprioritize", "issue_id": "INFRA-399D", "priority": 1}
    )

    assert result.code == "reprioritized"
    assert _reprioritized_event_payload(database, "INFRA-399D") == (
        '{"from":2,"to":1}'
    )


def test_reprioritize_records_the_requester_on_its_existing_event(
    command_service: HermesCommandService, database: Database
) -> None:
    assert _queue_issue(command_service, "INFRA-399E").code == "queued"
    result = command_service.execute(
        {
            "intent": "reprioritize",
            "issue_id": "INFRA-399E",
            "priority": 4,
            "requested_by": "operator:jesse",
        }
    )

    assert result.code == "reprioritized"
    assert _reprioritized_event_payload(database, "INFRA-399E") == (
        '{"from":2,"requested_by":"operator:jesse","to":4}'
    )


def test_reprioritize_refuses_a_malformed_requester_with_zero_writes(
    command_service: HermesCommandService, database: Database
) -> None:
    assert _queue_issue(command_service, "INFRA-399F").code == "queued"
    result = command_service.execute(
        {
            "intent": "reprioritize",
            "issue_id": "INFRA-399F",
            "priority": 4,
            "requested_by": "who asked?",
        }
    )

    assert result.code == "invalid_command"
    assert (
        database.execute(
            "SELECT priority FROM admitted_issues WHERE issue_id = ?",
            ("INFRA-399F",),
        ).fetchone()["priority"]
        == 2
    )
    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM events "
            "WHERE event_type = 'issue.reprioritized'"
        ).fetchone()["n"]
        == 0
    )
