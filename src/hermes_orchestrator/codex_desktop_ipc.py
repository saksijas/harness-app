"""Bounded client for the Codex desktop app's owner-routed IPC socket.

INFRA-223 (2026-09-03): the Codex desktop app owns every visible Sol
thread. It serves a private IPC router on ``~/.codex/ipc/ipc.sock``
(4-byte little-endian length-prefixed UTF-8 JSON frames). A client
registers with an ``initialize`` request and is issued a ``clientId``;
subsequent ``request`` frames are routed by the app to the one client
that ``canHandle`` them -- for thread-scoped methods, the window that
OWNS the thread -- so a turn started this way belongs to the desktop
app and survives this client's disconnect. This module implements only
the three operations Hermes needs: ``initialize``,
``thread-owner-discovery`` and the owner-routed
``thread-follower-start-turn``; nothing here spawns an App Server.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import plistlib
import re
import struct
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_DESKTOP_IPC_SOCKET = Path.home() / ".codex" / "ipc" / "ipc.sock"
CODEX_DESKTOP_CLI = "/Applications/Codex.app/Contents/Resources/codex"
LOCAL_HOST_ID = "local"

#: INFRA-187: on this host BOTH ``/Applications/ChatGPT.app`` and
#: ``/Applications/Codex.app`` register this same bundle id, so
#: launching by bundle id or a bare ``codex://`` deep link lets
#: LaunchServices resolve to the WRONG app (observed: ChatGPT.app
#: opened and the intended owner was never found). Every launch below
#: instead resolves and verifies one exact bundle PATH first.
CODEX_APP_BUNDLE_IDENTIFIER = "com.openai.codex"


def _default_bundle_identifier(bundle: Path) -> str | None:
    """Read ``CFBundleIdentifier`` from ``<bundle>/Contents/Info.plist``.

    Returns ``None`` (never raises) when the bundle, its ``Info.plist``,
    or the identifier field itself is missing or unreadable -- the
    caller treats that identically to a mismatched identifier and fails
    closed.
    """

    info_plist = bundle / "Contents" / "Info.plist"
    try:
        with info_plist.open("rb") as handle:
            data = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException):
        return None
    identifier = data.get("CFBundleIdentifier")
    return identifier if isinstance(identifier, str) else None


def _resolve_codex_app_bundle(
    app_bundle: Path | None,
    *,
    read_bundle_identifier: Callable[[Path], str | None] = _default_bundle_identifier,
) -> Path:
    """Resolve and verify the exact Codex app bundle to launch.

    Defaults to the bundle containing :data:`CODEX_DESKTOP_CLI` --
    ``/Applications/Codex.app``, i.e. the CLI path's
    ``Contents/Resources`` parent's parent -- overridable by an explicit
    ``app_bundle``. Either way the bundle's own ``Info.plist`` must
    declare :data:`CODEX_APP_BUNDLE_IDENTIFIER`; a missing or mismatched
    bundle raises :class:`DesktopIpcUnavailable` naming the path rather
    than falling back to a bundle-id or bare-URL launch that
    LaunchServices could resolve to a different app entirely.
    """

    bundle = (
        app_bundle
        if app_bundle is not None
        else Path(CODEX_DESKTOP_CLI).parent.parent.parent
    )
    identifier = read_bundle_identifier(bundle)
    if identifier != CODEX_APP_BUNDLE_IDENTIFIER:
        raise DesktopIpcUnavailable(
            f"Codex app bundle at {bundle} does not declare "
            f"CFBundleIdentifier {CODEX_APP_BUNDLE_IDENTIFIER!r} "
            f"(found {identifier!r}); refusing to launch by bundle id "
            "or bare URL, which LaunchServices could resolve to a "
            "different registered app"
        )
    return bundle

#: Per-method request versions the desktop validates (``request-version-
#: mismatch`` otherwise); copied from the app's own method/version table.
REQUEST_VERSIONS = {
    "thread-owner-discovery": 1,
    "thread-follower-start-turn": 2,
}

#: Broadcast versions (the desktop drops mismatched versions silently).
BROADCAST_VERSIONS = {
    "thread-stream-following-changed": 1,
    "thread-stream-following-status-requested": 1,
    "thread-stream-state-changed": 11,
}

_MAX_FRAME = 256 * 1024 * 1024


class DesktopIpcUnavailable(RuntimeError):
    """The desktop IPC socket is absent, refused, or answered with an error."""


@dataclass(frozen=True, slots=True)
class IpcResponse:
    method: str | None
    result_type: str
    result: Any
    error: str | None
    handled_by_client_id: str | None


def desktop_ipc_socket(socket_path: str | None = None) -> Path | None:
    """The desktop IPC socket when it is present on this host, else None."""

    endpoint = (
        Path(socket_path) if socket_path is not None else DEFAULT_DESKTOP_IPC_SOCKET
    )
    return endpoint if endpoint.is_socket() else None


class DesktopIpcClient:
    """One bounded connection: connect, initialize, act, close."""

    def __init__(
        self,
        socket_path: Path,
        *,
        client_type: str = "hermes-orchestrator",
        timeout: float = 15.0,
    ) -> None:
        self._socket_path = socket_path
        self._client_type = client_type
        self._timeout = timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self.client_id: str | None = None

    async def __aenter__(self) -> DesktopIpcClient:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def connect(self) -> str:
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(self._socket_path)), self._timeout
            )
        except (TimeoutError, OSError) as error:
            raise DesktopIpcUnavailable(
                f"desktop IPC socket {self._socket_path} is unavailable: {error}"
            ) from error
        response = await self._request(
            "initialize", {"clientType": self._client_type}, version=None
        )
        client_id = (
            response.result.get("clientId")
            if isinstance(response.result, dict)
            else None
        )
        if response.result_type != "success" or not isinstance(client_id, str):
            raise DesktopIpcUnavailable("desktop IPC initialize was not accepted")
        self.client_id = client_id
        return client_id

    async def close(self) -> None:
        writer, self._writer = self._writer, None
        self._reader = None
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), 2.0)

    async def discover_owner(
        self, conversation_id: str, *, host_id: str = LOCAL_HOST_ID
    ) -> str | None:
        """The clientId of the window owning ``conversation_id``, or None."""

        response = await self._request(
            "thread-owner-discovery",
            {"hostId": host_id, "conversationId": conversation_id},
        )
        if response.result_type == "error":
            if response.error == "no-client-found":
                return None
            raise DesktopIpcUnavailable(
                f"thread-owner-discovery failed: {response.error}"
            )
        return response.handled_by_client_id

    async def start_turn(
        self,
        conversation_id: str,
        *,
        owner_client_id: str,
        turn_request: dict[str, Any],
        context: dict[str, Any] | None = None,
    ) -> Any:
        """Ask the OWNER window to start a turn on its own thread."""

        response = await self._request(
            "thread-follower-start-turn",
            {
                "conversationId": conversation_id,
                "turnStart": {"request": turn_request, "context": context or {}},
            },
            target_client_id=owner_client_id,
        )
        if response.result_type != "success":
            raise DesktopIpcUnavailable(
                f"thread-follower-start-turn failed: {response.error}"
            )
        return response.result

    async def request_stream_snapshot(
        self,
        conversation_id: str,
        *,
        owner_client_id: str,
        host_id: str = LOCAL_HOST_ID,
        timeout: float | None = None,
    ) -> dict[str, Any] | None:
        """Ask the OWNER for its live conversation state snapshot.

        Mirrors the desktop's own follower handshake: announce following,
        request the following status, and read the owner's targeted
        ``thread-stream-state-changed`` snapshot broadcast (patches are
        skipped until a snapshot arrives). Returns ``conversationState``
        or ``None`` when no snapshot arrives in time -- callers fail
        closed on ``None``. Following is withdrawn before returning.
        """

        wait = self._timeout if timeout is None else timeout
        params = {"conversationId": conversation_id, "hostId": host_id}
        await self._broadcast(
            "thread-stream-following-changed",
            {**params, "following": True},
            target_client_ids=[owner_client_id],
        )
        try:
            await self._broadcast("thread-stream-following-status-requested", params)
            deadline = asyncio.get_running_loop().time() + wait
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return None
                try:
                    frame = await asyncio.wait_for(self._read_frame(), remaining)
                except (TimeoutError, DesktopIpcUnavailable):
                    return None
                if not self._is_owner_snapshot_for_me(
                    frame,
                    conversation_id=conversation_id,
                    owner_client_id=owner_client_id,
                    host_id=host_id,
                ):
                    continue
                change = (frame.get("params") or {}).get("change") or {}
                state = change.get("conversationState")
                return state if isinstance(state, dict) else None
        finally:
            with suppress(Exception):
                await self._broadcast(
                    "thread-stream-following-changed",
                    {**params, "following": False},
                    target_client_ids=[owner_client_id],
                )

    def _is_owner_snapshot_for_me(
        self,
        frame: dict[str, Any],
        *,
        conversation_id: str,
        owner_client_id: str,
        host_id: str,
    ) -> bool:
        """Sol correction 98ea8970: only the discovered OWNER's snapshot,
        addressed to this initialized client, for this conversation and
        host, is authoritative. Anything else -- a non-owner or stale
        client's state, an untargeted broadcast, another host, patches --
        is ignored until the bounded timeout."""

        if frame.get("type") != "broadcast":
            return False
        if frame.get("method") != "thread-stream-state-changed":
            return False
        if frame.get("sourceClientId") != owner_client_id:
            return False
        targets = frame.get("targetClientIds")
        if not isinstance(targets, list) or self.client_id not in targets:
            return False
        inner = frame.get("params") or {}
        if inner.get("conversationId") != conversation_id:
            return False
        if inner.get("hostId") != host_id:
            return False
        change = inner.get("change") or {}
        return change.get("type") == "snapshot"

    async def _broadcast(
        self,
        method: str,
        params: dict[str, Any],
        *,
        target_client_ids: list[str] | None = None,
    ) -> None:
        if self._writer is None:
            raise DesktopIpcUnavailable("desktop IPC client is not connected")
        message: dict[str, Any] = {
            "type": "broadcast",
            "method": method,
            "sourceClientId": self.client_id,
            "params": params,
            "version": BROADCAST_VERSIONS.get(method, 1),
        }
        if target_client_ids is not None:
            message["targetClientIds"] = target_client_ids
        payload = json.dumps(message).encode("utf-8")
        self._writer.write(struct.pack("<I", len(payload)) + payload)
        await self._writer.drain()

    async def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        version: int | None = -1,
        target_client_id: str | None = None,
    ) -> IpcResponse:
        if self._writer is None or self._reader is None:
            raise DesktopIpcUnavailable("desktop IPC client is not connected")
        request_id = str(uuid.uuid4())
        message: dict[str, Any] = {
            "type": "request",
            "requestId": request_id,
            "method": method,
            "params": params,
        }
        if version == -1:
            version = REQUEST_VERSIONS.get(method)
        if version is not None:
            message["version"] = version
        if target_client_id is not None:
            message["targetClientId"] = target_client_id
        if self.client_id is not None:
            message["sourceClientId"] = self.client_id
        payload = json.dumps(message).encode("utf-8")
        self._writer.write(struct.pack("<I", len(payload)) + payload)
        await self._writer.drain()
        while True:
            frame = await self._read_frame()
            if frame.get("type") != "response" or frame.get("requestId") != request_id:
                continue
            return IpcResponse(
                method=frame.get("method"),
                result_type=str(frame.get("resultType")),
                result=frame.get("result"),
                error=frame.get("error"),
                handled_by_client_id=frame.get("handledByClientId"),
            )

    async def _read_frame(self) -> dict[str, Any]:
        assert self._reader is not None
        try:
            header = await asyncio.wait_for(self._reader.readexactly(4), self._timeout)
            (length,) = struct.unpack("<I", header)
            if length == 0 or length > _MAX_FRAME:
                raise DesktopIpcUnavailable(
                    f"invalid desktop IPC frame length {length}"
                )
            body = await asyncio.wait_for(
                self._reader.readexactly(length), self._timeout
            )
        except (TimeoutError, asyncio.IncompleteReadError) as error:
            raise DesktopIpcUnavailable(
                f"desktop IPC connection ended: {error}"
            ) from error
        try:
            frame = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise DesktopIpcUnavailable("desktop IPC frame is not JSON") from error
        if not isinstance(frame, dict):
            raise DesktopIpcUnavailable("desktop IPC frame is not an object")
        return frame


def conversation_is_active(state: dict[str, Any]) -> bool:
    """The desktop's own activity rule for a conversation snapshot: a
    thread awaiting resume is active iff its runtime status is active;
    otherwise a thread with no turns is active iff it is resuming, and a
    thread with turns is active iff its last turn is ``inProgress``."""

    resume_state = state.get("resumeState")
    turns = state.get("turns")
    if not isinstance(turns, list):
        turns = []
    runtime = state.get("threadRuntimeStatus")
    runtime_type = runtime.get("type") if isinstance(runtime, dict) else None
    if resume_state == "needs_resume":
        return runtime_type == "active"
    if isinstance(runtime_type, str) and not turns:
        # Live snapshots carry the runtime status without the turn list
        # (observed 2026-09-03: ``{'type': 'idle'}``); it is authoritative.
        return runtime_type != "idle"
    if not turns:
        return resume_state == "resuming"
    last = turns[-1]
    return isinstance(last, dict) and last.get("status") == "inProgress"


@dataclass(frozen=True, slots=True)
class ThreadActivity:
    owner_client_id: str | None
    active: bool | None  # None: no authoritative snapshot -> fail closed


@dataclass(frozen=True, slots=True)
class OwnerThreadIdentity:
    """Identity and activity from the exact desktop owner's snapshot."""

    owner_client_id: str | None
    active: bool | None
    thread_id: str | None
    model: str | None
    provider: str | None


