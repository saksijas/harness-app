"""The transport port between the Photon gateway and a wire (INFRA-178).

:class:`PhotonGateway` (``remote/photon.py``) is pure: it consumes a
:class:`~hermes_orchestrator.remote.photon.PhotonEnvelope` and returns a
:class:`~hermes_orchestrator.remote.photon.PhotonReply`. Something still has
to carry real messages in and out of that call. :class:`PhotonTransport` is
that boundary -- a narrow ``receive``/``send`` port.

The production adapter is
:class:`~hermes_orchestrator.remote.photon_sidecar.PhotonSidecarTransport`:
it derives every authorization fact on an envelope (sender, one-to-one
versus group, message identity, telemetry) from the authenticated Photon
sidecar boundary. :class:`JsonLinesTransport` here is **test-only**: it
reads those same facts straight out of caller-supplied JSON, so whoever
writes its input asserts its own authorization. It exists for unit tests
and local smoke runs of the parser/confirmation seam, is never the deployed
gateway, and the CLI refuses to select it without an explicit
acknowledgement that its input is unauthenticated.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime
from typing import Protocol, TextIO

from hermes_orchestrator.remote.photon import PhotonEnvelope, PhotonReply

# Static code for a line that could not be read as one valid envelope. The
# offending line is never echoed back -- only this code and a null
# message_id, so a malformed or hostile payload can never be reflected
# onto the wire.
INVALID_ENVELOPE_CODE = "invalid_envelope"

_REQUIRED_STRING_FIELDS = ("message_id", "sender", "text", "received_at")
_REQUIRED_BOOL_FIELDS = ("is_group", "telemetry_enabled")


class PhotonTransport(Protocol):
    """The narrow port :func:`run_photon_gateway` drives, in and out."""

    def receive(self) -> Iterator[PhotonEnvelope]:
        """Yield inbound envelopes, blocking between messages."""
        ...

    def send(self, message_id: str, reply: PhotonReply) -> None:
        """Deliver one reply for the envelope named by ``message_id``."""
        ...


class JsonLinesTransport:
    """TEST-ONLY: one JSON object per line in, one JSON object per line out.

    Every authorization fact on the resulting envelope -- ``sender``,
    ``is_group``, ``telemetry_enabled`` -- is whatever the writer of the
    input line claims. That is acceptable for tests and a local smoke run
    of the grammar and confirmation seam; it is never a production
    boundary. Use :class:`~hermes_orchestrator.remote.photon_sidecar.
    PhotonSidecarTransport` for the deployed gateway.

    Inbound line shape: ``{"message_id", "sender", "is_group",
    "telemetry_enabled", "text", "received_at"}`` — ``received_at`` an
    ISO-8601 timestamp, the two booleans real JSON booleans (never a
    string), everything else a string. A line that is not valid JSON, is
    not a JSON object, is missing a required field, or has a field of the
    wrong type is never turned into an envelope: :meth:`receive` writes
    ``{"message_id": null, "code": "invalid_envelope"}`` for it directly
    and moves on, without yielding anything for that line and without ever
    writing the offending line, or any part of it, back onto the wire.

    Outbound line shape: ``{"message_id", "code", "text"}`` — exactly one
    line per reply. The sender is never part of the reply and is never
    written back.
    """

    def __init__(self, input: TextIO, output: TextIO) -> None:
        self._input = input
        self._output = output

    def receive(self) -> Iterator[PhotonEnvelope]:
        for line in self._input:
            stripped = line.strip()
            if not stripped:
                continue
            envelope = self._parse(stripped)
            if envelope is None:
                self._write(
                    {"message_id": None, "code": INVALID_ENVELOPE_CODE}
                )
                continue
            yield envelope

    def send(self, message_id: str, reply: PhotonReply) -> None:
        self._write(
            {"message_id": message_id, "code": reply.code, "text": reply.text}
        )

    def _parse(self, line: str) -> PhotonEnvelope | None:
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict):
            return None
        for field_name in (*_REQUIRED_STRING_FIELDS, *_REQUIRED_BOOL_FIELDS):
            if field_name not in payload:
                return None
        for field_name in _REQUIRED_STRING_FIELDS:
            if not isinstance(payload[field_name], str):
                return None
        for field_name in _REQUIRED_BOOL_FIELDS:
            # bool is a subclass of int in Python; True/False JSON tokens
            # decode to an actual bool, never to a string or number, so
            # this alone rejects a stringly-typed "true"/"false" too.
            if not isinstance(payload[field_name], bool):
                return None
        try:
            received_at = datetime.fromisoformat(payload["received_at"])
        except ValueError:
            return None
        return PhotonEnvelope(
            message_id=payload["message_id"],
            sender=payload["sender"],
            is_group=payload["is_group"],
            telemetry_enabled=payload["telemetry_enabled"],
            text=payload["text"],
            received_at=received_at,
        )

    def _write(self, payload: dict[str, object]) -> None:
        self._output.write(json.dumps(payload))
        self._output.write("\n")
        self._output.flush()
