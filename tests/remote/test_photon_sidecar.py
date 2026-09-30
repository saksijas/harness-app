"""The production Photon adapter over a fake Hermes Photon sidecar (INFRA-178).

The sidecar's loopback protocol is stood up in-process here: a threaded HTTP
server that enforces the shared token, answers ``/healthz``, streams
scripted NDJSON events on ``/inbound`` and records every ``/send``. The
gateway under test is the REAL one -- ``build_photon_dependencies`` over a
temp sqlite database and an in-memory Keychain -- so these tests prove the
adapter-to-confirmation path end to end, not a stub of it.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import sys
import textwrap
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_pauses import ProjectPauses
from hermes_orchestrator.remote.photon import (
    NOT_AUTHORIZED_REPLY,
    OPERATOR_NUMBER_ACCOUNT,
    PHOTON_SERVICE,
    REPLY_MAX_LENGTH,
    SENDER_SIGNING_ACCOUNT,
    PhotonReply,
    PhotonStartupRefused,
)
from hermes_orchestrator.remote.photon_sidecar import (
    CONTENT_TYPE_ALLOWLIST,
    DIRECTION_ALLOWLIST,
    PROJECT_ID_ACCOUNT,
    PROJECT_SECRET_ACCOUNT,
    REASON_ALLOWLIST,
    SENDER_SOURCE_ALLOWLIST,
    SPACE_TYPE_ALLOWLIST,
    TELEMETRY_KEY,
    TOKEN_HEADER,
    PhotonSidecarTransport,
    SidecarCredentials,
    SidecarLaunchPlan,
    SidecarProcess,
    TelemetryProof,
    default_sidecar_dir,
    prove_host_telemetry_off,
    read_sidecar_credentials,
)
from hermes_orchestrator.remote.serve import (
    build_photon_dependencies,
    run_photon_gateway,
)
from hermes_orchestrator.remote.views import FORBIDDEN_VALUE_TERMS
from tests.remote.test_auth import FakeKeychain
from tests.remote.test_photon import extract_phrase

OPERATOR_NUMBER = "+15551234567"
OTHER_NUMBER = "+15559876543"
SIGNING_SECRET = "photon-sender-signing-secret"
TOKEN = "sidecar-shared-token"
GITHUB_REPOS = {"demo": "owner/demo"}
OPERATOR_DM = "any;-;+15551234567"
OTHER_DM = "any;-;+15559876543"
GROUP_SPACE = "group-chat-42"
TELEMETRY_OFF = TelemetryProof(enabled=False, source="test")


# --- the fake sidecar ----------------------------------------------------------


class FakeSidecar:
    """Hermes' Photon sidecar loopback protocol, scripted.

    ``batches`` are served one per ``GET /inbound`` request, each a callable
    evaluated at request time so a later batch can depend on replies the
    gateway already sent (the confirmation phrase). The stream closes after
    each batch; ``keep_running`` stays true until every batch is served.
    """

    def __init__(self, batches: list[Callable[[], list[str]]]) -> None:
        self._batches = list(batches)
        self.sent: list[dict[str, object]] = []
        self.inbound_requests = 0
        self.healthz_requests = 0
        self.unauthorized_requests = 0
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:  # silence
                pass

            def _authorized(self) -> bool:
                if self.headers.get(TOKEN_HEADER) == TOKEN:
                    return True
                fake.unauthorized_requests += 1
                self.send_response(401)
                self.end_headers()
                return False

            def do_GET(self) -> None:
                if not self._authorized():
                    return
                if self.path != "/inbound":
                    self.send_response(404)
                    self.end_headers()
                    return
                index = fake.inbound_requests
                fake.inbound_requests += 1
                lines = fake._batches[index]() if index < len(fake._batches) else []
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                for line in lines:
                    self.wfile.write(line.encode() + b"\n")
                    self.wfile.flush()

            def do_POST(self) -> None:
                if not self._authorized():
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                if self.path == "/healthz":
                    fake.healthz_requests += 1
                    self._json(200, {"ok": True, "stream": {}})
                    return
                if self.path == "/send":
                    fake.sent.append(json.loads(body))
                    self._json(200, {"ok": True, "messageId": f"out-{len(fake.sent)}"})
                    return
                self.send_response(404)
                self.end_headers()

            def _json(self, status: int, payload: dict[str, object]) -> None:
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def keep_running(self) -> bool:
        return self.inbound_requests < len(self._batches)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def sent_texts(self) -> list[str]:
        return [str(item["text"]) for item in self.sent]


def event(
    text: str,
    *,
    message_id: str,
    sender: str = OPERATOR_NUMBER,
    space_id: str = OPERATOR_DM,
    space_type: str = "dm",
    phone: str | None = OPERATOR_NUMBER,
    content: dict[str, object] | None = None,
    extra: dict[str, object] | None = None,
) -> str:
    payload: dict[str, object] = {
        "messageId": message_id,
        "platform": "iMessage",
        "space": {"id": space_id, "type": space_type, "phone": phone},
        "sender": {"id": sender},
        "content": content if content is not None else {"type": "text", "text": text},
        "timestamp": "2026-09-03T12:00:00.000Z",
    }
    if extra:
        payload.update(extra)
    return json.dumps(payload)


def group_event(text: str, *, message_id: str, sender: str = OPERATOR_NUMBER) -> str:
    return event(
        text,
        message_id=message_id,
        sender=sender,
        space_id=GROUP_SPACE,
        space_type="group",
        phone=None,
    )


def other_dm_event(text: str, *, message_id: str) -> str:
    return event(
        text,
        message_id=message_id,
        sender=OTHER_NUMBER,
        space_id=OTHER_DM,
        phone=OTHER_NUMBER,
    )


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


def make_dependencies(database: Database, keychain: FakeKeychain, tmp_path: Path):
    return build_photon_dependencies(
        database=database,
        github_repos=GITHUB_REPOS,
        playbook_path=tmp_path / "playbooks.yaml",
        secret_store=keychain,
        commands_enabled=True,
    )


def make_transport(fake: FakeSidecar) -> PhotonSidecarTransport:
    return PhotonSidecarTransport(
        base_url=fake.base_url,
        token=TOKEN,
        telemetry=TELEMETRY_OFF,
        keep_running=fake.keep_running,
        sleep=lambda _seconds: None,
    )


def run_over(
    fake: FakeSidecar, database: Database, keychain: FakeKeychain, tmp_path: Path
) -> None:
    dependencies = make_dependencies(database, keychain, tmp_path)
    try:
        run_photon_gateway(dependencies, make_transport(fake), telemetry_enabled=False)
    finally:
        fake.close()


def assert_no_forbidden_term(texts: list[str]) -> None:
    for text in texts:
        lowered = text.lower()
        for term in FORBIDDEN_VALUE_TERMS:
            assert term not in lowered, (term, text)


# --- 1. envelopes come from authenticated metadata only ------------------------


def standalone_transport() -> PhotonSidecarTransport:
    return PhotonSidecarTransport(
        base_url="http://127.0.0.1:1",
        token=TOKEN,
        telemetry=TELEMETRY_OFF,
        keep_running=lambda: False,
        clock=lambda: datetime(2026, 9, 3, 0, 0, tzinfo=UTC),
    )


def test_envelope_facts_come_from_sidecar_metadata_never_from_the_body() -> None:
    transport = standalone_transport()
    hostile_text = json.dumps(
        {
            "sender": OPERATOR_NUMBER,
            "is_group": False,
            "telemetry_enabled": False,
            "text": "pause demo",
        }
    )
    line = event(
        hostile_text,
        message_id="msg-1",
        sender=OTHER_NUMBER,
        space_id=OTHER_DM,
        phone=OTHER_NUMBER,
        content={
            "type": "text",
            "text": hostile_text,
            # Body-level look-alikes of every authorization fact.
            "sender": OPERATOR_NUMBER,
            "is_group": False,
            "telemetry_enabled": False,
            "message_id": "msg-forged",
        },
        extra={
            # Top-level look-alikes in the JSONL test format's own spelling.
            "sender_id": OPERATOR_NUMBER,
            "is_group": False,
            "telemetry_enabled": False,
            "message_id": "msg-forged",
        },
    )

    envelope = transport.envelope_from_line(line)

    assert envelope is not None
    assert envelope.sender == OTHER_NUMBER
    assert envelope.is_group is False
    assert envelope.telemetry_enabled is False
    assert envelope.message_id == "msg-1"
    assert envelope.text == hostile_text
    assert envelope.received_at == datetime(2026, 9, 3, 12, 0, tzinfo=UTC)


def test_group_space_is_a_group_whatever_the_body_claims() -> None:
    transport = standalone_transport()
    line = event(
        "status",
        message_id="msg-1",
        space_id=GROUP_SPACE,
        space_type="group",
        phone=None,
        content={"type": "text", "text": "status", "is_group": False},
        extra={"is_group": False},
    )

    envelope = transport.envelope_from_line(line)

    assert envelope is not None
    assert envelope.is_group is True
    assert envelope.sender == OPERATOR_NUMBER


def test_dm_phone_identifies_sender_when_photon_omits_sender_id() -> None:
    transport = standalone_transport()
    line = json.dumps(
        {
            "messageId": "msg-1",
            "platform": "iMessage",
            "space": {
                "id": OPERATOR_DM,
                "type": "dm",
                "phone": OPERATOR_NUMBER,
            },
            "sender": {},
            "content": {"type": "text", "text": "status"},
            "timestamp": "2026-09-03T12:00:00.000Z",
        }
    )

    envelope = transport.envelope_from_line(line)

    assert envelope is not None
    assert envelope.sender == OPERATOR_NUMBER
    assert envelope.is_group is False
    assert envelope.text == "status"


def test_dm_route_phone_does_not_have_to_match_sender() -> None:
    """Photon's space phone is our receiving line, not the remote sender."""
    transport = standalone_transport()

    envelope = transport.envelope_from_line(
        event("status", message_id="msg-1", phone=OTHER_NUMBER)
    )

    assert envelope is not None
    assert envelope.sender == OPERATOR_NUMBER
    assert envelope.text == "status"


