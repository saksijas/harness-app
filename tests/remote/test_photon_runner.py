"""Photon transport, wiring, and CLI runner tests (INFRA-178, packet P2).

``PhotonGateway`` itself is proven over the real ``ConfirmationService`` in
``tests/remote/test_photon.py``. This module covers the layer built on top
of it: ``JsonLinesTransport`` (the one wire adapter today), ``build_photon_
dependencies`` (which must reuse ``build_console_dependencies`` rather than
duplicate any wiring), ``run_photon_gateway`` (the startup-refusal and
per-envelope loop), and the ``photon-gateway`` CLI command. Everything here
runs against a temp sqlite database and an in-memory ``FakeKeychain`` — no
real process, socket, or Keychain.
"""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator import cli as cli_module
from hermes_orchestrator.config import PolicyConfig, ProjectConfig, Settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_pauses import ProjectPauses
from hermes_orchestrator.remote import serve as serve_module
from hermes_orchestrator.remote.photon import (
    NOT_AUTHORIZED_REPLY,
    OPERATOR_NUMBER_ACCOUNT,
    PHOTON_SERVICE,
    SENDER_SIGNING_ACCOUNT,
    PhotonEnvelope,
    PhotonReply,
    PhotonStartupRefused,
)
from hermes_orchestrator.remote.photon_sidecar import (
    PROJECT_ID_ACCOUNT,
    PROJECT_SECRET_ACCOUNT,
)
from hermes_orchestrator.remote.photon_transport import (
    INVALID_ENVELOPE_CODE,
    JsonLinesTransport,
)
from hermes_orchestrator.remote.serve import (
    build_photon_dependencies,
    run_photon_gateway,
)
from tests.remote.test_auth import FakeKeychain
from tests.remote.test_photon import extract_phrase
from tests.test_cli import base_arguments, invoke

OPERATOR_NUMBER = "+1 555-123-4567"
SIGNING_SECRET = "photon-sender-signing-secret"
GITHUB_REPOS = {"demo": "owner/demo"}
# The test-only stdio transport: selecting it requires acknowledging that
# every authorization fact on stdin is caller-asserted.
JSONL_TEST_TRANSPORT = (
    "photon-gateway",
    "--transport",
    "jsonl-test",
    "--accept-unauthenticated-test-input",
)


@pytest.fixture
def database(tmp_path: Path):
    opened = Database.open(tmp_path / "state.db")
    yield opened
    opened.close()


@pytest.fixture
def playbook_path(tmp_path: Path) -> Path:
    return tmp_path / "playbooks.yaml"


@pytest.fixture
def keychain() -> FakeKeychain:
    fake = FakeKeychain()
    fake.create(PHOTON_SERVICE, OPERATOR_NUMBER_ACCOUNT, OPERATOR_NUMBER)
    fake.create(PHOTON_SERVICE, SENDER_SIGNING_ACCOUNT, SIGNING_SECRET)
    return fake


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


class FakeTransport:
    """A fixed batch of envelopes in; every reply recorded, in order."""

    def __init__(self, envelopes: list[PhotonEnvelope]) -> None:
        self._envelopes = list(envelopes)
        self.receive_started = False
        self.sent: list[tuple[str, PhotonReply]] = []

    def receive(self):
        self.receive_started = True
        yield from self._envelopes

    def send(self, message_id: str, reply: PhotonReply) -> None:
        self.sent.append((message_id, reply))


# --- run_photon_gateway: startup refusal -------------------------------------


def test_telemetry_enabled_refuses_before_reading_any_envelope(
    database: Database, keychain: FakeKeychain, playbook_path: Path
) -> None:
    dependencies = build_photon_dependencies(
        database=database,
        github_repos=GITHUB_REPOS,
        playbook_path=playbook_path,
        secret_store=keychain,
        commands_enabled=True,
    )
    transport = FakeTransport([envelope("status")])

    with pytest.raises(PhotonStartupRefused):
        run_photon_gateway(dependencies, transport, telemetry_enabled=True)

    assert transport.receive_started is False
    assert transport.sent == []


def test_missing_allowlist_account_refuses_before_reading_any_envelope(
    database: Database, playbook_path: Path
) -> None:
    dependencies = build_photon_dependencies(
        database=database,
        github_repos=GITHUB_REPOS,
        playbook_path=playbook_path,
        secret_store=FakeKeychain(),
        commands_enabled=True,
    )
    transport = FakeTransport([envelope("status")])

    with pytest.raises(PhotonStartupRefused):
        run_photon_gateway(dependencies, transport, telemetry_enabled=False)

    assert transport.receive_started is False
    assert transport.sent == []


