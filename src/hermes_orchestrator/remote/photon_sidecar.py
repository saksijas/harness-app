"""The production Photon adapter: Hermes Agent's Photon sidecar over loopback
(INFRA-178).

On this host, Photon (photon.codes, the managed iMessage service) is reached
through exactly one interface: the ``spectrum-ts`` Node sidecar that ships
inside Hermes Agent's ``plugins/platforms/photon/sidecar``. The sidecar holds
the authenticated gRPC stream to Photon and exposes a loopback-only HTTP
control channel guarded by a shared ``X-Hermes-Sidecar-Token``:

- ``GET /inbound`` streams one normalized JSON event per line (blank lines
  are heartbeats). Photon itself supplies each event's ``messageId``, the
  ``space`` (its ``type`` -- ``"dm"`` or ``"group"`` -- and the receiving
  Photon ``phone``), the ``sender.id`` (the remote E.164 number Photon
  authenticated), the ``content`` and the ``timestamp``.
- ``POST /send`` delivers a text reply into a ``spaceId``.
- ``POST /healthz`` answers ``{"ok": true}`` once the sidecar is up.

The sidecar admits **one** inbound consumer at a time, so this gateway never
attaches to a sidecar the Hermes Agent gateway already consumes: it launches
its own instance, under its own minted token and its own loopback port, from
a project credential that lives only in the orchestrator's Keychain service.
The launch environment is built from scratch (never inherited) with
``PHOTON_TELEMETRY=false`` pinned; before anything is spawned, the host's own
Photon telemetry configuration (``PHOTON_TELEMETRY`` in the Hermes home
``.env``, the one place ``hermes photon telemetry on|off`` writes) must
affirmatively prove telemetry is off -- absent, unreadable, or ambiguous is
*unprovable* and refuses startup exactly like *enabled* does.

Every :class:`~hermes_orchestrator.remote.photon.PhotonEnvelope` this adapter
yields is built from the sidecar's metadata alone: ``sender`` from
``sender.id``, ``is_group`` from ``space.type``, ``message_id`` from
``messageId`` and ``telemetry_enabled`` from the startup proof. Nothing in
the message body can influence any of them -- the body is only ever the
``text`` field the policy and parser see *after* authorization.
"""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from hermes_orchestrator.remote.auth import SecretStore
from hermes_orchestrator.remote.photon import (
    PHOTON_SERVICE,
    PhotonEnvelope,
    PhotonReply,
    PhotonStartupRefused,
)

# The orchestrator's own Photon project credential, in the SAME distinct
# Keychain service as the operator allowlist and never read from the Hermes
# Agent ``.env``: a dedicated Spectrum project, so this gateway's sidecar is
# the sole consumer of its inbound stream.
PROJECT_ID_ACCOUNT = "project-id"
PROJECT_SECRET_ACCOUNT = "project-secret"

LOOPBACK_HOST = "127.0.0.1"
# Distinct from Hermes Agent's own sidecar default (8789) so both can run.
DEFAULT_SIDECAR_PORT = 8790
TOKEN_HEADER = "X-Hermes-Sidecar-Token"
TELEMETRY_KEY = "PHOTON_TELEMETRY"

_E164 = re.compile(r"^\+\d{6,}$")
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
_ENV_LINE = re.compile(
    r"^\s*(?:export\s+)?(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<value>.*?)\s*$"
)

_DEDUPE_CAPACITY = 2048
_TARGET_CAPACITY = 512
_RECONNECT_DELAYS = (1.0, 2.0, 5.0, 10.0, 30.0)


# --- telemetry proof -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TelemetryProof:
    """What the host's Photon configuration proved, and where it was read."""

    enabled: bool
    source: str


def prove_host_telemetry_off(hermes_home: Path) -> TelemetryProof:
    """Prove, from the host's Photon configuration, that telemetry is off.

    Reads only the ``PHOTON_TELEMETRY`` assignments of ``<hermes_home>/.env``
    -- the file ``hermes photon telemetry on|off`` writes and the Hermes
    Photon sidecar boots from. Off must be *affirmative*: every assignment
    present must be a recognised false value. A file that cannot be read,
    no assignment at all, or any unrecognised value is unprovable and
    refuses; any true value refuses as ``telemetry_enabled``.
    """

    env_path = hermes_home / ".env"
    try:
        text = env_path.read_text(encoding="utf-8")
    except OSError as error:
        raise PhotonStartupRefused("telemetry_unprovable") from error
    values: list[str] = []
    for line in text.splitlines():
        match = _ENV_LINE.match(line)
        if match is None or match.group("key") != TELEMETRY_KEY:
            continue
        value = match.group("value")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values.append(value.strip().lower())
    if not values:
        raise PhotonStartupRefused("telemetry_unprovable")
    if any(value in _TRUTHY for value in values):
        raise PhotonStartupRefused("telemetry_enabled")
    if not all(value in _FALSY for value in values):
        raise PhotonStartupRefused("telemetry_unprovable")
    return TelemetryProof(enabled=False, source=str(env_path))


