"""Apple Watch reply shaping for the Photon channel (INFRA-237).

Layered on the INFRA-178 gateway and proven over the real
``ConfirmationService``: a bounded, line-whole reply; status and
confirmation semantics first; nothing that must be copied; a
notifications-first rollout in which no command -- and no confirmation --
is reachable until commands are enabled; confirmation only by typing the
exact phrase, never by tapping.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.remote.photon import (
    COMMAND_NOT_RECOGNIZED,
    COMMAND_NOT_RECOGNIZED_REPLY,
    COMMANDS_DISABLED,
    COMMANDS_DISABLED_REPLY,
    NOT_AUTHORIZED_REPLY,
    OPERATOR_NUMBER_ACCOUNT,
    PHOTON_SERVICE,
    REPLY_MAX_LENGTH,
    SENDER_SIGNING_ACCOUNT,
    PhotonCommandParser,
    PhotonGateway,
)
from hermes_orchestrator.remote.views import FORBIDDEN_VALUE_TERMS
from tests.remote.test_auth import FakeKeychain
from tests.remote.test_photon import (
    FakeClock,
    envelope,
    extract_phrase,
    make_gateway,
)
from tests.remote.test_photon_sidecar import (
    OPERATOR_DM,
    OPERATOR_NUMBER,
    SIGNING_SECRET,
    FakeSidecar,
    event,
    make_dependencies,
    run_over,
)

CONSOLE_POINTER = "Use the operations console for full detail."
_LOOKS_COPYABLE = re.compile(r"[0-9a-f]{8,}|https?://|corr-\d+", re.IGNORECASE)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def database(tmp_path: Path):
    opened = Database.open(tmp_path / "state.db")
    yield opened
    opened.close()


@pytest.fixture
def sidecar_keychain() -> FakeKeychain:
    fake = FakeKeychain()
    fake.create(PHOTON_SERVICE, OPERATOR_NUMBER_ACCOUNT, OPERATOR_NUMBER)
    fake.create(PHOTON_SERVICE, SENDER_SIGNING_ACCOUNT, SIGNING_SECRET)
    return fake


# --- bounded, line-whole replies ----------------------------------------------


def test_truncation_keeps_whole_lines_only(database, clock) -> None:
    lines = [f"- project-{index:03d}: registered" for index in range(60)]
    gateway, _, _ = make_gateway(
        database, clock, status_text=lambda: "\n".join(["projects: 60", *lines])
    )

    reply = gateway.handle(envelope("status"))

    assert len(reply.text) <= REPLY_MAX_LENGTH
    body, pointer = reply.text.rsplit("\n", 1)
    assert pointer == CONSOLE_POINTER
    kept = body.split("\n")
    assert kept[0] == "projects: 60"
    # Every surviving line is one complete original line, never a fragment.
    assert all(line in lines or line == "projects: 60" for line in kept)
    assert len(kept) < 61


def test_forbidden_term_beyond_the_visible_bound_is_still_refused(
    database, clock
) -> None:
    """Screening runs over the whole text before truncation, so a secret
    past the bound is never half-shown and never silently dropped."""
    term = sorted(FORBIDDEN_VALUE_TERMS)[0]
    padding = "\n".join(f"- line {index}: fine" for index in range(200))
    gateway, _, _ = make_gateway(
        database, clock, status_text=lambda: padding + f"\nsecret {term}=abc"
    )

    reply = gateway.handle(envelope("status"))

    assert reply.code == "redaction_failure"
    assert term not in reply.text.lower()
    assert "line 0" not in reply.text


def test_a_single_overlong_line_is_cut_at_a_word_boundary(database, clock) -> None:
    gateway, _, _ = make_gateway(
        database, clock, status_text=lambda: " ".join(["word"] * 200)
    )

    reply = gateway.handle(envelope("status"))

    body, pointer = reply.text.rsplit("\n", 1)
    assert pointer == CONSOLE_POINTER
    assert set(body.split(" ")) == {"word"}
    assert len(reply.text) <= REPLY_MAX_LENGTH


# --- nothing to copy ---------------------------------------------------------------


def test_confirmation_result_carries_no_identifier(database, clock) -> None:
    gateway, executor, _ = make_gateway(database, clock)
    prepared = gateway.handle(envelope("pause demo", message_id="m1"))
    phrase = extract_phrase(prepared.text)

    confirmed = gateway.handle(envelope(phrase, message_id="m2"))

    assert confirmed.code == "accepted"
    assert confirmed.text == "Result: accepted."
    assert _LOOKS_COPYABLE.search(confirmed.text) is None
    assert len(executor.calls) == 1


def test_confirmation_prompt_has_only_the_phrase_and_the_expiry(
    database, clock
) -> None:
    gateway, _, _ = make_gateway(database, clock)

    prepared = gateway.handle(envelope("pause demo"))

    phrase = extract_phrase(prepared.text)
    assert prepared.text == f"Reply exactly: {phrase} (expires in 120s)"
    assert "http" not in prepared.text
    assert len(prepared.text) <= REPLY_MAX_LENGTH


# --- confirmation only by the exact typed phrase ---------------------------


@pytest.mark.parametrize(
    "drift",
    [
        lambda p: p[0].lower() + p[1:],
        lambda p: p.capitalize(),
        lambda p: p + ".",
        lambda p: p + "!",
        lambda p: p.replace(" ", "-").replace("-", "-", 1),
        lambda p: p.replace(" ", "\u2013"),  # en dash from dictation
        lambda p: f"\u201c{p}\u201d",  # smart quotes
        lambda p: f"{p} please",
        lambda p: f"Reply {p}",
        lambda p: p[:-1],
    ],
)
def test_dictation_drift_never_confirms(database, clock, drift) -> None:
    gateway, executor, _ = make_gateway(database, clock)
    prepared = gateway.handle(envelope("pause demo", message_id="m1"))
    phrase = extract_phrase(prepared.text)
    drifted = drift(phrase)
    assert drifted != phrase

    reply = gateway.handle(envelope(drifted, message_id="m2"))

    assert reply.code == COMMAND_NOT_RECOGNIZED
    assert reply.text == COMMAND_NOT_RECOGNIZED_REPLY
    assert executor.calls == []
    # The exact phrase still confirms afterwards: drift consumed nothing.
    confirmed = gateway.handle(envelope(phrase, message_id="m3"))
    assert confirmed.code == "accepted"
    assert len(executor.calls) == 1


def test_a_tapback_or_poll_choice_never_confirms(
    database, sidecar_keychain, tmp_path
) -> None:
    """No tappable confirm exists: reaction and poll_option content carries
    no command text, so even one whose payload equals the phrase is not a
    confirmation."""

    def second_batch() -> list[str]:
        phrase = extract_phrase(str(fake.sent[0]["text"]))
        return [
            event(
                "",
                message_id="msg-2",
                content={
                    "type": "reaction",
                    "emoji": phrase,
                    "targetMessageId": "out-1",
                },
            ),
            event(
                "",
                message_id="msg-3",
                content={"type": "poll_option", "title": phrase, "selected": True},
            ),
            event(phrase, message_id="msg-4"),
        ]

    fake = FakeSidecar(
        [lambda: [event("pause demo", message_id="msg-1")], second_batch]
    )
    run_over(fake, database, sidecar_keychain, tmp_path)

    codes = [
        e.payload["code"]
        for e in EventStore(database).list_after(0)
        if e.event_type == "photon_message_handled"
    ]
    assert codes == [
        "confirmation_required",
        COMMAND_NOT_RECOGNIZED,
        COMMAND_NOT_RECOGNIZED,
        "accepted",
    ]
    assert [item["spaceId"] for item in fake.sent] == [OPERATOR_DM] * 4
    executed = [
        e
        for e in EventStore(database).list_after(0)
        if e.event_type == "remote_command_executed"
    ]
    assert len(executed) == 1


# --- notifications before commands -------------------------------------------


def test_commands_disabled_by_default_in_the_wired_gateway(
    database, sidecar_keychain, tmp_path
) -> None:
    from hermes_orchestrator.remote.serve import build_photon_dependencies

    dependencies = build_photon_dependencies(
        database=database,
        github_repos={"demo": "owner/demo"},
        playbook_path=tmp_path / "playbooks.yaml",
        secret_store=sidecar_keychain,
    )
    assert dependencies.gateway.commands_enabled is False
    assert make_dependencies(
        database, sidecar_keychain, tmp_path
    ).gateway.commands_enabled


# --- INFRA-250: project-scoped status over the real production sidecar ------


def test_status_project_over_the_production_sidecar_composition(
    database, sidecar_keychain, tmp_path
) -> None:
    """``Status pr2`` and ``detail pr2 agents 1`` over the SAME wiring
    (``build_photon_dependencies`` + the real sidecar transport) proven
    elsewhere in this module -- and an unauthorized sender is still
    refused exactly as before, with the project-scoped commands wired."""

    from hermes_orchestrator.config import PolicyConfig, ProjectConfig, Settings
    from hermes_orchestrator.remote.serve import (
        build_photon_dependencies,
        run_photon_gateway,
    )
    from tests.remote.test_photon_sidecar import (
        OTHER_DM,
        make_transport,
        other_dm_event,
    )

    settings = Settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={
            "pr2": ProjectConfig(
                linear_team="infrastructure",
                repo_path=tmp_path / "repo",
                integration_branch="main",
                github_repo="owner/pr2",
            )
        },
        policy=PolicyConfig(),
    )
    dependencies = build_photon_dependencies(
        database=database,
        github_repos={"demo": "owner/demo"},
        playbook_path=tmp_path / "playbooks.yaml",
        secret_store=sidecar_keychain,
        commands_enabled=True,
        settings=settings,
    )
    fake = FakeSidecar(
        [
            lambda: [
                event("Status pr2", message_id="msg-1"),
                other_dm_event("Status pr2", message_id="msg-2"),
                event("detail pr2 agents 1", message_id="msg-3"),
            ]
        ]
    )
    try:
        run_photon_gateway(
            dependencies, make_transport(fake), telemetry_enabled=False
        )
    finally:
        fake.close()

    assert len(fake.sent) == 3
    space_ids = [item["spaceId"] for item in fake.sent]
    texts = fake.sent_texts()
    assert space_ids == [OPERATOR_DM, OTHER_DM, OPERATOR_DM]
    assert "pr2 as of" in texts[0]
    assert "agents:" in texts[0]
    # The unauthorized other-DM sender's identical command text is
    # refused before it is even parsed -- never the project reply.
    assert texts[1] == NOT_AUTHORIZED_REPLY
    assert "agents as of" in texts[2]
    assert "no active development/harness cells" in texts[2]


def test_notifications_phase_refuses_every_command_and_confirmation(
    database, clock
) -> None:
    gateway, executor, _ = make_gateway(database, clock)
    prepared = gateway.handle(envelope("pause demo", message_id="m1"))
    phrase = extract_phrase(prepared.text)
    # The same seat, now in the notifications-first phase.
    gated = PhotonGateway(
        gateway._confirmations,
        gateway._policy,
        PhotonCommandParser(),
        lambda: "queue: 0",
        EventStore(database),
        clock.now,
        database,
        commands_enabled=False,
    )

    for text in ("status", "pause demo", phrase, "shell"):
        reply = gated.handle(envelope(text, message_id=f"g-{text}"))
        assert reply.code == COMMANDS_DISABLED
        assert reply.text == COMMANDS_DISABLED_REPLY
    assert executor.calls == []
    assert gated.handle(envelope("status", sender="+15550000000")).text == (
        NOT_AUTHORIZED_REPLY
    )
    types = [e.event_type for e in EventStore(database).list_after(0)]
    assert types.count("remote_command_executed") == 0


def test_notification_carries_only_the_sanitized_status_view(database, clock) -> None:
    status = "projects: 1\n- demo: registered\nqueue: 0"
    gateway, _, _ = make_gateway(database, clock, status_text=lambda: status)

    notification = gateway.notification()

    assert notification.code == "notification"
    assert notification.text == status
    assert len(notification.text) <= REPLY_MAX_LENGTH
    types = [e.event_type for e in EventStore(database).list_after(0)]
    assert "photon_notification_rendered" in types
    assert "photon_message_handled" not in types


def test_notification_is_screened_and_bounded_like_a_reply(database, clock) -> None:
    term = sorted(FORBIDDEN_VALUE_TERMS)[0]
    gateway, _, _ = make_gateway(database, clock, status_text=lambda: f"{term}: x")
    assert gateway.notification().code == "redaction_failure"

    long_status = "\n".join(f"- p{index}: registered" for index in range(100))
    gateway, _, _ = make_gateway(database, clock, status_text=lambda: long_status)
    bounded = gateway.notification()
    assert len(bounded.text) <= REPLY_MAX_LENGTH
    assert bounded.text.endswith(CONSOLE_POINTER)


def test_cli_photon_gateway_is_notifications_first_by_default() -> None:
    from hermes_orchestrator.cli import _parser

    default = _parser().parse_args(
        ["--repo-root", "/r", "--state-dir", "/s", "photon-gateway"]
    )
    enabled = _parser().parse_args(
        [
            "--repo-root",
            "/r",
            "--state-dir",
            "/s",
            "photon-gateway",
            "--enable-commands",
        ]
    )
    assert default.enable_commands is False
    assert enabled.enable_commands is True
    assert json.dumps(vars(default), default=str)  # parseable namespace