# --- run_photon_gateway: envelope handling -----------------------------------


def test_group_envelope_is_not_authorized_and_prepares_nothing(
    database: Database, keychain: FakeKeychain, playbook_path: Path
) -> None:
    dependencies = build_photon_dependencies(
        database=database,
        github_repos=GITHUB_REPOS,
        playbook_path=playbook_path,
        secret_store=keychain,
        commands_enabled=True,
    )
    transport = FakeTransport(
        [envelope("pause demo", is_group=True, message_id="msg-1")]
    )

    run_photon_gateway(dependencies, transport, telemetry_enabled=False)

    assert transport.sent == [
        ("msg-1", PhotonReply(text=NOT_AUTHORIZED_REPLY, code="groups_not_allowed"))
    ]
    event_types = [event.event_type for event in EventStore(database).list_after(0)]
    assert "remote_command_prepared" not in event_types


def test_full_round_trip_prepares_confirms_and_never_reexecutes(
    database: Database, keychain: FakeKeychain, playbook_path: Path
) -> None:
    dependencies = build_photon_dependencies(
        database=database,
        github_repos=GITHUB_REPOS,
        playbook_path=playbook_path,
        secret_store=keychain,
        commands_enabled=True,
    )

    prepare_transport = FakeTransport([envelope("pause demo", message_id="msg-1")])
    run_photon_gateway(dependencies, prepare_transport, telemetry_enabled=False)
    assert len(prepare_transport.sent) == 1
    _, prepared_reply = prepare_transport.sent[0]
    assert prepared_reply.code == "confirmation_required"
    phrase = extract_phrase(prepared_reply.text)

    confirm_transport = FakeTransport([envelope(phrase, message_id="msg-2")])
    run_photon_gateway(dependencies, confirm_transport, telemetry_enabled=False)
    _, confirmed_reply = confirm_transport.sent[0]
    assert confirmed_reply.code == "accepted"

    events = EventStore(database).list_after(0)
    executed = [
        event for event in events if event.event_type == "remote_command_executed"
    ]
    assert len(executed) == 1
    pauses = ProjectPauses(database, events=EventStore(database))
    assert pauses.is_paused("demo") is True

    # The same message id redelivered returns the stored result rather
    # than re-executing the pause.
    redelivered_transport = FakeTransport([envelope(phrase, message_id="msg-2")])
    run_photon_gateway(dependencies, redelivered_transport, telemetry_enabled=False)
    _, redelivered_reply = redelivered_transport.sent[0]
    assert redelivered_reply.code == "accepted"
    assert redelivered_reply.text == confirmed_reply.text
    still_executed = [
        event
        for event in EventStore(database).list_after(0)
        if event.event_type == "remote_command_executed"
    ]
    assert len(still_executed) == 1

    # A brand new message id carrying the already-confirmed phrase is a
    # replay of a settled confirmation, not a fresh one.
    replay_transport = FakeTransport([envelope(phrase, message_id="msg-3")])
    run_photon_gateway(dependencies, replay_transport, telemetry_enabled=False)
    _, replayed_reply = replay_transport.sent[0]
    assert replayed_reply.code == "confirmation_replayed"


# --- INFRA-250: project-scoped status and paged detail, wired in production --


def _settings_with_pr2(tmp_path: Path) -> Settings:
    project = ProjectConfig(
        linear_team="infrastructure",
        repo_path=tmp_path / "repo",
        integration_branch="main",
        github_repo="owner/pr2",
    )
    return Settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={"pr2": project},
        policy=PolicyConfig(),
    )


def test_status_project_and_detail_are_wired_when_settings_is_given(
    database: Database, keychain: FakeKeychain, playbook_path: Path, tmp_path: Path
) -> None:
    dependencies = build_photon_dependencies(
        database=database,
        github_repos=GITHUB_REPOS,
        playbook_path=playbook_path,
        secret_store=keychain,
        commands_enabled=True,
        settings=_settings_with_pr2(tmp_path),
    )
    transport = FakeTransport(
        [
            envelope("Status pr2", message_id="msg-1"),
            envelope("detail pr2 agents 1", message_id="msg-2"),
        ]
    )

    run_photon_gateway(dependencies, transport, telemetry_enabled=False)

    (_, status_reply), (_, detail_reply) = transport.sent
    assert status_reply.code == "status_project"
    assert "pr2 as of" in status_reply.text
    assert "agents:" in status_reply.text
    assert detail_reply.code == "detail"
    assert "agents as of" in detail_reply.text
    assert "no active development/harness cells" in detail_reply.text