# --- credentials and launch plan ----------------------------------------------


@dataclass(frozen=True, slots=True)
class SidecarCredentials:
    """The dedicated Spectrum project the sidecar authenticates with."""

    project_id: str
    project_secret: str


def read_sidecar_credentials(store: SecretStore) -> SidecarCredentials:
    """Read the project credential from the orchestrator's Keychain service.

    Any failure -- missing item, empty value, an unreadable Keychain --
    is the same fail-closed refusal; the reason never carries a value.
    """

    try:
        project_id = store.read(PHOTON_SERVICE, PROJECT_ID_ACCOUNT).strip()
        project_secret = store.read(PHOTON_SERVICE, PROJECT_SECRET_ACCOUNT).strip()
    except Exception as error:
        raise PhotonStartupRefused("sidecar_credentials_not_configured") from error
    if not project_id or not project_secret:
        raise PhotonStartupRefused("sidecar_credentials_not_configured")
    return SidecarCredentials(project_id=project_id, project_secret=project_secret)


def default_sidecar_dir(hermes_home: Path) -> Path:
    """Where Hermes Agent's Photon sidecar lives on this host.

    The plugin tree when its Node dependencies are installed there;
    otherwise Hermes' writable mirror under the Hermes home (the same
    resolution its own ``sidecar_paths.resolve_sidecar_dir`` performs).
    """

    plugin_tree = (
        hermes_home / "hermes-agent" / "plugins" / "platforms" / "photon" / "sidecar"
    )
    if (plugin_tree / "node_modules").is_dir():
        return plugin_tree
    return hermes_home / "photon" / "sidecar"


@dataclass(frozen=True, slots=True)
class SidecarLaunchPlan:
    """Everything needed to spawn one dedicated sidecar, credentials aside."""

    node_bin: Path
    sidecar_dir: Path
    port: int = DEFAULT_SIDECAR_PORT
    token: str = ""

    @staticmethod
    def mint_token() -> str:
        return secrets.token_hex(32)

    @property
    def entrypoint(self) -> Path:
        return self.sidecar_dir / "index.mjs"

    @property
    def base_url(self) -> str:
        return f"http://{LOOPBACK_HOST}:{self.port}"

    def command(self) -> list[str]:
        return [str(self.node_bin), str(self.entrypoint)]

    def environment(self, credentials: SidecarCredentials) -> dict[str, str]:
        """A from-scratch environment: nothing inherited, telemetry pinned off.

        ``PHOTON_SIDECAR_WATCH_STDIN=1`` makes the sidecar exit when the
        stdin pipe this process holds closes, so a dead gateway can never
        orphan a live Photon stream. The inline-attachment cap is 1 byte:
        this gateway consumes text commands only and never wants media
        bytes on the wire.
        """

        if not self.token:
            raise PhotonStartupRefused("sidecar_token_missing")
        return {
            "PATH": "/usr/bin:/bin",
            "PHOTON_PROJECT_ID": credentials.project_id,
            "PHOTON_PROJECT_SECRET": credentials.project_secret,
            "PHOTON_SIDECAR_BIND": LOOPBACK_HOST,
            "PHOTON_SIDECAR_PORT": str(self.port),
            "PHOTON_SIDECAR_TOKEN": self.token,
            "PHOTON_SIDECAR_WATCH_STDIN": "1",
            "PHOTON_MAX_INLINE_ATTACHMENT_BYTES": "1",
            TELEMETRY_KEY: "false",
        }

    def verify(self) -> None:
        if not self.node_bin.is_file():
            raise PhotonStartupRefused("node_not_found")
        if not self.entrypoint.is_file():
            raise PhotonStartupRefused("sidecar_not_installed")
        if not (self.sidecar_dir / "node_modules").is_dir():
            raise PhotonStartupRefused("sidecar_dependencies_not_installed")


