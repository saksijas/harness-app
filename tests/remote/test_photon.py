"""Photon gateway tests over the real ConfirmationService (INFRA-178).

Every test runs against a temp sqlite database, an injected clock, and the
same fakes the confirmation-service and auth suites use — no real process,
socket, or Keychain. The gateway is exercised as a thin caller: these tests
assert that the same phrase, expiry, idempotency, and audit behaviour the
console and API already prove hold unchanged behind the Photon grammar.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.remote.commands import ConfirmationService
from hermes_orchestrator.remote.photon import (
    COMMAND_NOT_RECOGNIZED,
    COMMAND_NOT_RECOGNIZED_REPLY,
    HELP_TEXT,
    INSTRUCTION_INVALID,
    NOT_AUTHORIZED_REPLY,
    NOT_WIRED,
    NOT_WIRED_REPLY,
    OPERATOR_NUMBER_ACCOUNT,
    PHOTON_SERVICE,
    REPLY_MAX_LENGTH,
    SENDER_SIGNING_ACCOUNT,
    UNKNOWN_PROJECT,
    ParsedCommand,
    ParseFailure,
    PhotonAllowlist,
    PhotonCommandParser,
    PhotonEnvelope,
    PhotonGateway,
    PhotonPolicy,
    PhotonStartupRefused,
)
from hermes_orchestrator.remote.policy import RemoteIntent, RemotePolicy
from hermes_orchestrator.remote.views import FORBIDDEN_VALUE_TERMS
from tests.remote.test_auth import FakeClock, FakeKeychain
from tests.remote.test_commands import FakeExecutor, FakeTargets

OPERATOR_NUMBER = "+1 555-123-4567"
SIGNING_SECRET = "photon-sender-signing-secret"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def database(tmp_path: Path):
    opened = Database.open(tmp_path / "state.db")
    yield opened
    opened.close()


@pytest.fixture
def keychain() -> FakeKeychain:
    fake = FakeKeychain()
    fake.create(PHOTON_SERVICE, OPERATOR_NUMBER_ACCOUNT, OPERATOR_NUMBER)
    fake.create(PHOTON_SERVICE, SENDER_SIGNING_ACCOUNT, SIGNING_SECRET)
    return fake


@pytest.fixture
def allowlist(keychain: FakeKeychain) -> PhotonAllowlist:
    return PhotonAllowlist(keychain=keychain)


def envelope(
    text: str,
    *,
    sender: str = OPERATOR_NUMBER,
    is_group: bool = False,
    telemetry_enabled: bool = False,
    message_id: str = "msg-1",
) -> PhotonEnvelope:
    return PhotonEnvelope(
        message_id=message_id,
        sender=sender,
        is_group=is_group,
        telemetry_enabled=telemetry_enabled,
        text=text,
        received_at=datetime(2026, 8, 28, 12, 0, 0, tzinfo=UTC),
    )


def make_gateway(
    database: Database,
    clock: FakeClock,
    *,
    keychain: FakeKeychain | None = None,
    executor: FakeExecutor | None = None,
    targets: FakeTargets | None = None,
    status_text: Callable[[], str] | None = None,
    commands_enabled: bool = True,
    known_projects: Callable[[], Sequence[str]] | None = None,
    project_status: Callable[[str, str | None], str] | None = None,
    project_detail: Callable[[str, str | None, int], str] | None = None,
    orchestrator_instruction: (
        Callable[[str, str, str, str], str] | None
    ) = None,
) -> tuple[PhotonGateway, FakeExecutor, PhotonAllowlist]:
    if keychain is None:
        keychain = FakeKeychain()
        keychain.create(PHOTON_SERVICE, OPERATOR_NUMBER_ACCOUNT, OPERATOR_NUMBER)
        keychain.create(PHOTON_SERVICE, SENDER_SIGNING_ACCOUNT, SIGNING_SECRET)
    resolved_allowlist = PhotonAllowlist(keychain=keychain)
    policy = PhotonPolicy(allowlist=resolved_allowlist)
    executor = executor if executor is not None else FakeExecutor()
    targets = targets if targets is not None else FakeTargets()
    confirmations = ConfirmationService(
        database=database,
        events=EventStore(database),
        policy=RemotePolicy(),
        targets=targets,
        executor=executor,
        now=clock.now,
    )
    gateway = PhotonGateway(
        confirmations,
        policy,
        PhotonCommandParser(),
        status_text if status_text is not None else (lambda: "all clear"),
        EventStore(database),
        clock.now,
        database,
        commands_enabled=commands_enabled,
        known_projects=known_projects,
        project_status=project_status,
        project_detail=project_detail,
        orchestrator_instruction=orchestrator_instruction,
    )
    return gateway, executor, resolved_allowlist


def extract_phrase(text: str) -> str:
    prefix = "Reply exactly: "
    assert text.startswith(prefix)
    marker = text.index(" (expires in")
    return text[len(prefix) : marker]


# --- envelope authorization --------------------------------------------------


def test_group_message_rejected_before_parsing(database, clock) -> None:
    gateway, executor, _ = make_gateway(database, clock)

    reply = gateway.handle(envelope("pause demo", is_group=True))

    assert reply.text == NOT_AUTHORIZED_REPLY
    assert reply.code == "groups_not_allowed"
    assert executor.calls == []
    events = EventStore(database).list_after(0)
    assert [event.event_type for event in events] == ["photon_message_refused"]
    assert events[0].payload == {"reason": "groups_not_allowed"}


def test_unknown_sender_rejected_before_parsing(database, clock) -> None:
    gateway, executor, _ = make_gateway(database, clock)

    reply = gateway.handle(envelope("pause demo", sender="+19995551234"))

    assert reply.text == NOT_AUTHORIZED_REPLY
    assert reply.code == "sender_not_allowed"
    assert executor.calls == []
    events = EventStore(database).list_after(0)
    assert [event.event_type for event in events] == ["photon_message_refused"]
    assert events[0].payload == {"reason": "sender_not_allowed"}


def test_telemetry_enabled_refuses_each_message(database, clock) -> None:
    gateway, executor, _ = make_gateway(database, clock)

    reply = gateway.handle(envelope("status", telemetry_enabled=True))

    assert reply.text == NOT_AUTHORIZED_REPLY
    assert reply.code == "telemetry_enabled"
    assert executor.calls == []
    events = EventStore(database).list_after(0)
    assert [event.event_type for event in events] == ["photon_message_refused"]
    assert events[0].payload == {"reason": "telemetry_enabled"}


def test_telemetry_enabled_takes_precedence_over_group_and_sender(
    database, clock
) -> None:
    gateway, executor, _ = make_gateway(database, clock)

    reply = gateway.handle(
        envelope(
            "pause demo",
            is_group=True,
            sender="+19995551234",
            telemetry_enabled=True,
        )
    )

    assert reply.code == "telemetry_enabled"
    assert executor.calls == []


def test_allowlist_matches_despite_formatting_differences(database, clock) -> None:
    gateway, executor, _ = make_gateway(database, clock)

    reply = gateway.handle(envelope("status", sender="15551234567"))

    assert reply.code == "status"
    assert executor.calls == []


# --- startup refusal ---------------------------------------------------------


def test_telemetry_enabled_refuses_start(allowlist: PhotonAllowlist) -> None:
    policy = PhotonPolicy(allowlist=allowlist)

    with pytest.raises(PhotonStartupRefused):
        policy.verify_startup(telemetry_enabled=True)


def test_missing_allowlist_refuses_start() -> None:
    policy = PhotonPolicy(allowlist=PhotonAllowlist(keychain=FakeKeychain()))

    with pytest.raises(PhotonStartupRefused):
        policy.verify_startup(telemetry_enabled=False)


def test_configured_allowlist_and_no_telemetry_permits_start(
    allowlist: PhotonAllowlist,
) -> None:
    policy = PhotonPolicy(allowlist=allowlist)

    policy.verify_startup(telemetry_enabled=False)  # must not raise


# --- grammar round trips ------------------------------------------------------


GRAMMAR_CASES = [
    (
        "pause demo",
        {
            "intent": "pause",
            "project_key": "demo",
            "reason": "remote operator confirmation",
        },
    ),
    ("resume demo", {"intent": "resume", "project_key": "demo"}),
    ("retry INFRA-1", {"intent": "retry", "issue_id": "INFRA-1"}),
    (
        "reprioritize INFRA-1 3",
        {"intent": "reprioritize", "issue_id": "INFRA-1", "priority": 3},
    ),
    ("approve-stall demo", {"intent": "approve_stall", "project_key": "demo"}),
    (
        "checkpoint demo",
        {"intent": "request_checkpoint", "project_key": "demo"},
    ),
    ("cleanup demo", {"intent": "request_cleanup", "project_key": "demo"}),
]


@pytest.mark.parametrize("text, expected_payload", GRAMMAR_CASES)
def test_grammar_round_trips_through_prepare_and_confirm(
    database, clock, text, expected_payload
) -> None:
    targets = FakeTargets()
    targets.known.add(("issue", "INFRA-1"))
    gateway, executor, _ = make_gateway(database, clock, targets=targets)

    prepared = gateway.handle(envelope(text, message_id="msg-1"))
    assert prepared.code == "confirmation_required"
    phrase = extract_phrase(prepared.text)

    confirmed = gateway.handle(envelope(phrase, message_id="msg-2"))

    assert confirmed.code == "accepted"
    assert executor.calls == [expected_payload]


def test_queue_issue_round_trips_with_a_minted_instruction_id(database, clock) -> None:
    gateway, executor, _ = make_gateway(database, clock)

    prepared = gateway.handle(envelope("queue INFRA-7 demo 2", message_id="msg-1"))
    assert prepared.code == "confirmation_required"
    phrase = extract_phrase(prepared.text)

    confirmed = gateway.handle(envelope(phrase, message_id="msg-2"))

    assert confirmed.code == "accepted"
    assert len(executor.calls) == 1
    call = executor.calls[0]
    assert call["intent"] == "queue_issue"
    assert call["project_key"] == "demo"
    assert call["issue_id"] == "INFRA-7"
    assert call["priority"] == 2
    # Never the operator's own text: a distinct minted identity per prepare.
    assert call["operator_instruction_id"].startswith("photon-")
    assert "INFRA-7" not in call["operator_instruction_id"]


def test_status_calls_the_injected_status_text(database, clock) -> None:
    gateway, executor, _ = make_gateway(
        database, clock, status_text=lambda: "queue empty"
    )

    reply = gateway.handle(envelope("status"))

    assert reply.code == "status"
    assert reply.text == "queue empty"
    assert executor.calls == []


def test_capitalized_status_from_an_operator_dm_is_recognized(database, clock) -> None:
    gateway, executor, _ = make_gateway(
        database, clock, status_text=lambda: "queue empty"
    )

    # Test uppercase variants and leading/trailing whitespace
    for text in ["Status", "STATUS", " status ", " Status ", "  STATUS  "]:
        reply = gateway.handle(envelope(text))
        assert reply.code == "status", f"Failed for text: {text!r}"
        assert reply.text == "queue empty", f"Failed for text: {text!r}"
        assert executor.calls == []


def test_mutating_command_words_stay_case_and_whitespace_exact(database, clock) -> None:
    """Only the read-only status word tolerates dictation drift.

    INFRA-179 live retest: a capitalised ``Status`` must work, but a
    capitalised or padded mutating command must still be refused so
    dictation drift can never prepare or confirm one.
    """

    gateway, executor, _ = make_gateway(database, clock)
    for text in ("Queue INFRA-1 demo 2", " queue INFRA-1 demo 2", "Pause demo"):
        reply = gateway.handle(envelope(text))
        assert reply.code == "command_not_recognized", text
        assert reply.text == COMMAND_NOT_RECOGNIZED_REPLY
    assert executor.calls == []


# --- grammar rejection --------------------------------------------------------


BAD_GRAMMAR_CASES = [
    " pause demo",
    "pause demo ",
    "PAUSE DEMO",
    "pause demo extra",
    'pause "demo"',
    "pause",
    "pause  demo",
    "pause аemo",  # noqa: RUF001, RUF003 -- Cyrillic а look-alike for 'a'
    "pause dem０",  # noqa: RUF001 -- fullwidth digit
    "pause de‍jmo",  # zero-width joiner embedded mid-token
    "pause demo;",
    "queue infra-7 demo 2",  # lowercase issue id fails the ISSUE pattern
    "queue INFRA-7 DEMO 2",  # uppercase project fails the PROJECT pattern
    "reprioritize INFRA-1 9",  # priority out of 1-4
    "",
]


@pytest.mark.parametrize("text", BAD_GRAMMAR_CASES)
def test_malformed_input_is_rejected_without_naming_the_grammar(
    database, clock, text
) -> None:
    gateway, executor, _ = make_gateway(database, clock)

    reply = gateway.handle(envelope(text))

    assert reply.code == "command_not_recognized"
    assert reply.text == COMMAND_NOT_RECOGNIZED_REPLY
    assert executor.calls == []


# --- confirmation semantics ----------------------------------------------------


def test_confirmation_phrase_from_another_session_never_matches(
    database, clock
) -> None:
    keychain_a = FakeKeychain()
    keychain_a.create(PHOTON_SERVICE, OPERATOR_NUMBER_ACCOUNT, "+15550000001")
    keychain_a.create(PHOTON_SERVICE, SENDER_SIGNING_ACCOUNT, "signing-a")
    keychain_b = FakeKeychain()
    keychain_b.create(PHOTON_SERVICE, OPERATOR_NUMBER_ACCOUNT, "+15550000002")
    keychain_b.create(PHOTON_SERVICE, SENDER_SIGNING_ACCOUNT, "signing-b")

    executor = FakeExecutor()
    confirmations = ConfirmationService(
        database=database,
        events=EventStore(database),
        policy=RemotePolicy(),
        targets=FakeTargets(),
        executor=executor,
        now=clock.now,
    )
    events = EventStore(database)
    gateway_a = PhotonGateway(
        confirmations,
        PhotonPolicy(allowlist=PhotonAllowlist(keychain=keychain_a)),
        PhotonCommandParser(),
        lambda: "",
        events,
        clock.now,
        database,
    )
    gateway_b = PhotonGateway(
        confirmations,
        PhotonPolicy(allowlist=PhotonAllowlist(keychain=keychain_b)),
        PhotonCommandParser(),
        lambda: "",
        events,
        clock.now,
        database,
    )

    prepared = gateway_a.handle(
        envelope("pause demo", sender="+15550000001", message_id="a-1")
    )
    phrase = extract_phrase(prepared.text)

    reply = gateway_b.handle(envelope(phrase, sender="+15550000002", message_id="b-1"))

    assert reply.code == "command_not_recognized"
    assert executor.calls == []


def test_confirmation_expires_after_120_seconds(database, clock) -> None:
    gateway, executor, _ = make_gateway(database, clock)
    prepared = gateway.handle(envelope("pause demo", message_id="msg-1"))
    phrase = extract_phrase(prepared.text)

    clock.advance(seconds=121)

    reply = gateway.handle(envelope(phrase, message_id="msg-2"))

    assert reply.code == "confirmation_expired"
    assert reply.text == "Error: confirmation_expired."
    assert executor.calls == []


def test_confirmation_within_120_seconds_still_succeeds(database, clock) -> None:
    gateway, executor, _ = make_gateway(database, clock)
    prepared = gateway.handle(envelope("pause demo", message_id="msg-1"))
    phrase = extract_phrase(prepared.text)

    clock.advance(seconds=119)

    reply = gateway.handle(envelope(phrase, message_id="msg-2"))

    assert reply.code == "accepted"
    assert len(executor.calls) == 1


def test_replayed_confirmation_is_refused(database, clock) -> None:
    gateway, executor, _ = make_gateway(database, clock)
    prepared = gateway.handle(envelope("pause demo", message_id="msg-1"))
    phrase = extract_phrase(prepared.text)

    first = gateway.handle(envelope(phrase, message_id="msg-2"))
    assert first.code == "accepted"
    assert len(executor.calls) == 1

    second = gateway.handle(envelope(phrase, message_id="msg-3"))

    assert second.code == "confirmation_replayed"
    assert len(executor.calls) == 1


def test_redelivered_message_id_returns_stored_result_without_reexecuting(
    database, clock
) -> None:
    gateway, executor, _ = make_gateway(database, clock)
    prepared = gateway.handle(envelope("pause demo", message_id="msg-1"))
    phrase = extract_phrase(prepared.text)

    first = gateway.handle(envelope(phrase, message_id="msg-2"))
    second = gateway.handle(envelope(phrase, message_id="msg-2"))

    assert first.code == "accepted"
    assert second.code == "accepted"
    assert first.text == second.text
    assert len(executor.calls) == 1


def test_confirmation_survives_gateway_restart_via_database_recovery(
    tmp_path: Path, clock: FakeClock
) -> None:
    path = tmp_path / "state.db"
    first_db = Database.open(path)
    gateway, _, _ = make_gateway(first_db, clock)
    prepared = gateway.handle(envelope("pause demo", message_id="msg-1"))
    phrase = extract_phrase(prepared.text)
    first_db.close()

    reopened = Database.open(path)
    try:
        # A fresh gateway (empty in-memory cache) must recover the pending
        # confirmation from remote_pending_commands to confirm it.
        restarted_gateway, restarted_executor, _ = make_gateway(reopened, clock)
        reply = restarted_gateway.handle(envelope(phrase, message_id="msg-2"))
        assert reply.code == "accepted"
        assert len(restarted_executor.calls) == 1
    finally:
        reopened.close()


# --- reply screening and truncation -------------------------------------------


@pytest.mark.parametrize("term", FORBIDDEN_VALUE_TERMS)
def test_status_reply_never_leaks_a_forbidden_term(database, clock, term) -> None:
    tainted = f"status includes a {term} value in the summary"
    gateway, executor, _ = make_gateway(database, clock, status_text=lambda: tainted)

    reply = gateway.handle(envelope("status"))

    assert reply.code == "redaction_failure"
    lowered = reply.text.lower()
    for forbidden in FORBIDDEN_VALUE_TERMS:
        assert forbidden not in lowered
    assert executor.calls == []


def test_long_status_reply_is_bounded_for_a_watch(database, clock) -> None:
    long_text = "\n".join(f"- issue-{index}: queued" for index in range(400))
    gateway, _, _ = make_gateway(database, clock, status_text=lambda: long_text)

    reply = gateway.handle(envelope("status"))

    assert len(reply.text) <= REPLY_MAX_LENGTH
    assert reply.text.endswith("Use the operations console for full detail.")


def test_short_status_reply_is_untouched(database, clock) -> None:
    gateway, _, _ = make_gateway(database, clock, status_text=lambda: "queue empty")

    reply = gateway.handle(envelope("status"))

    assert reply.text == "queue empty"


# --- audit trail ---------------------------------------------------------------


def test_handled_messages_append_photon_message_handled_with_code_only(
    database, clock
) -> None:
    gateway, _, _ = make_gateway(database, clock)

    gateway.handle(envelope("bogus command"))

    events = EventStore(database).list_after(0)
    handled = [
        event for event in events if event.event_type == "photon_message_handled"
    ]
    assert len(handled) == 1
    assert handled[0].payload == {"code": "command_not_recognized"}


def test_prepared_commands_still_emit_the_confirmation_service_audit_trail(
    database, clock
) -> None:
    gateway, _, _ = make_gateway(database, clock)

    gateway.handle(envelope("pause demo", message_id="msg-1"))

    events = EventStore(database).list_after(0)
    event_types = [event.event_type for event in events]
    assert "remote_command_prepared" in event_types
    assert "photon_message_handled" in event_types


# --- INFRA-250: project-scoped status, detail, help --------------------------


@pytest.mark.parametrize(
    "text, expected_project, expected_topic",
    [
        ("Status pr2", "pr2", None),
        ("STATUS PR2 Agents", "pr2", "agents"),
        ("status pr2 work", "pr2", "work"),
        ("status pr2 REVIEWS", "pr2", "reviews"),
    ],
)
def test_status_project_grammar_is_case_insensitive_and_normalized(
    text: str, expected_project: str, expected_topic: str | None
) -> None:
    parsed = PhotonCommandParser().parse(text)

    assert isinstance(parsed, ParsedCommand)
    assert parsed.intent == RemoteIntent.STATUS_PROJECT
    assert parsed.target == expected_project
    assert parsed.parameters == {"topic": expected_topic}


def test_detail_grammar_parses_project_topic_and_page() -> None:
    parsed = PhotonCommandParser().parse("detail pr2 work 2")

    assert isinstance(parsed, ParsedCommand)
    assert parsed.intent == RemoteIntent.DETAIL
    assert parsed.target == "pr2"
    assert parsed.parameters == {"topic": "work", "page": 2}


def test_detail_grammar_defaults_topic_and_page() -> None:
    parsed = PhotonCommandParser().parse("Detail PR2")

    assert isinstance(parsed, ParsedCommand)
    assert parsed.target == "pr2"
    assert parsed.parameters == {"topic": None, "page": 1}


def test_detail_grammar_accepts_a_bare_page_without_a_topic() -> None:
    parsed = PhotonCommandParser().parse("detail pr2 3")

    assert isinstance(parsed, ParsedCommand)
    assert parsed.parameters == {"topic": None, "page": 3}


@pytest.mark.parametrize(
    "text",
    [
        "status pr2 nonsense",
        "detail pr2 nonsense 1",
        "detail pr2 work 0",
        "detail pr2 work 2 3",
        "status PR2!",
    ],
)
def test_status_and_detail_reject_unknown_topics_pages_and_projects(
    text: str,
) -> None:
    parsed = PhotonCommandParser().parse(text)

    assert parsed == ParseFailure(COMMAND_NOT_RECOGNIZED)


@pytest.mark.parametrize("text", ["help", "Help", "HELP"])
def test_help_grammar_is_case_insensitive(text: str) -> None:
    assert PhotonCommandParser().parse(text) == ParsedCommand(
        RemoteIntent.HELP, None, {}
    )


def test_help_command_renders_the_grammar_reference(database, clock) -> None:
    gateway, executor, _ = make_gateway(database, clock)

    reply = gateway.handle(envelope("HELP"))

    assert reply.code == "help"
    assert reply.text == HELP_TEXT
    assert len(reply.text) <= REPLY_MAX_LENGTH
    assert executor.calls == []


def test_unknown_command_guidance_points_to_help(database, clock) -> None:
    gateway, executor, _ = make_gateway(database, clock)

    reply = gateway.handle(envelope("bogus"))

    assert reply.code == COMMAND_NOT_RECOGNIZED
    assert reply.text == COMMAND_NOT_RECOGNIZED_REPLY
    assert reply.text == "Command not recognized. Send help for the command list."
    assert executor.calls == []


def test_unknown_project_guidance_lists_known_projects(database, clock) -> None:
    gateway, executor, _ = make_gateway(
        database, clock, known_projects=lambda: ["demo", "other"]
    )

    reply = gateway.handle(envelope("status pr2"))

    assert reply.code == UNKNOWN_PROJECT
    assert reply.text == "Unknown project pr2. Known: demo, other."
    assert executor.calls == []


def test_known_project_status_is_not_blocked_by_the_project_check(
    database, clock
) -> None:
    gateway, executor, _ = make_gateway(
        database,
        clock,
        known_projects=lambda: ["pr2"],
        project_status=lambda project, topic: f"{project}:{topic}",
    )

    reply = gateway.handle(envelope("status pr2 work"))

    assert reply.code == "status_project"
    assert reply.text == "pr2:work"
    assert executor.calls == []


def test_unauthorized_sender_gets_the_neutral_reply_for_new_commands(
    database, clock
) -> None:
    gateway, executor, _ = make_gateway(database, clock)

    for text in ("help", "orchestrator x do things"):
        reply = gateway.handle(envelope(text, sender="+19995551234"))
        assert reply.text == NOT_AUTHORIZED_REPLY
        assert reply.code == "sender_not_allowed"
    assert executor.calls == []


@pytest.mark.parametrize(
    "text",
    ["status pr2", "detail pr2", "orchestrator pr2 do the thing"],
)
def test_new_read_and_instruction_commands_are_not_wired_by_default(
    database, clock, text: str
) -> None:
    gateway, executor, _ = make_gateway(database, clock)

    reply = gateway.handle(envelope(text))

    assert reply.code == NOT_WIRED
    assert reply.text == NOT_WIRED_REPLY
    assert executor.calls == []


def test_project_status_handler_is_called_and_its_text_returned(
    database, clock
) -> None:
    gateway, executor, _ = make_gateway(
        database,
        clock,
        project_status=lambda project, topic: f"status for {project}/{topic}",
    )

    reply = gateway.handle(envelope("status pr2 blockers"))

    assert reply.code == "status_project"
    assert reply.text == "status for pr2/blockers"
    assert executor.calls == []


def test_project_detail_handler_is_called_with_project_topic_and_page(
    database, clock
) -> None:
    seen: dict[str, tuple[str, str | None, int]] = {}

    def handler(project: str, topic: str | None, page: int) -> str:
        seen["args"] = (project, topic, page)
        return "detail text"

    gateway, executor, _ = make_gateway(database, clock, project_detail=handler)

    reply = gateway.handle(envelope("detail pr2 work 2"))

    assert reply.code == "detail"
    assert reply.text == "detail text"
    assert seen["args"] == ("pr2", "work", 2)
    assert executor.calls == []


# --- INFRA-250: orchestrator PROJECT <instruction> ----------------------------


def test_orchestrator_instruction_preserves_text_and_hashes_it() -> None:
    parsed = PhotonCommandParser().parse(
        "orchestrator pr2 Please rebase the wiring branch"
    )

    assert isinstance(parsed, ParsedCommand)
    assert parsed.intent == RemoteIntent.ORCHESTRATOR_INSTRUCTION
    assert parsed.target == "pr2"
    assert parsed.parameters["instruction"] == "Please rebase the wiring branch"
    assert parsed.parameters["instruction_sha256"] == hashlib.sha256(
        b"Please rebase the wiring branch"
    ).hexdigest()


def test_orchestrator_instruction_normalizes_the_project_token() -> None:
    parsed = PhotonCommandParser().parse("orchestrator PR2 do the thing")

    assert isinstance(parsed, ParsedCommand)
    assert parsed.target == "pr2"


def test_orchestrator_instruction_allows_embedded_newlines() -> None:
    parsed = PhotonCommandParser().parse("orchestrator pr2 line one\nline two")

    assert isinstance(parsed, ParsedCommand)
    assert parsed.parameters["instruction"] == "line one\nline two"


def test_orchestrator_instruction_rejects_control_characters() -> None:
    parsed = PhotonCommandParser().parse("orchestrator pr2 bad\x00instruction")

    assert parsed == ParseFailure(INSTRUCTION_INVALID)


def test_orchestrator_instruction_requires_nonempty_text() -> None:
    parsed = PhotonCommandParser().parse("orchestrator pr2")

    assert parsed == ParseFailure(INSTRUCTION_INVALID)


def test_orchestrator_instruction_enforces_the_600_character_bound() -> None:
    parser = PhotonCommandParser()

    at_limit = parser.parse("orchestrator pr2 " + ("a" * 600))
    assert isinstance(at_limit, ParsedCommand)

    over_limit = parser.parse("orchestrator pr2 " + ("a" * 601))
    assert over_limit == ParseFailure(INSTRUCTION_INVALID)


def test_orchestrator_capitalized_head_is_not_accepted() -> None:
    parsed = PhotonCommandParser().parse("Orchestrator pr2 x")

    assert parsed == ParseFailure(COMMAND_NOT_RECOGNIZED)


def test_orchestrator_instruction_rejects_an_invalid_project_token() -> None:
    parsed = PhotonCommandParser().parse("orchestrator PR2! do the thing")

    assert parsed == ParseFailure(COMMAND_NOT_RECOGNIZED)


def test_orchestrator_instruction_handler_receives_everything_and_hides_the_text(
    database, clock
) -> None:
    seen: dict[str, tuple[str, str, str, str]] = {}

    def handler(project: str, instruction: str, digest: str, message_id: str) -> str:
        seen["args"] = (project, instruction, digest, message_id)
        return f"Received instruction {digest[:8]} for {project}; delivery pending."

    gateway, executor, _ = make_gateway(
        database, clock, orchestrator_instruction=handler
    )

    instruction = "Please rebase the wiring branch"
    reply = gateway.handle(
        envelope(f"orchestrator pr2 {instruction}", message_id="msg-9")
    )

    digest = hashlib.sha256(instruction.encode()).hexdigest()
    assert seen["args"] == ("pr2", instruction, digest, "msg-9")
    assert reply.code == "orchestrator_instruction"
    expected = f"Received instruction {digest[:8]} for pr2; delivery pending."
    assert reply.text == expected
    assert executor.calls == []

    events = EventStore(database).list_after(0)
    handled = [
        event for event in events if event.event_type == "photon_message_handled"
    ]
    assert handled[0].payload == {"code": "orchestrator_instruction"}
    assert instruction not in str(handled[0].payload)