def test_status_project_without_settings_stays_not_wired(
    database: Database, keychain: FakeKeychain, playbook_path: Path
) -> None:
    dependencies = build_photon_dependencies(
        database=database,
        github_repos=GITHUB_REPOS,
        playbook_path=playbook_path,
        secret_store=keychain,
        commands_enabled=True,
    )
    transport = FakeTransport([envelope("status demo agents", message_id="msg-1")])

    run_photon_gateway(dependencies, transport, telemetry_enabled=False)

    _, reply = transport.sent[0]
    assert reply.code == "not_wired"


def test_orchestrator_instruction_without_settings_stays_not_wired(
    database: Database, keychain: FakeKeychain, playbook_path: Path
) -> None:
    dependencies = build_photon_dependencies(
        database=database,
        github_repos=GITHUB_REPOS,
        playbook_path=playbook_path,
        secret_store=keychain,
        commands_enabled=True,
    )
    transport = FakeTransport(
        [envelope("orchestrator demo do the thing", message_id="msg-1")]
    )

    run_photon_gateway(dependencies, transport, telemetry_enabled=False)

    _, reply = transport.sent[0]
    assert reply.code == "not_wired"

    control_rows = database.execute(
        "SELECT COUNT(*) AS n FROM control_operations"
    ).fetchone()
    assert control_rows["n"] == 0
    wake_rows = database.execute(
        "SELECT COUNT(*) AS n FROM lead_terminal_wakes"
    ).fetchone()
    assert wake_rows["n"] == 0


def test_status_project_unauthorized_sender_still_refused(
    database: Database, keychain: FakeKeychain, playbook_path: Path, tmp_path: Path
) -> None:
    dependencies = build_photon_dependencies(
        database=database,
        github_repos=GITHUB_REPOS,
        playbook_path=playbook_path,
        secret_store=keychain,
        commands_enabled=True,
        settings=_settings_with_pr2(tmp_path),
    )
    transport = FakeTransport(
        [envelope("Status pr2", sender="+15550000000", message_id="msg-1")]
    )

    run_photon_gateway(dependencies, transport, telemetry_enabled=False)

    _, reply = transport.sent[0]
    assert reply.text == NOT_AUTHORIZED_REPLY


# --- JsonLinesTransport -------------------------------------------------------


def test_json_lines_transport_parses_a_valid_envelope() -> None:
    line = json.dumps(
        {
            "message_id": "msg-1",
            "sender": "+15551234567",
            "is_group": False,
            "telemetry_enabled": False,
            "text": "status",
            "received_at": "2026-08-28T12:00:00+00:00",
        }
    )
    output = io.StringIO()
    transport = JsonLinesTransport(io.StringIO(line + "\n"), output)

    envelopes = list(transport.receive())

    assert len(envelopes) == 1
    parsed = envelopes[0]
    assert parsed.message_id == "msg-1"
    assert parsed.sender == "+15551234567"
    assert parsed.is_group is False
    assert parsed.telemetry_enabled is False
    assert parsed.text == "status"
    assert parsed.received_at == datetime(2026, 8, 28, 12, 0, 0, tzinfo=UTC)
    assert output.getvalue() == ""


def test_json_lines_transport_reports_invalid_lines_without_echoing_input() -> None:
    lines = [
        "not json at all",
        json.dumps(
            {
                # missing message_id
                "sender": "+15550000000-secret-marker",
                "is_group": False,
                "telemetry_enabled": False,
                "text": "status",
                "received_at": "2026-08-28T12:00:00+00:00",
            }
        ),
        json.dumps(
            {
                "message_id": "msg-2",
                "sender": "+15550000000",
                "is_group": "false",  # a string, not a JSON boolean
                "telemetry_enabled": False,
                "text": "status",
                "received_at": "2026-08-28T12:00:00+00:00",
            }
        ),
        json.dumps(
            {
                "message_id": "msg-3",
                "sender": "+15550000000",
                "is_group": False,
                "telemetry_enabled": False,
                "text": "status",
                "received_at": "not-a-timestamp",
            }
        ),
    ]
    output = io.StringIO()
    transport = JsonLinesTransport(io.StringIO("\n".join(lines) + "\n"), output)

    envelopes = list(transport.receive())

    assert envelopes == []
    written = [json.loads(row) for row in output.getvalue().splitlines()]
    assert written == [{"message_id": None, "code": INVALID_ENVELOPE_CODE}] * 4
    rendered = output.getvalue()
    assert "not json at all" not in rendered
    assert "secret-marker" not in rendered
    assert "msg-2" not in rendered
    assert "msg-3" not in rendered