@dataclass(frozen=True, slots=True)
class TranscriptItem:
    """One item of one turn as the owning window's snapshot records it
    (INFRA-316). ``text`` is the COMPLETE concatenated text content of a
    ``userMessage`` (``None`` when the item carries none)."""

    item_id: str | None
    kind: str | None
    text: str | None


@dataclass(frozen=True, slots=True)
class TranscriptTurn:
    """One turn of the owning window's transcript (INFRA-316), whatever
    entity key it is stored under. ``started_at`` is the turn's own
    ``turnStartedAtMs`` as an aware ISO-8601 instant, ``None`` when
    missing or uninterpretable."""

    turn_id: str
    thread_id: str | None
    status: str | None
    started_at: str | None
    items: tuple[TranscriptItem, ...]


@dataclass(frozen=True, slots=True)
class ThreadTranscript:
    """The owning window's authoritative transcript of one thread
    (INFRA-316), read through the managed Desktop-owner adapter.
    ``newest_loaded`` is True only when the snapshot's history reports
    its newer edge exhausted -- the loaded tail includes the newest
    turns -- so presence of a turn can be asserted authoritatively;
    the older edge may still be paginated, which never matters for a
    presence proof and is never read as absence."""

    thread_id: str
    owner_client_id: str
    newest_loaded: bool
    turns: tuple[TranscriptTurn, ...]
    #: INFRA-317: the snapshot's ``threadRuntimeStatus.type`` (``"idle"``
    #: / ``"active"`` / ...), ``None`` when absent or not a string.
    runtime_status: str | None = None
    #: INFRA-317: the complete text of every request currently queued on
    #: the task (the snapshot's top-level ``requests``), and whether that
    #: listing could be read at all -- an unreadable queue is uncertainty.
    queued_texts: tuple[str, ...] = ()
    queue_verifiable: bool = True
    #: INFRA-380: entity keys of desktop-local optimistic turns
    #: (``tail:<n>:local:<uuid>``) whose ``turnId`` was null/empty and
    #: which carried no items -- a transient, unattributable entry, not
    #: a malformed snapshot. Never delivery proof by itself; a later
    #: slice reads this to distinguish a stale local entry from a real
    #: parse failure. Empty when the snapshot had none.
    unidentified_entries: tuple[str, ...] = ()