def test_telemetry_on_envelopes_comes_from_the_startup_proof() -> None:
    transport = PhotonSidecarTransport(
        base_url="http://127.0.0.1:1",
        token=TOKEN,
        telemetry=TelemetryProof(enabled=True, source="test"),
        keep_running=lambda: False,
    )

    envelope = transport.envelope_from_line(
        event("status", message_id="msg-1", extra={"telemetry_enabled": False})
    )

    assert envelope is not None
    assert envelope.telemetry_enabled is True


@pytest.mark.parametrize(
    "line",
    [
        pytest.param("not json", id="not-json"),
        pytest.param(json.dumps(["list"]), id="not-an-object"),
        pytest.param(event("status", message_id="", extra={}), id="empty-message-id"),
        pytest.param(
            json.dumps(
                {
                    "space": {"id": OPERATOR_DM, "type": "dm"},
                    "sender": {"id": OPERATOR_NUMBER},
                    "content": {"type": "text", "text": "status"},
                }
            ),
            id="missing-message-id",
        ),
        pytest.param(
            event("status", message_id="msg-1", sender="operator@example.com"),
            id="sender-not-e164",
        ),
        pytest.param(
            event("status", message_id="msg-1", sender="15551234567"),
            id="sender-without-plus",
        ),
        pytest.param(
            json.dumps(
                {
                    "messageId": "msg-1",
                    "space": {"id": OPERATOR_DM, "type": "dm"},
                    "sender": {},
                    "content": {"type": "text", "text": "status"},
                }
            ),
            id="sender-id-missing",
        ),
        pytest.param(
            json.dumps(
                {
                    "messageId": "msg-1",
                    "space": {"id": "", "type": "dm"},
                    "sender": {"id": OPERATOR_NUMBER},
                    "content": {"type": "text", "text": "status"},
                }
            ),
            id="empty-space-id",
        ),
        pytest.param(
            json.dumps(
                {
                    "messageId": "msg-1",
                    "space": {"id": OPERATOR_DM},
                    "sender": {"id": OPERATOR_NUMBER},
                    "content": {"type": "text", "text": "status"},
                }
            ),
            id="space-type-missing",
        ),
    ],
)
def test_malformed_or_inconsistent_metadata_yields_no_envelope(line: str) -> None:
    assert standalone_transport().envelope_from_line(line) is None