def test_json_lines_transport_send_never_writes_the_sender_field() -> None:
    output = io.StringIO()
    transport = JsonLinesTransport(io.StringIO(""), output)

    transport.send("msg-1", PhotonReply(text="all clear", code="status"))

    payload = json.loads(output.getvalue())
    assert payload == {"message_id": "msg-1", "code": "status", "text": "all clear"}
    assert "sender" not in payload


# --- CLI: photon-gateway -------------------------------------------------------


def _seeded_keychain() -> FakeKeychain:
    fake = FakeKeychain()
    fake.create(PHOTON_SERVICE, OPERATOR_NUMBER_ACCOUNT, OPERATOR_NUMBER)
    fake.create(PHOTON_SERVICE, SENDER_SIGNING_ACCOUNT, SIGNING_SECRET)
    return fake


def test_cli_photon_gateway_with_telemetry_enabled_exits_one_before_stdin(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _seeded_keychain()
    monkeypatch.setattr(serve_module, "Keychain", lambda: fake)
    # A stream that raises if ever iterated proves the refusal happens
    # before a single line of stdin is read.
    monkeypatch.setattr("sys.stdin", _ExplodingStdin())

    result = invoke(
        [
            *base_arguments(configured_repo),
            "photon-gateway",
            "--transport",
            "jsonl-test",
            "--accept-unauthenticated-test-input",
            "--telemetry-enabled",
        ]
    )

    assert result.exit_code == 1
    assert "refuses" in result.stderr.lower()


def test_cli_photon_gateway_jsonl_with_empty_stdin_exits_zero(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _seeded_keychain()
    monkeypatch.setattr(serve_module, "Keychain", lambda: fake)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    result = invoke([*base_arguments(configured_repo), *JSONL_TEST_TRANSPORT])

    assert result.exit_code == 0


def test_cli_photon_gateway_refuses_when_allowlist_unconfigured(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(serve_module, "Keychain", lambda: FakeKeychain())
    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    result = invoke([*base_arguments(configured_repo), *JSONL_TEST_TRANSPORT])

    assert result.exit_code == 1
    assert "refuses" in result.stderr.lower()


class _ExplodingStdin(io.StringIO):
    """Proves a refusal happens before any input is read."""

    def __iter__(self):  # pragma: no cover - only runs on a test failure
        raise AssertionError("stdin must not be read before startup is confirmed")

    def readline(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("stdin must not be read before startup is confirmed")


def test_cli_photon_gateway_jsonl_test_announces_itself_on_stderr(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _seeded_keychain()
    monkeypatch.setattr(serve_module, "Keychain", lambda: fake)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    result = invoke([*base_arguments(configured_repo), *JSONL_TEST_TRANSPORT])

    assert result.exit_code == 0
    assert "TEST-ONLY" in result.stderr
    assert "unauthenticated" in result.stderr


def test_cli_photon_gateway_jsonl_test_without_acknowledgement_refuses(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _seeded_keychain()
    monkeypatch.setattr(serve_module, "Keychain", lambda: fake)
    monkeypatch.setattr("sys.stdin", _ExplodingStdin())

    result = invoke(
        [
            *base_arguments(configured_repo),
            "photon-gateway",
            "--transport",
            "jsonl-test",
        ]
    )

    assert result.exit_code == 1
    assert "refuses" in result.stderr.lower()
    assert "test-only" in result.stderr.lower()


def test_cli_photon_gateway_rejects_the_retired_plain_jsonl_choice(
    configured_repo: tuple[Path, Path],
) -> None:
    result = invoke(
        [*base_arguments(configured_repo), "photon-gateway", "--transport", "jsonl"]
    )

    assert result.exit_code == 2


# --- CLI: the production sidecar transport refuses before spawning -----------


class _NeverSpawn:
    """Stands in for SidecarProcess: constructing it means a refusal was skipped."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("the sidecar must never be spawned on a refused startup")


def _hermes_home(tmp_path: Path, *env_lines: str) -> Path:
    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / ".env").write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    return home



def _activate_this_process(
    configured_repo: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seed an activation matching this process's exact runtime identity.

    Sol correction 17db1dc8 packet 1: the production sidecar path now fails
    closed with no active immutable runtime, so every production-path
    refusal test must first be an activated runtime to reach the
    telemetry/credential/sidecar checks it exercises.
    """

    import sys

    from hermes_orchestrator.activation import RuntimeActivator
    from hermes_orchestrator.db import Database
    from hermes_orchestrator.events import EventStore
    from tests.test_activation import build_checkout

    _repo_root, state_dir = configured_repo
    database = Database.open(state_dir / "state.db")
    try:
        checkout = build_checkout(
            tmp_path / "active-runtime", schema=database.schema_version()
        )
        activator = RuntimeActivator(database, events=EventStore(database))
        activator.activate(
            checkout_root=checkout, binary_path=Path(sys.argv[0]).resolve()
        )
    finally:
        database.close()
    monkeypatch.setattr(cli_module, "_code_checkout_root", lambda: checkout)

def _sidecar_arguments(configured_repo: tuple[Path, Path], home: Path) -> list[str]:
    return [
        *base_arguments(configured_repo),
        "photon-gateway",
        "--transport",
        "sidecar",
        "--hermes-home",
        str(home),
        "--node-bin",
        str(home / "node"),
    ]


def test_cli_sidecar_transport_is_the_default(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _activate_this_process(configured_repo, tmp_path, monkeypatch)
    monkeypatch.setattr(serve_module, "Keychain", lambda: _seeded_keychain())
    monkeypatch.setattr(cli_module, "SidecarProcess", _NeverSpawn)
    home = _hermes_home(tmp_path, "PHOTON_TELEMETRY=true")

    result = invoke(
        [
            *base_arguments(configured_repo),
            "photon-gateway",
            "--hermes-home",
            str(home),
        ]
    )

    assert result.exit_code == 1
    assert "refuses: telemetry_enabled" in result.stderr


def test_cli_sidecar_refuses_when_host_telemetry_is_on_before_spawning(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _activate_this_process(configured_repo, tmp_path, monkeypatch)
    monkeypatch.setattr(serve_module, "Keychain", lambda: _seeded_keychain())
    monkeypatch.setattr(cli_module, "SidecarProcess", _NeverSpawn)
    home = _hermes_home(tmp_path, "PHOTON_TELEMETRY=on")

    result = invoke(_sidecar_arguments(configured_repo, home))

    assert result.exit_code == 1
    assert "refuses: telemetry_enabled" in result.stderr


def test_cli_sidecar_refuses_when_host_telemetry_is_unprovable(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _activate_this_process(configured_repo, tmp_path, monkeypatch)
    monkeypatch.setattr(serve_module, "Keychain", lambda: _seeded_keychain())
    monkeypatch.setattr(cli_module, "SidecarProcess", _NeverSpawn)
    home = _hermes_home(tmp_path, "PHOTON_PROJECT_ID=irrelevant")

    result = invoke(_sidecar_arguments(configured_repo, home))

    assert result.exit_code == 1
    assert "refuses: telemetry_unprovable" in result.stderr


def test_cli_sidecar_refuses_without_the_project_credential(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _activate_this_process(configured_repo, tmp_path, monkeypatch)
    monkeypatch.setattr(serve_module, "Keychain", lambda: _seeded_keychain())
    monkeypatch.setattr(cli_module, "SidecarProcess", _NeverSpawn)
    home = _hermes_home(tmp_path, "PHOTON_TELEMETRY=false")

    result = invoke(_sidecar_arguments(configured_repo, home))

    assert result.exit_code == 1
    assert "refuses: sidecar_credentials_not_configured" in result.stderr


def test_cli_sidecar_refuses_when_the_sidecar_is_not_installed(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _activate_this_process(configured_repo, tmp_path, monkeypatch)
    fake = _seeded_keychain()
    fake.create(PHOTON_SERVICE, PROJECT_ID_ACCOUNT, "proj")
    fake.create(PHOTON_SERVICE, PROJECT_SECRET_ACCOUNT, "secret")
    monkeypatch.setattr(serve_module, "Keychain", lambda: fake)
    monkeypatch.setattr(cli_module, "SidecarProcess", _NeverSpawn)
    home = _hermes_home(tmp_path, "PHOTON_TELEMETRY=false")
    (home / "node").write_text("")

    result = invoke(_sidecar_arguments(configured_repo, home))

    assert result.exit_code == 1
    assert "refuses: sidecar_not_installed" in result.stderr


def test_cli_sidecar_refuses_the_declared_telemetry_flag_before_spawning(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _activate_this_process(configured_repo, tmp_path, monkeypatch)
    monkeypatch.setattr(serve_module, "Keychain", lambda: _seeded_keychain())
    monkeypatch.setattr(cli_module, "SidecarProcess", _NeverSpawn)
    home = _hermes_home(tmp_path, "PHOTON_TELEMETRY=false")

    result = invoke([*_sidecar_arguments(configured_repo, home), "--telemetry-enabled"])

    assert result.exit_code == 1
    assert "refuses: telemetry_enabled" in result.stderr