# --- the sidecar process ------------------------------------------------------


class SidecarProcess:
    """One dedicated sidecar: spawn, wait for ``/healthz``, stop on exit.

    ``popen`` and ``http_client_factory`` exist so tests can substitute the
    process and HTTP boundaries; production callers leave the defaults.
    """

    def __init__(
        self,
        plan: SidecarLaunchPlan,
        credentials: SidecarCredentials,
        *,
        popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
        http_client_factory: Callable[..., httpx.Client] = httpx.Client,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._plan = plan
        self._credentials = credentials
        self._popen = popen
        self._http_client_factory = http_client_factory
        self._sleep = sleep
        self._monotonic = monotonic
        self._process: subprocess.Popen[bytes] | None = None

    @property
    def plan(self) -> SidecarLaunchPlan:
        return self._plan

    def alive(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def start(self, *, ready_timeout: float = 15.0) -> None:
        """Spawn the sidecar and block until ``/healthz`` answers 200.

        Diagnostics the sidecar writes are discarded: its error lines can
        carry space ids (the operator's number) and this process never
        logs that. A sidecar that exits, or does not become healthy within
        ``ready_timeout``, is stopped and refused.
        """

        self._plan.verify()
        environment = self._plan.environment(self._credentials)
        self._process = self._popen(
            self._plan.command(),
            cwd=str(self._plan.sidecar_dir),
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = self._monotonic() + ready_timeout
        headers = {TOKEN_HEADER: self._plan.token}
        with self._http_client_factory(timeout=2.0, trust_env=False) as client:
            while self._monotonic() < deadline:
                if not self.alive():
                    self.stop()
                    raise PhotonStartupRefused("sidecar_exited")
                try:
                    response = client.post(
                        f"{self._plan.base_url}/healthz", headers=headers
                    )
                except httpx.HTTPError:
                    self._sleep(0.2)
                    continue
                if response.status_code == 200:
                    return
                self._sleep(0.2)
        self.stop()
        raise PhotonStartupRefused("sidecar_not_ready")

    def stop(self, *, grace: float = 5.0) -> None:
        process = self._process
        if process is None:
            return
        if process.stdin is not None:
            with suppress(OSError):
                process.stdin.close()
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=grace)
            return
        process.terminate()
        try:
            process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=grace)

    def __enter__(self) -> SidecarProcess:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()


# --- diagnostic allowlist -------------------------------------------------------
#
# Every diagnostic payload the transport emits is built from event-controlled
# data (Photon's own inbound JSON), so no field may ever carry a
# sidecar-controlled *string* verbatim -- only a value drawn from a small,
# fixed, closed set. ``_allowlisted`` is the single choke point every
# diagnostic call passes through (see ``_diagnose``): each string field is
# checked against its registered set and, if it is not a member, collapses
# to that field's "unknown" sentinel; any field not registered here at all
# is dropped rather than risk an unbounded value reaching a durable event.
# Adding a new diagnostic field means adding it to ``_STATIC_STR_FIELDS``
# (or teaching this function it is a bool/int) first.

# The content types the transport itself understands or has ever been asked
# to reason about (``_text_of`` only special-cases "text"; the rest are the
# shapes Photon's event schema documents for its other message kinds). Any
# other string collapses to "other"; a missing/non-mapping ``content``
# collapses to "none".
_CONTENT_TYPES = frozenset(
    {
        "text",
        "attachment",
        "voice",
        "group",
        "reaction",
        "poll",
        "poll_option",
        "link",
    }
)
CONTENT_TYPE_ALLOWLIST = _CONTENT_TYPES | {"none", "other"}
SPACE_TYPE_ALLOWLIST = frozenset({"dm", "group", "other", "none"})
DIRECTION_ALLOWLIST = frozenset({"inbound", "outbound", "other", "none"})
SENDER_SOURCE_ALLOWLIST = frozenset({"sender_id", "dm_fallback"})
_EVENT_DROPPED_REASONS = frozenset(
    {
        "not_json",
        "not_object",
        "missing_message_id",
        "missing_metadata",
        "missing_space_id",
        "missing_space_type",
        "sender_not_e164",
        "duplicate",
    }
)
STREAM_ENDED_REASON_ALLOWLIST = frozenset(
    {"eof", "http_error", "status_4xx", "status_5xx", "status_other"}
)
REASON_ALLOWLIST = _EVENT_DROPPED_REASONS | STREAM_ENDED_REASON_ALLOWLIST

_MAX_KEY_COUNT = 32

# field name -> its closed set of allowed string values. Every string-typed
# diagnostic field must be registered here.
_STATIC_STR_FIELDS: dict[str, frozenset[str]] = {
    "content_type": CONTENT_TYPE_ALLOWLIST,
    "space_type": SPACE_TYPE_ALLOWLIST,
    "direction": DIRECTION_ALLOWLIST,
    "sender_source": SENDER_SOURCE_ALLOWLIST,
    "reason": REASON_ALLOWLIST,
}


def _allowlisted_content_type(content: object) -> str:
    if not isinstance(content, Mapping):
        return "none"
    raw = content.get("type")
    if raw is None:
        return "none"
    return raw if isinstance(raw, str) and raw in _CONTENT_TYPES else "other"


def _allowlisted_space_type(raw: object) -> str:
    if raw is None:
        return "none"
    return raw if raw in ("dm", "group") else "other"


def _allowlisted_direction(raw: object) -> str:
    if raw is None:
        return "none"
    return raw if raw in ("inbound", "outbound") else "other"


def _bucket_stream_status_reason(status_code: int) -> str:
    """Bucket an HTTP status into a fixed code; the raw status never leaks."""

    if 400 <= status_code < 500:
        return "status_4xx"
    if 500 <= status_code < 600:
        return "status_5xx"
    return "status_other"


def _allowlisted(facts: Mapping[str, object]) -> dict[str, object]:
    """Coerce a diagnostic payload to only allowlisted values before emission.

    Every registered string field is checked against its closed set (an
    unrecognised value collapses to that field's sentinel via the
    ``_allowlisted_*`` helpers that build it -- this is the final gate, not
    the only one). Bool and int fields (``bool`` is an ``int`` subclass, so
    one check covers both) pass through only after that type check. Any
    field this module has not registered is dropped -- it can never reach
    a durable event, registered or not.
    """

    safe: dict[str, object] = {}
    for key, value in facts.items():
        allowed = _STATIC_STR_FIELDS.get(key)
        if allowed is not None:
            is_allowed = isinstance(value, str) and value in allowed
            safe[key] = value if is_allowed else "other"
        elif isinstance(value, bool | int):
            safe[key] = value
    return safe


# --- the transport -------------------------------------------------------------


class PhotonSidecarTransport:
    """The :class:`~hermes_orchestrator.remote.photon_transport.PhotonTransport`
    over a running sidecar's loopback channel.

    :meth:`receive` streams ``GET /inbound``, reconnecting with bounded
    backoff while ``keep_running`` stays true (the CLI passes the sidecar
    process's liveness), and yields one envelope per authenticated text
    event. :meth:`send` posts the reply into the space the message came
    from -- the only routing state kept is a bounded ``message_id -> space``
    map, so a reply can never be redirected by anything in a message.
    """

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        telemetry: TelemetryProof,
        keep_running: Callable[[], bool],
        http_client_factory: Callable[..., httpx.Client] = httpx.Client,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        diagnostics: Callable[[str, Mapping[str, object]], None] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._headers = {TOKEN_HEADER: token}
        self._telemetry_enabled = telemetry.enabled
        self._keep_running = keep_running
        self._http_client_factory = http_client_factory
        self._clock = clock if clock is not None else (lambda: datetime.now(UTC))
        self._sleep = sleep
        self._diagnostics = diagnostics
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._targets: OrderedDict[str, str] = OrderedDict()

    def _diagnose(self, kind: str, **facts: object) -> None:
        """Emit one metadata-only diagnostic; a sink failure never propagates.

        ``facts`` may only ever be static reason codes, booleans, counts,
        and content/space type strings or field-presence booleans -- never
        message text, ids, phone numbers or exception text. Every payload
        is passed through :func:`_allowlisted` here -- the single choke
        point -- so even a bug in a fact-building helper cannot let a raw
        event-controlled string reach the sink. ``None`` sinks (the
        default) make this a no-op, matching today's behaviour exactly.
        """

        if self._diagnostics is None:
            return
        with suppress(Exception):
            self._diagnostics(kind, _allowlisted(facts))

    def receive(self) -> Iterator[PhotonEnvelope]:
        backoff_attempt = 0
        connection_attempt = 0
        stream_timeout = httpx.Timeout(connect=5.0, read=None, write=5.0, pool=5.0)
        while self._keep_running():
            connection_attempt += 1
            stream_reason = "eof"
            try:
                with (
                    self._http_client_factory(
                        timeout=stream_timeout, trust_env=False
                    ) as client,
                    client.stream(
                        "GET", f"{self._base_url}/inbound", headers=self._headers
                    ) as response,
                ):
                    if response.status_code != 200:
                        stream_reason = _bucket_stream_status_reason(
                            response.status_code
                        )
                        raise httpx.HTTPStatusError(
                            "inbound stream refused",
                            request=response.request,
                            response=response,
                        )
                    self._diagnose("stream_connected", attempt=connection_attempt)
                    backoff_attempt = 0
                    for line in response.iter_lines():
                        envelope = self.envelope_from_line(line)
                        if envelope is not None:
                            self._diagnose(
                                "envelope_delivered", **self._delivery_facts(line)
                            )
                            yield envelope
            except httpx.HTTPError:
                if stream_reason == "eof":
                    stream_reason = "http_error"
            self._diagnose(
                "stream_ended", reason=stream_reason, attempt=connection_attempt
            )
            if not self._keep_running():
                return
            delay = _RECONNECT_DELAYS[min(backoff_attempt, len(_RECONNECT_DELAYS) - 1)]
            backoff_attempt += 1
            self._sleep(delay)

    def send(self, message_id: str, reply: PhotonReply) -> None:
        space_id = self._targets.get(message_id)
        if space_id is None:
            return
        with self._http_client_factory(timeout=30.0, trust_env=False) as client:
            response = client.post(
                f"{self._base_url}/send",
                headers=self._headers,
                json={"spaceId": space_id, "text": reply.text, "format": "text"},
            )
            response.raise_for_status()

    def envelope_from_line(self, line: str) -> PhotonEnvelope | None:
        """Build an envelope from one sidecar event, or nothing at all.

        Every authorization fact comes from the sidecar's own metadata
        objects (``space``, ``sender``, ``messageId``) and the startup
        telemetry proof. Top-level or body fields that merely *look* like
        those facts are never read. An event whose metadata is missing,
        malformed or self-inconsistent is dropped without a reply -- and
        (except for a blank keepalive line, which is noisy and expected)
        emits exactly one metadata-only ``event_dropped`` diagnostic naming
        which check refused it. This method never emits ``envelope_delivered``
        itself -- :meth:`receive` does, once a yielded envelope is about to
        reach a caller -- so calling this method directly (as the unit tests
        do) stays free of that side effect.
        """

        stripped = line.strip()
        if not stripped:
            return None
        try:
            event = json.loads(stripped)
        except json.JSONDecodeError:
            self._diagnose(
                "event_dropped", reason="not_json", **_dropped_event_facts(None)
            )
            return None
        if not isinstance(event, dict):
            self._diagnose(
                "event_dropped", reason="not_object", **_dropped_event_facts(event)
            )
            return None
        facts = _dropped_event_facts(event)
        message_id = event.get("messageId")
        if not isinstance(message_id, str) or not message_id:
            self._diagnose("event_dropped", reason="missing_message_id", **facts)
            return None
        space = event.get("space")
        sender = event.get("sender")
        if not isinstance(space, dict) or not isinstance(sender, dict):
            self._diagnose("event_dropped", reason="missing_metadata", **facts)
            return None
        space_id = space.get("id")
        space_type = space.get("type")
        sender_id = sender.get("id")
        if not isinstance(space_id, str) or not space_id:
            self._diagnose("event_dropped", reason="missing_space_id", **facts)
            return None
        if not isinstance(space_type, str) or not space_type:
            self._diagnose("event_dropped", reason="missing_space_type", **facts)
            return None
        is_group = space_type != "dm"
        phone = space.get("phone")
        if (
            not is_group
            and sender_id is None
            and isinstance(phone, str)
            and _E164.fullmatch(phone)
        ):
            sender_id = phone
        if not isinstance(sender_id, str) or not _E164.fullmatch(sender_id):
            self._diagnose("event_dropped", reason="sender_not_e164", **facts)
            return None
        if message_id in self._seen:
            self._diagnose("event_dropped", reason="duplicate", **facts)
            return None
        self._remember(self._seen, message_id, None, _DEDUPE_CAPACITY)
        self._remember(self._targets, message_id, space_id, _TARGET_CAPACITY)
        return PhotonEnvelope(
            message_id=message_id,
            sender=sender_id,
            is_group=is_group,
            telemetry_enabled=self._telemetry_enabled,
            text=_text_of(event.get("content")),
            received_at=_received_at(event.get("timestamp"), self._clock),
        )

    @staticmethod
    def _delivery_facts(line: str) -> dict[str, object]:
        """Metadata-only facts about a just-delivered envelope's source line.

        Recomputed from the raw line rather than threaded through from
        :meth:`envelope_from_line`, so that method's unit tests stay free
        of the ``envelope_delivered`` diagnostic -- only :meth:`receive`
        emits it. Never raises: every access is defensive, since a
        diagnostic must never break the stream. ``content_type`` and
        ``space_type`` are mapped through the same allowlist helpers as
        every other diagnostic; ``is_group`` is a boolean classification,
        never the raw type string, so it carries no allowlist risk.
        """

        try:
            event = json.loads(line.strip())
        except json.JSONDecodeError:
            event = {}
        if not isinstance(event, dict):
            event = {}
        space = event.get("space")
        raw_space_type: object = None
        if isinstance(space, dict):
            raw_space_type = space.get("type")
        sender = event.get("sender")
        has_sender_id = isinstance(sender, dict) and sender.get("id") is not None
        return {
            "content_type": _allowlisted_content_type(event.get("content")),
            "space_type": _allowlisted_space_type(raw_space_type),
            "sender_source": "sender_id" if has_sender_id else "dm_fallback",
            "is_group": raw_space_type != "dm",
        }

    @staticmethod
    def _remember(
        store: OrderedDict[str, Any], key: str, value: Any, capacity: int
    ) -> None:
        store[key] = value
        store.move_to_end(key)
        while len(store) > capacity:
            store.popitem(last=False)


def _dropped_event_facts(event: object) -> dict[str, object]:
    """Allowlisted field-presence facts about a dropped event -- never a
    value and never a field *name*.

    Safe under every malformed shape: a non-dict ``event`` (not JSON, not
    an object) yields the same empty/sentinel facts as a dict missing every
    field. Field names present on the event are never recorded -- only
    fixed presence booleans (``has_message_id``, ``has_space``,
    ``has_sender``, ``has_content``, ``has_timestamp``), a bounded count of
    how many top-level keys the event had (``key_count``), and every other
    value mapped through the same closed enums the rest of this module
    uses -- so an attacker-chosen field name or value can never appear.
    """

    has_message_id = False
    has_space = False
    has_sender = False
    has_content = False
    has_timestamp = False
    key_count = 0
    content_type = "none"
    space_type = "none"
    has_sender_id = False
    has_space_counterpart = False
    direction = "none"
    if isinstance(event, dict):
        key_count = min(len(event), _MAX_KEY_COUNT)
        has_message_id = "messageId" in event
        has_space = "space" in event
        has_sender = "sender" in event
        has_content = "content" in event
        has_timestamp = "timestamp" in event
        content_type = _allowlisted_content_type(event.get("content"))
        space = event.get("space")
        if isinstance(space, dict):
            space_type = _allowlisted_space_type(space.get("type"))
            has_space_counterpart = space.get("phone") is not None
        sender = event.get("sender")
        if isinstance(sender, dict):
            has_sender_id = sender.get("id") is not None
        direction = _allowlisted_direction(event.get("direction"))
    return {
        "has_message_id": has_message_id,
        "has_space": has_space,
        "has_sender": has_sender,
        "has_content": has_content,
        "has_timestamp": has_timestamp,
        "key_count": key_count,
        "content_type": content_type,
        "space_type": space_type,
        "has_sender_id": has_sender_id,
        "has_space_counterpart": has_space_counterpart,
        "direction": direction,
    }


def _text_of(content: object) -> str:
    """Only a ``text`` content object carries command text; all else is empty.

    Empty text fails the closed grammar and earns the neutral
    "Command not recognized." -- after authorization, like any other body.
    """

    if not isinstance(content, Mapping) or content.get("type") != "text":
        return ""
    text = content.get("text")
    return text if isinstance(text, str) else ""


def _received_at(raw: object, clock: Callable[[], datetime]) -> datetime:
    if isinstance(raw, str) and raw:
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            pass
    return clock()