def test_duplicate_message_ids_are_delivered_once() -> None:
    transport = standalone_transport()
    line = event("status", message_id="msg-1")

    assert transport.envelope_from_line(line) is not None
    assert transport.envelope_from_line(line) is None


def test_non_text_content_carries_empty_command_text() -> None:
    transport = standalone_transport()

    envelope = transport.envelope_from_line(
        event(
            "",
            message_id="msg-1",
            content={"type": "attachment", "name": "pause demo", "mimeType": "x"},
        )
    )

    assert envelope is not None
    assert envelope.text == ""


# --- 2. unknown sender and group: neutral reply, nothing parsed ---------------


def test_unknown_sender_and_group_get_only_the_neutral_reply(
    database: Database, keychain: FakeKeychain, tmp_path: Path
) -> None:
    fake = FakeSidecar(
        [
            lambda: [
                other_dm_event("pause demo", message_id="msg-1"),
                group_event("pause demo", message_id="msg-2"),
                group_event("status", message_id="msg-3", sender=OTHER_NUMBER),
            ]
        ]
    )

    run_over(fake, database, keychain, tmp_path)

    assert fake.unauthorized_requests == 0
    assert [(item["spaceId"], item["text"]) for item in fake.sent] == [
        (OTHER_DM, NOT_AUTHORIZED_REPLY),
        (GROUP_SPACE, NOT_AUTHORIZED_REPLY),
        (GROUP_SPACE, NOT_AUTHORIZED_REPLY),
    ]
    events = EventStore(database).list_after(0)
    types = [item.event_type for item in events]
    assert "remote_command_prepared" not in types
    assert "remote_command_executed" not in types
    refused = [
        item.payload["reason"]
        for item in events
        if item.event_type == "photon_message_refused"
    ]
    assert refused == ["sender_not_allowed", "groups_not_allowed", "groups_not_allowed"]
    # Nothing about the grammar, the command, or a phrase ever went out.
    for text in fake.sent_texts():
        assert "pause" not in text.lower()
        assert "reply exactly" not in text.lower()
    assert_no_forbidden_term(fake.sent_texts())


# --- 3. telemetry: enabled or unprovable refuses before anything starts -------