_TURN_START_MS_FIELDS = ("turnStartedAtMs",)


def _ms_to_iso(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(float(value) / 1000.0, UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _transcript_item(record: object) -> TranscriptItem | None:
    if not isinstance(record, dict):
        return None
    kind = record.get("type")
    item_id = record.get("id")
    text: str | None = None
    if kind == "userMessage":
        content = record.get("content")
        if not isinstance(content, list):
            return None
        parts: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                return None
            if part.get("type") != "text":
                continue
            piece = part.get("text")
            if not isinstance(piece, str):
                return None
            parts.append(piece)
        text = "".join(parts)
    return TranscriptItem(
        item_id=item_id if isinstance(item_id, str) else None,
        kind=kind if isinstance(kind, str) else None,
        text=text,
    )


_LOCAL_TAIL_KEY = re.compile(r"^tail:\d+:local:(.+)$")


def _is_local_tail_key(key: object) -> bool:
    """Whether ``key`` is a desktop-local optimistic turn's entity key
    (``tail:<n>:local:<uuid>``), the only key shape that ever carries an
    unattributable id-less entry (INFRA-380).

    INFRA-380 (P6, correction 0aa2ab24): the trailing suffix must be a
    genuine UUID (validated with :class:`uuid.UUID`) -- the documented
    native grammar for this key shape. A malformed suffix (e.g.
    ``tail:3:local:not-a-uuid``) is never this narrow leniency's shape;
    it falls straight through to the ordinary id-less-entry FATAL path
    in :func:`parse_thread_transcript`, exactly like an id-less entry
    under any other key."""

    if not isinstance(key, str):
        return False
    match = _LOCAL_TAIL_KEY.match(key)
    if match is None:
        return False
    try:
        uuid.UUID(match.group(1))
    except (ValueError, AttributeError, TypeError):
        return False
    return True


def _transcript_turn(record: object) -> TranscriptTurn | None:
    if not isinstance(record, dict):
        return None
    turn_id = record.get("turnId")
    if not isinstance(turn_id, str) or not turn_id:
        return None
    params = record.get("params")
    thread_id = params.get("threadId") if isinstance(params, dict) else None
    status = record.get("status")
    raw_items = record.get("items")
    items: list[TranscriptItem] = []
    if raw_items is not None:
        if not isinstance(raw_items, list):
            return None
        for raw in raw_items:
            item = _transcript_item(raw)
            if item is None:
                return None
            items.append(item)
    return TranscriptTurn(
        turn_id=turn_id,
        thread_id=thread_id if isinstance(thread_id, str) else None,
        status=status if isinstance(status, str) else None,
        started_at=_ms_to_iso(record.get("turnStartedAtMs")),
        items=tuple(items),
    )


def parse_thread_transcript(
    state: dict[str, Any], *, owner_client_id: str
) -> ThreadTranscript | None:
    """Parse the owning window's ``conversationState`` snapshot into a
    :class:`ThreadTranscript` (INFRA-316), or ``None`` when its shape is
    not the one the desktop publishes (observed 2026-09-12): the
    transcript lives in ``turnHistory.history.entitiesByKey`` whose
    values are turn records -- keyed ``turn:<id>`` for paginated
    history and ``tail:<n>:local:<uuid>`` for locally started turns --
    each carrying ``turnId``, ``status``, ``turnStartedAtMs``,
    ``params.threadId`` and ``items``. The newer edge is exhausted when
    every island's ``newerBoundary.status`` is ``"exhausted"``. Any
    malformed turn or item makes the whole read unverifiable, with one
    narrow exception (INFRA-380): a ``tail:<n>:local:<uuid>`` entry
    whose ``turnId`` is null/empty and which carries no items is a
    transient desktop-local optimistic entry, not a malformed turn --
    it is recorded in ``unidentified_entries`` by its entity key and
    excluded from ``turns``, never treated as fatal. The same key WITH
    items, or an id-less entry under any other key shape, is still
    fatal."""

    thread_id = state.get("id")
    if not isinstance(thread_id, str) or not thread_id:
        return None
    history_wrapper = state.get("turnHistory")
    if not isinstance(history_wrapper, dict):
        return None
    history = history_wrapper.get("history")
    if not isinstance(history, dict):
        return None
    entities = history.get("entitiesByKey")
    if not isinstance(entities, dict):
        return None
    islands = history.get("islands")
    if not isinstance(islands, list) or not islands:
        return None
    newest_loaded = True
    for island in islands:
        if not isinstance(island, dict):
            return None
        newer = island.get("newerBoundary")
        if not isinstance(newer, dict) or newer.get("status") != "exhausted":
            newest_loaded = False
    turns: list[TranscriptTurn] = []
    unidentified_entries: list[str] = []
    for key, record in entities.items():
        if not isinstance(record, dict):
            return None
        turn_id = record.get("turnId")
        turn_id_present = isinstance(turn_id, str) and bool(turn_id)
        if not turn_id_present and _is_local_tail_key(key):
            raw_items = record.get("items")
            if raw_items is None:
                has_items = False
            elif isinstance(raw_items, list):
                has_items = len(raw_items) > 0
            else:
                return None  # malformed items shape -- still fatal
            if not has_items:
                unidentified_entries.append(key)
                continue
            return None  # id-less entry WITH items -- still fatal
        turn = _transcript_turn(record)
        if turn is None:
            return None
        turns.append(turn)
    runtime = state.get("threadRuntimeStatus")
    runtime_type = runtime.get("type") if isinstance(runtime, dict) else None
    queued_texts, queue_verifiable = _queued_request_texts(state.get("requests"))
    return ThreadTranscript(
        thread_id=thread_id,
        owner_client_id=owner_client_id,
        newest_loaded=newest_loaded,
        turns=tuple(turns),
        runtime_status=runtime_type if isinstance(runtime_type, str) else None,
        queued_texts=queued_texts,
        queue_verifiable=queue_verifiable,
        unidentified_entries=tuple(unidentified_entries),
    )


def _queued_request_texts(requests: object) -> tuple[tuple[str, ...], bool]:
    """The complete text of each queued request in the snapshot's
    top-level ``requests`` (INFRA-317). Only an EXPLICIT listing is
    evidence: an explicit empty list is an authoritative empty queue; a
    missing or null listing, a non-list, or any entry whose text cannot
    be read makes the queue unverifiable (``(…, False)``) -- never
    silently empty (Sol 44fdc2ba / a22a76f5 C07)."""

    if not isinstance(requests, list):
        return (), False
    texts: list[str] = []
    for request in requests:
        if not isinstance(request, dict):
            return (), False
        nested = request.get("request")
        body = nested if isinstance(nested, dict) else request
        inputs = body.get("input")
        if not isinstance(inputs, list):
            return (), False
        parts: list[str] = []
        for part in inputs:
            if not isinstance(part, dict):
                return (), False
            if part.get("type") != "text":
                # Only text parts are a proven, supported representation
                # of queued input; a missing or unknown part type cannot
                # establish what the request carries, so the queue is
                # unverifiable -- never silently skipped (Sol 8a318b17 C07).
                return (), False
            piece = part.get("text")
            if not isinstance(piece, str):
                return (), False
            parts.append(piece)
        texts.append("".join(parts))
    return tuple(texts), True


@dataclass(frozen=True, slots=True)
class OwnerStartOutcome:
    started: bool
    owner_client_id: str | None
    reason: str
    #: INFRA-301 (Sol C05): ``True`` only for an AUTHORITATIVE refusal --
    #: the owner discovery itself proved no desktop window owns the
    #: thread, so no turn can have been started from this request. A
    #: lost/failed transport response (``owner_start_failed``) is NOT a
    #: refusal: the owner may have accepted the turn before the response
    #: was lost, so callers must reconcile rather than resend.
    refused: bool = False


class OwnerTurnStarter:
    """Start one Sol turn through the desktop window that OWNS the thread.

    Composes, over one bounded connection: ``initialize`` ->
    ``thread-owner-discovery`` (fail closed when no window owns the
    thread) -> owner-routed ``thread-follower-start-turn`` carrying the
    wake envelope as the user message. The owner applies the thread's
    own persisted permissions (``useAppServerPermissionDefault``), so the
    turn runs under the policy Hermes set on the thread and belongs to
    the desktop app; this client disconnecting cannot interrupt it.
    """

    def __init__(
        self,
        socket_path: Path,
        *,
        cwd_for_thread: Any = None,
        host_id: str = LOCAL_HOST_ID,
        timeout: float = 15.0,
        client_factory: Any = None,
        register_owner: Any = None,
        owner_wait_seconds: float = 12.0,
    ) -> None:
        self._socket_path = socket_path
        self._cwd_for_thread = cwd_for_thread
        self._host_id = host_id
        self._timeout = timeout
        self._client_factory = client_factory or (
            lambda: DesktopIpcClient(socket_path, timeout=timeout)
        )
        # When no window owns the thread yet, ``open -g codex://threads/<id>``
        # makes the desktop app register as its owner without taking focus
        # (operator-proven 2026-09-03); discovery is then retried, bounded.
        self._register_owner = register_owner or open_thread_in_desktop
        self._owner_wait_seconds = owner_wait_seconds

    async def discover_owner(
        self, thread_id: str, *, register: bool = True
    ) -> str | None:
        """The desktop window owning ``thread_id``, optionally registering
        it in the background first when none owns it yet (``register=
        True``, every existing caller's own default, unchanged) -- one
        bounded connection, no App Server, no turn.

        ``register=False`` (INFRA-380 P2, correction 0aa2ab24) is a pure
        read: an unowned thread answers ``None`` immediately, with no
        desktop process spawned, no deep link opened, and no owner ever
        registered -- the shape channel-scoped recovery's own pre-refresh
        inactivity proof needs, since calling this FOR an unowned thread
        must never itself create the very ownership the proof exists to
        find.
        """

        client = self._client_factory()
        try:
            await client.connect()
            owner = await client.discover_owner(thread_id, host_id=self._host_id)
            if owner is None and register:
                owner = await self._register_and_rediscover(client, thread_id)
            return owner
        except DesktopIpcUnavailable:
            return None
        finally:
            await client.close()

    async def thread_activity(
        self,
        thread_id: str,
        *,
        register: bool = True,
        owner_client_id: str | None = None,
    ) -> ThreadActivity:
        """Owner-routed activity proof (Sol 32f98837): the owning window's
        live snapshot decides whether the exact thread has a turn in
        progress. Owner existence alone proves nothing; no snapshot means
        ``active=None`` and callers fail closed.

        ``register``/``owner_client_id`` (INFRA-380 P2, correction
        0aa2ab24): ``register=False`` never registers a not-yet-owned
        thread (see :meth:`discover_owner`) -- an unowned thread answers
        ``ThreadActivity(owner_client_id=None, active=None)`` with ZERO
        desktop effects, exactly the ``"uncertain"`` shape every caller
        already fails closed on. ``owner_client_id``, when given, is
        used AS-IS -- no discovery round trip at all -- so a caller that
        already discovered the owner (to PIN that same identity across
        this activity check and a companion :meth:`thread_transcript`
        read) reads both off one exact identity rather than two
        independent, and possibly divergent, discoveries.
        """

        client = self._client_factory()
        try:
            await client.connect()
            owner = owner_client_id
            if owner is None:
                owner = await client.discover_owner(thread_id, host_id=self._host_id)
                if owner is None and register:
                    owner = await self._register_and_rediscover(client, thread_id)
            if owner is None:
                return ThreadActivity(owner_client_id=None, active=None)
            state = await client.request_stream_snapshot(
                thread_id, owner_client_id=owner, host_id=self._host_id
            )
            if state is None:
                return ThreadActivity(owner_client_id=owner, active=None)
            return ThreadActivity(
                owner_client_id=owner, active=conversation_is_active(state)
            )
        except DesktopIpcUnavailable:
            return ThreadActivity(owner_client_id=None, active=None)
        finally:
            await client.close()

    async def thread_identity(self, thread_id: str) -> OwnerThreadIdentity:
        """Read exact task identity from the desktop window that owns it.

        The owner snapshot uses ``latestModel`` and ``modelProvider`` for the
        same identity that standalone App Server ``thread/read`` exposes as
        ``model`` and ``modelProvider``. Missing, foreign, or unowned snapshots
        stay explicitly unproven.
        """

        client = self._client_factory()
        try:
            await client.connect()
            owner = await client.discover_owner(thread_id, host_id=self._host_id)
            if owner is None:
                owner = await self._register_and_rediscover(client, thread_id)
            if owner is None:
                return OwnerThreadIdentity(None, None, None, None, None)
            state = await client.request_stream_snapshot(
                thread_id, owner_client_id=owner, host_id=self._host_id
            )
            if state is None:
                return OwnerThreadIdentity(owner, None, None, None, None)
            observed_thread = state.get("id")
            model = state.get("latestModel")
            provider = state.get("modelProvider")
            return OwnerThreadIdentity(
                owner_client_id=owner,
                active=conversation_is_active(state),
                thread_id=observed_thread if isinstance(observed_thread, str) else None,
                model=model if isinstance(model, str) else None,
                provider=provider if isinstance(provider, str) else None,
            )
        except DesktopIpcUnavailable:
            return OwnerThreadIdentity(None, None, None, None, None)
        finally:
            await client.close()

    async def thread_transcript(
        self, thread_id: str, *, owner_client_id: str | None = None
    ) -> ThreadTranscript | None:
        """The owning window's authoritative transcript of ``thread_id``
        (INFRA-316), read exactly like :meth:`thread_activity` -- the
        discovered owner's targeted snapshot, never a registration side
        effect (an unowned thread is ``None``, not opened) -- and parsed
        by :func:`parse_thread_transcript`. ``None`` means no
        authoritative evidence; callers fail closed.

        ``owner_client_id`` (INFRA-380 P2, correction 0aa2ab24), when
        given, is used AS-IS instead of discovering the owner again --
        the pinned-owner companion to :meth:`thread_activity`'s own
        parameter, so channel-scoped recovery's pre-refresh proof reads
        its activity and transcript checks off the exact SAME
        discovered owner rather than two independent discoveries that
        could, in principle, diverge.
        """

        client = self._client_factory()
        try:
            await client.connect()
            owner = owner_client_id
            if owner is None:
                owner = await client.discover_owner(thread_id, host_id=self._host_id)
            if owner is None:
                return None
            state = await client.request_stream_snapshot(
                thread_id, owner_client_id=owner, host_id=self._host_id
            )
            if state is None:
                return None
            return parse_thread_transcript(state, owner_client_id=owner)
        except DesktopIpcUnavailable:
            return None
        finally:
            await client.close()

    async def start(
        self, thread_id: str, message: str, *, cwd: str | None = None
    ) -> OwnerStartOutcome:
        client = self._client_factory()
        try:
            await client.connect()
            resolved_cwd = cwd
            if resolved_cwd is None and self._cwd_for_thread is not None:
                resolved_cwd = self._cwd_for_thread(thread_id)
            owner = await client.discover_owner(thread_id, host_id=self._host_id)
            if owner is None:
                owner = await self._register_and_rediscover(
                    client, thread_id, cwd=resolved_cwd
                )
            if owner is None:
                return OwnerStartOutcome(
                    started=False,
                    owner_client_id=None,
                    reason="owner_not_found: no desktop window owns the thread",
                    refused=True,
                )
            request: dict[str, Any] = {
                "threadId": thread_id,
                "input": [{"type": "text", "text": message, "text_elements": []}],
            }
            if resolved_cwd is not None:
                request["cwd"] = str(resolved_cwd)
            await client.start_turn(
                thread_id,
                owner_client_id=owner,
                turn_request=request,
                context={
                    "useAppServerPermissionDefault": True,
                    "usePermissionSelection": False,
                    "inheritThreadSettings": True,
                    "attachments": [],
                    "commentAttachments": [],
                    "mcpAppModelContextAttachments": [],
                    "localTurnMetadata": None,
                },
            )
            return OwnerStartOutcome(
                started=True, owner_client_id=owner, reason="owner_started"
            )
        except DesktopIpcUnavailable as error:
            return OwnerStartOutcome(
                started=False,
                owner_client_id=None,
                reason=f"owner_start_failed: {error}",
            )
        finally:
            await client.close()

    async def _register_and_rediscover(
        self, client: DesktopIpcClient, thread_id: str, *, cwd: str | None = None
    ) -> str | None:
        try:
            await self._register_owner(thread_id, cwd=cwd)
        except Exception:
            return None
        deadline = asyncio.get_running_loop().time() + self._owner_wait_seconds
        while True:
            owner = await client.discover_owner(thread_id, host_id=self._host_id)
            if owner is not None or asyncio.get_running_loop().time() >= deadline:
                return owner
            await asyncio.sleep(0.5)


async def open_thread_in_desktop(
    thread_id: str,
    *,
    cwd: str | None = None,
    owner_known: bool = False,
    process_factory: Any = asyncio.create_subprocess_exec,
    app_bundle: Path | None = None,
    read_bundle_identifier: Callable[[Path], str | None] = _default_bundle_identifier,
) -> None:
    """Open ``thread_id`` in its own Codex window, then let IPC prove ownership.

    A ``codex://threads`` deep link only navigates the app's current primary
    window. An unowned second-project Merger therefore opens its workspace
    through the installed Codex CLI first; bounded owner rediscovery remains
    the authoritative proof that the intended thread actually attached.

    INFRA-187: on this host both ``/Applications/ChatGPT.app`` and
    ``/Applications/Codex.app`` register the ``com.openai.codex`` bundle
    id, so ``open -g codex://threads/<id>`` (no ``-a``) let LaunchServices
    resolve the URL to ChatGPT.app and the owner was never found. The
    deep link is now opened with an explicit, verified bundle path
    (``open -g -a <bundle> codex://threads/<id>``) -- never by bundle id
    or a bare URL -- so a second registered app can never be resolved
    instead, and a missing/mismatched bundle fails closed before any
    process is launched.

    INFRA-380 (F7): a caller that already knows a window OWNS
    ``thread_id`` -- e.g. channel-scoped owner-snapshot recovery, which
    only ever reaches here after proving inactivity through that exact
    owner -- passes ``owner_known=True`` to skip spawning an entirely
    new window: unnecessary for a thread that already has one, and
    itself a way ownership could shift onto the new window instead of
    refreshing the intended one. The default (``False``, every other
    existing caller unchanged, including ``OwnerTurnStarter``'s own
    registration of a not-yet-owned thread) keeps spawning the new
    window first exactly as before, since that IS how an unowned
    thread's first window gets created.
    """

    bundle = _resolve_codex_app_bundle(
        app_bundle, read_bundle_identifier=read_bundle_identifier
    )
    if not owner_known:
        process = await process_factory(
            CODEX_DESKTOP_CLI, "app", cwd or str(Path.cwd())
        )
        code = await asyncio.wait_for(process.wait(), 10.0)
        if code != 0:
            raise DesktopIpcUnavailable(f"new Codex window exited with {code}")

    process = await process_factory(
        "/usr/bin/open", "-g", "-a", str(bundle), f"codex://threads/{thread_id}"
    )
    code = await asyncio.wait_for(process.wait(), 10.0)
    if code != 0:
        raise DesktopIpcUnavailable(f"open codex://threads exited with {code}")