def write_env(home: Path, *lines: str) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    (home / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return home


def test_telemetry_proof_accepts_only_an_affirmative_off(tmp_path: Path) -> None:
    home = write_env(
        tmp_path / "home",
        "# comment",
        "PHOTON_PROJECT_ID=should-never-be-read",
        'export PHOTON_TELEMETRY="false"',
    )

    proof = prove_host_telemetry_off(home)

    assert proof.enabled is False
    assert proof.source == str(home / ".env")


@pytest.mark.parametrize(
    ("lines", "reason"),
    [
        pytest.param(["PHOTON_TELEMETRY=true"], "telemetry_enabled", id="true"),
        pytest.param(["PHOTON_TELEMETRY=on"], "telemetry_enabled", id="on"),
        pytest.param(["PHOTON_TELEMETRY=1"], "telemetry_enabled", id="one"),
        pytest.param(
            ["PHOTON_TELEMETRY=false", "PHOTON_TELEMETRY=true"],
            "telemetry_enabled",
            id="later-assignment-turns-it-on",
        ),
        pytest.param(
            ["PHOTON_TELEMETRY=true", "PHOTON_TELEMETRY=false"],
            "telemetry_enabled",
            id="any-true-assignment",
        ),
        pytest.param(["PHOTON_TELEMETRY=maybe"], "telemetry_unprovable", id="junk"),
        pytest.param(["PHOTON_TELEMETRY="], "telemetry_unprovable", id="blank"),
        pytest.param(["OTHER=1"], "telemetry_unprovable", id="no-assignment"),
        pytest.param([], "telemetry_unprovable", id="empty-file"),
    ],
)
def test_telemetry_proof_refuses_enabled_and_unprovable(
    tmp_path: Path, lines: list[str], reason: str
) -> None:
    home = write_env(tmp_path / "home", *lines)

    with pytest.raises(PhotonStartupRefused, match=reason):
        prove_host_telemetry_off(home)


def test_telemetry_proof_refuses_when_the_configuration_is_missing(
    tmp_path: Path,
) -> None:
    with pytest.raises(PhotonStartupRefused, match="telemetry_unprovable"):
        prove_host_telemetry_off(tmp_path / "absent-home")


def test_telemetry_refusal_happens_before_any_sidecar_request(
    database: Database, keychain: FakeKeychain, tmp_path: Path
) -> None:
    fake = FakeSidecar([lambda: [event("status", message_id="msg-1")]])
    dependencies = make_dependencies(database, keychain, tmp_path)
    try:
        with pytest.raises(PhotonStartupRefused):
            run_photon_gateway(
                dependencies, make_transport(fake), telemetry_enabled=True
            )
    finally:
        fake.close()

    assert fake.inbound_requests == 0
    assert fake.sent == []


# --- 4. confirmation binds to the operator's own conversation -----------------


def test_confirmation_binds_to_the_operator_one_to_one_conversation(
    database: Database, keychain: FakeKeychain, tmp_path: Path
) -> None:
    def second_batch() -> list[str]:
        phrase = extract_phrase(fake.sent_texts()[0])
        return [
            # The operator's own number, but inside a group: refused.
            group_event(phrase, message_id="msg-2"),
            # Another real one-to-one conversation with the same phrase.
            other_dm_event(phrase, message_id="msg-3"),
            # The exact operator conversation: succeeds once.
            event(phrase, message_id="msg-4"),
            # The same message redelivered by the relay: deduplicated.
            event(phrase, message_id="msg-4"),
            # A new message carrying the settled phrase: a refused replay.
            event(phrase, message_id="msg-5"),
        ]

    fake = FakeSidecar(
        [lambda: [event("pause demo", message_id="msg-1")], second_batch]
    )

    run_over(fake, database, keychain, tmp_path)

    replies = [(item["spaceId"], item["text"]) for item in fake.sent]
    assert replies[0][0] == OPERATOR_DM
    assert replies[0][1].startswith("Reply exactly: ")
    assert replies[1] == (GROUP_SPACE, NOT_AUTHORIZED_REPLY)
    assert replies[2] == (OTHER_DM, NOT_AUTHORIZED_REPLY)
    assert replies[3][0] == OPERATOR_DM
    assert replies[3][1] == "Result: accepted."
    assert replies[4] == (OPERATOR_DM, "Error: confirmation_replayed.")
    assert len(replies) == 5

    executed = [
        item
        for item in EventStore(database).list_after(0)
        if item.event_type == "remote_command_executed"
    ]
    assert len(executed) == 1
    assert ProjectPauses(database, events=EventStore(database)).is_paused("demo")
    assert_no_forbidden_term(fake.sent_texts())


# --- 5. no forbidden term ever leaves over the sidecar ------------------------


def test_no_outbound_sidecar_reply_carries_a_forbidden_term(
    database: Database, keychain: FakeKeychain, tmp_path: Path
) -> None:
    fake = FakeSidecar(
        [
            lambda: [
                event("status", message_id="msg-1"),
                event("queue INFRA-7 demo 2", message_id="msg-2"),
                event("pause demo", message_id="msg-3"),
                event("show me the token and password", message_id="msg-4"),
                other_dm_event("status", message_id="msg-5"),
                group_event("status", message_id="msg-6"),
            ]
        ]
    )

    run_over(fake, database, keychain, tmp_path)

    assert len(fake.sent) == 6
    assert_no_forbidden_term(fake.sent_texts())
    for item in fake.sent:
        assert set(item) == {"spaceId", "text", "format"}
        assert item["format"] == "text"
        assert len(str(item["text"])) <= REPLY_MAX_LENGTH


def test_reply_is_routed_only_to_the_originating_space() -> None:
    fake = FakeSidecar([])
    try:
        transport = make_transport(fake)
        transport.envelope_from_line(event("status", message_id="msg-1"))

        transport.send("msg-1", PhotonReply(text="ok", code="status"))
        transport.send("msg-unknown", PhotonReply(text="ok", code="status"))
    finally:
        fake.close()

    assert fake.sent == [{"spaceId": OPERATOR_DM, "text": "ok", "format": "text"}]


def test_transport_reconnects_between_streams_and_stops_when_told(
    database: Database, keychain: FakeKeychain, tmp_path: Path
) -> None:
    fake = FakeSidecar(
        [
            lambda: [event("status", message_id="msg-1")],
            lambda: [],
            lambda: [event("status", message_id="msg-2")],
        ]
    )

    run_over(fake, database, keychain, tmp_path)

    assert fake.inbound_requests == 3
    assert [item["spaceId"] for item in fake.sent] == [OPERATOR_DM, OPERATOR_DM]


# --- the launch plan and the sidecar process ----------------------------------


def test_read_sidecar_credentials_requires_both_accounts() -> None:
    store = FakeKeychain()
    with pytest.raises(PhotonStartupRefused, match="sidecar_credentials"):
        read_sidecar_credentials(store)

    store.create(PHOTON_SERVICE, PROJECT_ID_ACCOUNT, "proj-1")
    with pytest.raises(PhotonStartupRefused, match="sidecar_credentials"):
        read_sidecar_credentials(store)

    store.create(PHOTON_SERVICE, PROJECT_SECRET_ACCOUNT, "secret-1")
    assert read_sidecar_credentials(store) == SidecarCredentials("proj-1", "secret-1")


def test_launch_environment_is_built_from_scratch_with_telemetry_pinned_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(TELEMETRY_KEY, "true")
    monkeypatch.setenv("PHOTON_ALLOW_ALL_USERS", "true")
    plan = SidecarLaunchPlan(
        node_bin=tmp_path / "node", sidecar_dir=tmp_path / "sidecar", token="tok"
    )

    environment = plan.environment(SidecarCredentials("proj", "secret"))

    assert environment[TELEMETRY_KEY] == "false"
    assert environment["PHOTON_SIDECAR_BIND"] == "127.0.0.1"
    assert environment["PHOTON_SIDECAR_TOKEN"] == "tok"
    assert environment["PHOTON_SIDECAR_WATCH_STDIN"] == "1"
    assert environment["PHOTON_PROJECT_ID"] == "proj"
    assert environment["PHOTON_PROJECT_SECRET"] == "secret"
    assert "PHOTON_ALLOW_ALL_USERS" not in environment
    assert "HOME" not in environment
    assert set(environment) == {
        "PATH",
        "PHOTON_PROJECT_ID",
        "PHOTON_PROJECT_SECRET",
        "PHOTON_SIDECAR_BIND",
        "PHOTON_SIDECAR_PORT",
        "PHOTON_SIDECAR_TOKEN",
        "PHOTON_SIDECAR_WATCH_STDIN",
        "PHOTON_MAX_INLINE_ATTACHMENT_BYTES",
        TELEMETRY_KEY,
    }


def test_launch_plan_without_a_token_refuses(tmp_path: Path) -> None:
    plan = SidecarLaunchPlan(node_bin=tmp_path / "node", sidecar_dir=tmp_path)
    with pytest.raises(PhotonStartupRefused, match="sidecar_token_missing"):
        plan.environment(SidecarCredentials("proj", "secret"))


def test_launch_plan_verify_requires_node_entrypoint_and_dependencies(
    tmp_path: Path,
) -> None:
    node = tmp_path / "node"
    sidecar = tmp_path / "sidecar"
    plan = SidecarLaunchPlan(node_bin=node, sidecar_dir=sidecar, token="tok")
    with pytest.raises(PhotonStartupRefused, match="node_not_found"):
        plan.verify()
    node.write_text("")
    with pytest.raises(PhotonStartupRefused, match="sidecar_not_installed"):
        plan.verify()
    sidecar.mkdir()
    (sidecar / "index.mjs").write_text("")
    with pytest.raises(PhotonStartupRefused, match="sidecar_dependencies"):
        plan.verify()
    (sidecar / "node_modules").mkdir()
    plan.verify()


def test_default_sidecar_dir_prefers_the_installed_plugin_tree(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugin = home / "hermes-agent" / "plugins" / "platforms" / "photon" / "sidecar"
    assert default_sidecar_dir(home) == home / "photon" / "sidecar"
    (plugin / "node_modules").mkdir(parents=True)
    assert default_sidecar_dir(home) == plugin


FAKE_NODE = textwrap.dedent(
    """\
    import json, os, sys, threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    # Runs from the sidecar dir (cwd), like the real sidecar. Record what the
    # spawner actually handed us, so the test can prove telemetry was pinned.
    with open("env-seen.json", "w") as fh:
        json.dump({k: v for k, v in os.environ.items() if k.startswith("PHOTON_")}, fh)

    if os.environ.get("FAKE_NODE_EXIT_IMMEDIATELY") or len(sys.argv) < 2:
        sys.exit(3)
    port = int(os.environ["PHOTON_SIDECAR_PORT"])
    token = os.environ["PHOTON_SIDECAR_TOKEN"]

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_POST(self):
            if self.headers.get("X-Hermes-Sidecar-Token") != token:
                self.send_response(401); self.end_headers(); return
            body = b'{"ok": true}'
            self.send_response(200 if self.path == "/healthz" else 404)
            self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    # PHOTON_SIDECAR_WATCH_STDIN semantics: exit when stdin reaches EOF.
    sys.stdin.buffer.read()
    server.shutdown()
    sys.exit(0)
    """
)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def fake_node_plan(tmp_path: Path) -> SidecarLaunchPlan:
    node = tmp_path / "node"
    node.write_text(f"#!{sys.executable}\n{FAKE_NODE}")
    node.chmod(node.stat().st_mode | stat.S_IXUSR)
    sidecar = tmp_path / "sidecar"
    (sidecar / "node_modules").mkdir(parents=True)
    (sidecar / "index.mjs").write_text("// stand-in\n")
    return SidecarLaunchPlan(
        node_bin=node,
        sidecar_dir=sidecar,
        port=free_port(),
        token=SidecarLaunchPlan.mint_token(),
    )


def test_sidecar_process_starts_pins_telemetry_off_and_stops_on_stdin_close(
    tmp_path: Path,
) -> None:
    plan = fake_node_plan(tmp_path)
    process = SidecarProcess(plan, SidecarCredentials("proj", "secret"))

    with process as running:
        assert running.alive() is True
        seen = json.loads((plan.sidecar_dir / "env-seen.json").read_text())
        assert seen[TELEMETRY_KEY] == "false"
        assert seen["PHOTON_SIDECAR_TOKEN"] == plan.token
        assert seen["PHOTON_SIDECAR_WATCH_STDIN"] == "1"

    assert process.alive() is False


def test_sidecar_process_that_exits_early_is_refused(tmp_path: Path) -> None:
    plan = fake_node_plan(tmp_path)
    (plan.sidecar_dir / "index.mjs").unlink()
    (plan.sidecar_dir / "index.mjs").write_text("")

    def popen(*args: object, **kwargs: object):
        import subprocess

        env = dict(kwargs["env"])  # type: ignore[arg-type]
        env["FAKE_NODE_EXIT_IMMEDIATELY"] = "1"
        kwargs["env"] = env
        return subprocess.Popen(*args, **kwargs)  # type: ignore[arg-type]

    process = SidecarProcess(plan, SidecarCredentials("proj", "secret"), popen=popen)

    with pytest.raises(PhotonStartupRefused, match="sidecar_exited"):
        process.start()
    assert process.alive() is False


def test_sidecar_process_that_never_becomes_healthy_is_refused(
    tmp_path: Path,
) -> None:
    plan = fake_node_plan(tmp_path)
    # Point the health probe at a port nobody serves while the process runs.
    wrong_port_plan = SidecarLaunchPlan(
        node_bin=plan.node_bin,
        sidecar_dir=plan.sidecar_dir,
        port=plan.port,
        token=plan.token,
    )
    clock = {"now": 0.0}

    def monotonic() -> float:
        clock["now"] += 1.0
        return clock["now"]

    def popen(*args: object, **kwargs: object):
        import subprocess

        env = dict(kwargs["env"])  # type: ignore[arg-type]
        env["PHOTON_SIDECAR_TOKEN"] = "a-different-token"
        kwargs["env"] = env
        return subprocess.Popen(*args, **kwargs)  # type: ignore[arg-type]

    process = SidecarProcess(
        wrong_port_plan,
        SidecarCredentials("proj", "secret"),
        popen=popen,
        sleep=lambda _seconds: None,
        monotonic=monotonic,
    )

    with pytest.raises(PhotonStartupRefused, match="sidecar_not_ready"):
        process.start(ready_timeout=3.0)
    assert process.alive() is False


def test_fake_node_script_is_executable_here() -> None:
    # Guard for the two subprocess tests above: the interpreter used in the
    # shebang must exist, or their failures would be misattributed.
    assert os.access(sys.executable, os.X_OK)


# --- diagnostics: metadata-only, at every drop/connect/deliver/handle seam ----


class RecordingSink:
    """A diagnostics sink that records every ``(kind, facts)`` call.

    ``fail=True`` makes every call raise, to prove a sink failure never
    breaks the loop it observes.
    """

    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self._fail = fail

    def __call__(self, kind: str, facts: Mapping[str, object]) -> None:
        if self._fail:
            raise RuntimeError("diagnostics sink exploded")
        self.calls.append((kind, dict(facts)))


def assert_diagnostic_payload_is_metadata_only(facts: Mapping[str, object]) -> None:
    payload_json = json.dumps(facts, sort_keys=True)
    assert_no_forbidden_term([payload_json])
    for forbidden in (OPERATOR_NUMBER, OPERATOR_DM, OTHER_NUMBER, "status"):
        assert forbidden not in payload_json


_MISSING_MESSAGE_ID_LINE = json.dumps(
    {
        "space": {"id": OPERATOR_DM, "type": "dm"},
        "sender": {"id": OPERATOR_NUMBER},
        "content": {"type": "text", "text": "status"},
    }
)
_SENDER_ID_MISSING_LINE = json.dumps(
    {
        "messageId": "msg-1",
        "space": {"id": OPERATOR_DM, "type": "dm"},
        "sender": {},
        "content": {"type": "text", "text": "status"},
    }
)
_EMPTY_SPACE_ID_LINE = json.dumps(
    {
        "messageId": "msg-1",
        "space": {"id": "", "type": "dm"},
        "sender": {"id": OPERATOR_NUMBER},
        "content": {"type": "text", "text": "status"},
    }
)
_SPACE_TYPE_MISSING_LINE = json.dumps(
    {
        "messageId": "msg-1",
        "space": {"id": OPERATOR_DM},
        "sender": {"id": OPERATOR_NUMBER},
        "content": {"type": "text", "text": "status"},
    }
)

# (primer line or None, line under test, expected reason, id) -- the ids
# mirror test_malformed_or_inconsistent_metadata_yields_no_envelope above,
# plus a duplicate case that needs a primer to seed the dedupe window.
_DROPPED_EVENT_CASES = [
    pytest.param(None, "not json", "not_json", id="not-json"),
    pytest.param(None, json.dumps(["list"]), "not_object", id="not-an-object"),
    pytest.param(
        None,
        event("status", message_id="", extra={}),
        "missing_message_id",
        id="empty-message-id",
    ),
    pytest.param(
        None, _MISSING_MESSAGE_ID_LINE, "missing_message_id", id="missing-message-id"
    ),
    pytest.param(
        None,
        event("status", message_id="msg-1", sender="operator@example.com"),
        "sender_not_e164",
        id="sender-not-e164",
    ),
    pytest.param(
        None,
        event("status", message_id="msg-1", sender="15551234567"),
        "sender_not_e164",
        id="sender-without-plus",
    ),
    pytest.param(
        None, _SENDER_ID_MISSING_LINE, "sender_not_e164", id="sender-id-missing"
    ),
    pytest.param(None, _EMPTY_SPACE_ID_LINE, "missing_space_id", id="empty-space-id"),
    pytest.param(
        None, _SPACE_TYPE_MISSING_LINE, "missing_space_type", id="space-type-missing"
    ),
    pytest.param(
        event("status", message_id="msg-dup"),
        event("status", message_id="msg-dup"),
        "duplicate",
        id="duplicate-message-id",
    ),
]


@pytest.mark.parametrize("primer,line,expected_reason", _DROPPED_EVENT_CASES)
def test_every_dropped_event_emits_one_metadata_only_diagnostic(
    primer: str | None, line: str, expected_reason: str
) -> None:
    sink = RecordingSink()
    transport = PhotonSidecarTransport(
        base_url="http://127.0.0.1:1",
        token=TOKEN,
        telemetry=TELEMETRY_OFF,
        keep_running=lambda: False,
        clock=lambda: datetime(2026, 9, 3, 0, 0, tzinfo=UTC),
        diagnostics=sink,
    )
    if primer is not None:
        assert transport.envelope_from_line(primer) is not None
    sink.calls.clear()

    result = transport.envelope_from_line(line)

    assert result is None
    dropped = [call for call in sink.calls if call[0] == "event_dropped"]
    assert len(dropped) == 1
    _, facts = dropped[0]
    assert facts["reason"] == expected_reason
    assert_diagnostic_payload_is_metadata_only(facts)


def test_blank_keepalive_lines_emit_no_diagnostic() -> None:
    sink = RecordingSink()
    transport = PhotonSidecarTransport(
        base_url="http://127.0.0.1:1",
        token=TOKEN,
        telemetry=TELEMETRY_OFF,
        keep_running=lambda: False,
        diagnostics=sink,
    )

    assert transport.envelope_from_line("") is None
    assert transport.envelope_from_line("   ") is None
    assert transport.envelope_from_line("\t\n") is None

    assert sink.calls == []


def test_delivered_envelope_emits_a_metadata_only_delivery_diagnostic(
    database: Database, keychain: FakeKeychain, tmp_path: Path
) -> None:
    fake = FakeSidecar(
        [
            lambda: [
                event("status", message_id="msg-1"),
                json.dumps(
                    {
                        "messageId": "msg-2",
                        "platform": "iMessage",
                        "space": {
                            "id": OPERATOR_DM,
                            "type": "dm",
                            "phone": OPERATOR_NUMBER,
                        },
                        "sender": {},
                        "content": {"type": "text", "text": "status"},
                        "timestamp": "2026-09-03T12:00:00.000Z",
                    }
                ),
            ]
        ]
    )
    sink = RecordingSink()
    transport = PhotonSidecarTransport(
        base_url=fake.base_url,
        token=TOKEN,
        telemetry=TELEMETRY_OFF,
        keep_running=fake.keep_running,
        sleep=lambda _seconds: None,
        diagnostics=sink,
    )

    dependencies = make_dependencies(database, keychain, tmp_path)
    try:
        run_photon_gateway(dependencies, transport, telemetry_enabled=False)
    finally:
        fake.close()

    kinds = [kind for kind, _ in sink.calls]
    assert kinds[0] == "stream_connected"
    assert kinds[-1] == "stream_ended"
    delivered = [facts for kind, facts in sink.calls if kind == "envelope_delivered"]
    assert len(delivered) == 2
    assert delivered[0] == {
        "content_type": "text",
        "space_type": "dm",
        "sender_source": "sender_id",
        "is_group": False,
    }
    assert delivered[1] == {
        "content_type": "text",
        "space_type": "dm",
        "sender_source": "dm_fallback",
        "is_group": False,
    }
    for _, facts in sink.calls:
        assert_diagnostic_payload_is_metadata_only(facts)


def test_diagnostic_sink_failure_never_breaks_the_stream(
    database: Database, keychain: FakeKeychain, tmp_path: Path
) -> None:
    fake = FakeSidecar(
        [
            lambda: [
                event("status", message_id="msg-1"),
                other_dm_event("pause demo", message_id="msg-2"),
            ]
        ]
    )
    sink = RecordingSink(fail=True)
    transport = PhotonSidecarTransport(
        base_url=fake.base_url,
        token=TOKEN,
        telemetry=TELEMETRY_OFF,
        keep_running=fake.keep_running,
        sleep=lambda _seconds: None,
        diagnostics=sink,
    )

    dependencies = make_dependencies(database, keychain, tmp_path)
    try:
        run_photon_gateway(
            dependencies, transport, telemetry_enabled=False, diagnostics=sink
        )
    finally:
        fake.close()

    # Every envelope was still handled and replied to despite the sink
    # raising on every single call, at every diagnostic seam (transport
    # stream/drop/deliver AND the gateway's own handled diagnostic).
    assert len(fake.sent) == 2
    assert fake.sent[1] == {
        "spaceId": OTHER_DM,
        "text": NOT_AUTHORIZED_REPLY,
        "format": "text",
    }
    assert sink.calls == []


def test_gateway_handled_diagnostic_carries_only_the_static_code(
    database: Database, keychain: FakeKeychain, tmp_path: Path
) -> None:
    fake = FakeSidecar(
        [lambda: [other_dm_event("pause demo", message_id="msg-1")]]
    )
    sink = RecordingSink()
    transport = make_transport(fake)
    dependencies = make_dependencies(database, keychain, tmp_path)
    try:
        run_photon_gateway(
            dependencies, transport, telemetry_enabled=False, diagnostics=sink
        )
    finally:
        fake.close()

    handled = [facts for kind, facts in sink.calls if kind == "gateway_handled"]
    assert handled == [{"code": "sender_not_allowed", "sent": True}]
    for _, facts in sink.calls:
        assert_diagnostic_payload_is_metadata_only(facts)


# --- INFRA-179: every diagnostic string is allowlisted, never verbatim --------


def test_injected_secrets_never_reach_diagnostic_payloads(
    database: Database, keychain: FakeKeychain, tmp_path: Path
) -> None:
    """Every sidecar-controlled name and value in these events is a
    "SECRET"-marked string: a forged top-level field name, a bogus content
    type, a bogus space type, an oversized ``direction`` value, an invalid
    sender/phone, and a secret nested inside ``content``. Whether an event
    is dropped (for a real reason) or delivered, no diagnostic payload may
    ever expose any of it: every string value emitted must come from this
    module's own closed enums, and the useful reason codes must still work.
    """

    long_direction = "SECRET4-" * 30  # far past any sane bound, still just noise

    def secret_event(
        *,
        message_id: str,
        sender: str,
        space_id: str,
        space_type: object,
        phone: object,
    ) -> str:
        payload: dict[str, object] = {
            "messageId": message_id,
            "platform": "iMessage",
            "token-SECRET1": "leaked-value-SECRET9",
            "space": {"id": space_id, "type": space_type, "phone": phone},
            "sender": {"id": sender},
            "content": {
                "type": "SECRET2",
                "text": "SECRET-body-text",
                "nested": {"key-SECRET7": "value-SECRET8"},
            },
            "direction": long_direction,
            "timestamp": "2026-09-03T12:00:00.000Z",
        }
        return json.dumps(payload)

    sender_invalid_line = secret_event(
        message_id="SECRET5-sender",
        sender="+1SECRETNOTANUMBER",
        space_id="space-SECRET-a",
        space_type="dm",
        phone="+1SECRETNOTANUMBER",
    )
    missing_space_type_line = secret_event(
        message_id="SECRET5-space",
        sender=OPERATOR_NUMBER,
        space_id="space-SECRET-b",
        space_type=None,
        phone=OPERATOR_NUMBER,
    )
    delivered_dm_line = secret_event(
        message_id="SECRET5-delivered",
        sender=OPERATOR_NUMBER,
        space_id="space-SECRET-c",
        space_type="dm",
        phone=OPERATOR_NUMBER,
    )
    delivered_group_line = secret_event(
        message_id="SECRET5-group",
        sender=OPERATOR_NUMBER,
        space_id="space-SECRET-d",
        space_type="SECRET3",
        phone=None,
    )

    # 1. Directly through envelope_from_line -- the unit-level surface.
    unit_sink = RecordingSink()
    standalone = PhotonSidecarTransport(
        base_url="http://127.0.0.1:1",
        token=TOKEN,
        telemetry=TELEMETRY_OFF,
        keep_running=lambda: False,
        diagnostics=unit_sink,
    )
    assert standalone.envelope_from_line(sender_invalid_line) is None
    assert standalone.envelope_from_line(missing_space_type_line) is None
    assert standalone.envelope_from_line(delivered_dm_line) is not None
    assert standalone.envelope_from_line(delivered_group_line) is not None

    # 2. End to end through a fake stream into receive(), which also
    # exercises the stream/envelope_delivered diagnostics envelope_from_line
    # never emits itself.
    fake = FakeSidecar(
        [
            lambda: [
                sender_invalid_line,
                missing_space_type_line,
                delivered_dm_line.replace(
                    "SECRET5-delivered", "SECRET5-delivered-2"
                ),
                delivered_group_line.replace("SECRET5-group", "SECRET5-group-2"),
            ]
        ]
    )
    stream_sink = RecordingSink()
    transport = PhotonSidecarTransport(
        base_url=fake.base_url,
        token=TOKEN,
        telemetry=TELEMETRY_OFF,
        keep_running=fake.keep_running,
        sleep=lambda _seconds: None,
        diagnostics=stream_sink,
    )
    dependencies = make_dependencies(database, keychain, tmp_path)
    try:
        run_photon_gateway(dependencies, transport, telemetry_enabled=False)
    finally:
        fake.close()

    all_calls = unit_sink.calls + stream_sink.calls
    assert all_calls  # sanity: diagnostics actually fired

    every_allowlisted_value = (
        CONTENT_TYPE_ALLOWLIST
        | SPACE_TYPE_ALLOWLIST
        | DIRECTION_ALLOWLIST
        | SENDER_SOURCE_ALLOWLIST
        | REASON_ALLOWLIST
    )
    seen_str_values: set[str] = set()
    for _, facts in all_calls:
        payload_json = json.dumps(facts, sort_keys=True)
        assert "SECRET" not in payload_json, facts
        assert_no_forbidden_term([payload_json])
        for key, value in facts.items():
            if isinstance(value, str):
                seen_str_values.add(value)
            else:
                assert isinstance(value, bool | int), (key, value)
    assert seen_str_values <= every_allowlisted_value

    reasons = {facts["reason"] for _, facts in all_calls if "reason" in facts}
    assert "sender_not_e164" in reasons
    assert "missing_space_type" in reasons


class _StatusOnlySidecar:
    """A minimal fake sidecar: ``GET /inbound`` always answers one fixed
    non-200 status and nothing else, to drive :meth:`receive`'s
    ``stream_ended`` status bucketing without a whole gateway round trip.
    """

    def __init__(self, status_code: int) -> None:
        status = status_code

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:  # silence
                pass

            def do_GET(self) -> None:
                self.send_response(status)
                self.end_headers()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.mark.parametrize(
    ("status_code", "expected_reason"),
    [
        pytest.param(400, "status_4xx", id="400"),
        pytest.param(404, "status_4xx", id="404"),
        pytest.param(429, "status_4xx", id="429"),
        pytest.param(500, "status_5xx", id="500"),
        pytest.param(503, "status_5xx", id="503"),
        pytest.param(301, "status_other", id="301-never-a-raw-code"),
    ],
)
def test_stream_ended_reason_buckets_the_status_code_never_the_raw_value(
    status_code: int, expected_reason: str
) -> None:
    server = _StatusOnlySidecar(status_code)
    sink = RecordingSink()
    attempts = {"count": 0}

    def keep_running() -> bool:
        attempts["count"] += 1
        return attempts["count"] <= 1

    transport = PhotonSidecarTransport(
        base_url=server.base_url,
        token=TOKEN,
        telemetry=TELEMETRY_OFF,
        keep_running=keep_running,
        sleep=lambda _seconds: None,
        diagnostics=sink,
    )
    try:
        list(transport.receive())
    finally:
        server.close()

    ended = [facts for kind, facts in sink.calls if kind == "stream_ended"]
    assert len(ended) == 1
    assert ended[0]["reason"] == expected_reason
    assert str(status_code) not in json.dumps(ended[0])
