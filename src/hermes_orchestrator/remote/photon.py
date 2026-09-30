"""Photon (messaging) command authorization, thin over the remote path
(INFRA-178).

The gateway adds no parallel authorization stack and no new intents: a
Photon command is parsed from a closed ASCII grammar into exactly the same
:class:`~hermes_orchestrator.remote.commands.RemoteCommand` the console and
API surfaces build, then prepared and confirmed through the existing
:class:`~hermes_orchestrator.remote.commands.ConfirmationService` — the same
phrase, 120-second expiry, idempotency, executor path, and audit trail apply
unchanged. Only the operator's one-to-one conversation may reach this path:
group threads, telemetry-enabled clients, and any sender other than the
Keychain-allowlisted operator number are refused before the message is even
parsed, with a single neutral reply that never reveals the grammar. The
operator's phone number itself is never held in memory beyond the HMAC
digest computed from it at startup, and never appears in a log, an audit
payload, or a reply.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.remote.auth import SecretStore
from hermes_orchestrator.remote.commands import (
    CONFIRMATION_LIFETIME,
    ConfirmationExpired,
    ConfirmationReplayed,
    ConfirmationService,
    ExecutionUnresolved,
    IdempotencyKeyConflict,
    IncompatibleTarget,
    IntentDenied,
    InvalidParameters,
    PhraseMismatch,
    RemoteCommand,
    RemoteCommandError,
    UnknownConfirmation,
    UnknownTarget,
    UnsupportedIntent,
)
from hermes_orchestrator.remote.policy import RemoteIntent
from hermes_orchestrator.remote.views import FORBIDDEN_VALUE_TERMS

# The distinct Keychain service for the Photon allowlist: never shared with,
# or derived from, the remote console's own credential service.
PHOTON_SERVICE = "hermes-orchestrator-photon"
OPERATOR_NUMBER_ACCOUNT = "operator-number"
SENDER_SIGNING_ACCOUNT = "sender-signing"

# INFRA-237: every reply must read on an Apple Watch. The bound is small,
# truncation happens only at a line boundary (a field is never cut in
# half), and nothing a Watch cannot act on -- links, correlation ids,
# anything that would have to be copied -- is ever composed into a reply.
REPLY_MAX_LENGTH = 300
COMMAND_NOT_RECOGNIZED = "command_not_recognized"
COMMANDS_DISABLED = "commands_disabled"
INSTRUCTION_INVALID = "instruction_invalid"
UNKNOWN_PROJECT = "unknown_project"
NOT_WIRED = "not_wired"
NOT_AUTHORIZED_REPLY = "Not authorized."
COMMAND_NOT_RECOGNIZED_REPLY = "Command not recognized. Send help for the command list."
INSTRUCTION_INVALID_REPLY = "Instruction invalid: send 1-600 printable characters."
NOT_WIRED_REPLY = "Detailed status is not wired on this gateway."
# The notifications-first rollout (design: "Add Photon notifications before
# enabling Photon commands"): while commands are disabled the authorized
# operator learns only that, never the grammar.
COMMANDS_DISABLED_REPLY = "Commands are not enabled yet."
_CONSOLE_SUFFIX = "Use the operations console for full detail."
_REDACTED_REPLY_TEXT = (
    "Reply withheld: it would have disclosed a restricted value. "
    "Use the operations console."
)

# INFRA-250: the compact grammar reference `help` renders. Kept as a single
# line (one command per clause, `|`-separated) so it always fits well under
# REPLY_MAX_LENGTH with no truncation and no console-detail suffix.
HELP_TEXT = (
    "status | status PROJECT [agents|work|blockers|outcomes|reviews] | "
    "detail PROJECT [TOPIC] [PAGE] | queue ISSUE PROJECT 1-4 | "
    "pause/resume PROJECT | retry ISSUE | reprioritize ISSUE 1-4 | "
    "approve-stall/checkpoint/cleanup PROJECT | orchestrator PROJECT <instruction>"
)

_ALLOWED_TEXT = re.compile(r"^[A-Za-z0-9 _./-]+$")
_ISSUE_PATTERN = re.compile(r"^[A-Z][A-Z0-9]+-[0-9]+$")
_PROJECT_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
_PRIORITY_PATTERN = re.compile(r"^[1-4]$")
_PAGE_PATTERN = re.compile(r"^[1-9][0-9]*$")
_STATUS_TOPICS = frozenset({"agents", "work", "blockers", "outcomes", "reviews"})
# Every control character except newline (0x0a); newline is the only one an
# operator's free-text instruction may carry.
_INSTRUCTION_DISALLOWED = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")
_INSTRUCTION_MAX_LENGTH = 600
_ORCHESTRATOR_PREFIX = "orchestrator "

# Mirrors remote/api.py's _SERVICE_ERRORS third column exactly, so the same
# reason code names the same failure on every remote surface.
_ERROR_CODES: dict[type[RemoteCommandError], str] = {
    UnknownTarget: "unknown_target",
    UnknownConfirmation: "unknown_confirmation",
    PhraseMismatch: "phrase_mismatch",
    ConfirmationExpired: "confirmation_expired",
    ConfirmationReplayed: "confirmation_replayed",
    IntentDenied: "forbidden_intent",
    UnsupportedIntent: "unsupported_intent",
    IncompatibleTarget: "incompatible_target",
    InvalidParameters: "invalid_parameters",
    ExecutionUnresolved: "execution_unresolved",
    IdempotencyKeyConflict: "idempotency_key_conflict",
}


class PhotonStartupRefused(Exception):
    """Startup refused: telemetry is on, or the allowlist is unconfigured."""


def _normalize_sender(raw: str) -> str:
    """E.164-ish normalization: digits only, with a leading ``+``."""

    digits = "".join(character for character in raw if character.isdigit())
    if not digits:
        raise ValueError("sender has no digits")
    return f"+{digits}"


def _sender_hmac(key: bytes, normalized: str) -> str:
    return hmac.new(key, normalized.encode(), "sha256").hexdigest()


@dataclass(frozen=True, slots=True)
class PhotonEnvelope:
    """One inbound Photon message, exactly as the transport delivered it."""

    message_id: str
    sender: str
    is_group: bool
    telemetry_enabled: bool
    text: str
    received_at: datetime


@dataclass(frozen=True, slots=True)
class PhotonReply:
    """A screened, length-bounded reply plus its machine-readable code."""

    text: str
    code: str


@dataclass(frozen=True, slots=True)
class ParsedCommand:
    """One grammar match, already shaped as a RemoteCommand's pieces."""

    intent: RemoteIntent
    target: str | None
    parameters: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ParseFailure:
    """The message did not match the closed grammar; a static code only."""

    code: str


@dataclass(frozen=True, slots=True)
class _CachedPending:
    """The last prepared confirmation for one session, held for phrase match."""

    confirmation_id: str
    phrase: str


class PhotonAllowlist:
    """Holds only an HMAC of the allowlisted operator number, never the number.

    Both the number and the signing secret are read once, from the same
    distinct Keychain service, at construction time. Any failure to read
    either leaves the allowlist unconfigured — the fail-closed state that
    :meth:`PhotonPolicy.verify_startup` refuses to start against.
    """

    def __init__(self, *, keychain: SecretStore) -> None:
        self._signing_key: bytes | None = None
        self._operator_hmac: str | None = None
        try:
            number = keychain.read(PHOTON_SERVICE, OPERATOR_NUMBER_ACCOUNT)
            signing = keychain.read(PHOTON_SERVICE, SENDER_SIGNING_ACCOUNT)
        except Exception:
            return
        try:
            normalized = _normalize_sender(number)
        except ValueError:
            return
        self._signing_key = signing.encode()
        self._operator_hmac = _sender_hmac(self._signing_key, normalized)

    @property
    def configured(self) -> bool:
        return self._operator_hmac is not None

    def matches(self, sender: str) -> bool:
        if self._signing_key is None or self._operator_hmac is None:
            return False
        try:
            normalized = _normalize_sender(sender)
        except ValueError:
            return False
        candidate = _sender_hmac(self._signing_key, normalized)
        return hmac.compare_digest(candidate.encode(), self._operator_hmac.encode())

    def session_id(self, sender: str) -> str:
        if self._signing_key is None:
            raise PhotonStartupRefused("allowlist_not_configured")
        digest = _sender_hmac(self._signing_key, _normalize_sender(sender))
        return f"photon:{digest[:32]}"


@dataclass(frozen=True, slots=True)
class PhotonAuthorization:
    """The outcome of authorizing one envelope, before any parsing."""

    allowed: bool
    session_id: str | None
    reason: str


class PhotonPolicy:
    """Deny-by-default envelope gate: telemetry, group, then allowlist."""

    def __init__(self, *, allowlist: PhotonAllowlist) -> None:
        self._allowlist = allowlist

    def authorize(self, envelope: PhotonEnvelope) -> PhotonAuthorization:
        if envelope.telemetry_enabled:
            return PhotonAuthorization(False, None, "telemetry_enabled")
        if envelope.is_group:
            return PhotonAuthorization(False, None, "groups_not_allowed")
        if not self._allowlist.matches(envelope.sender):
            return PhotonAuthorization(False, None, "sender_not_allowed")
        return PhotonAuthorization(
            True, self._allowlist.session_id(envelope.sender), "authorized"
        )

    def verify_startup(self, *, telemetry_enabled: bool) -> None:
        """Refuse to start rather than accept messages under an unsafe setup."""

        if telemetry_enabled:
            raise PhotonStartupRefused("telemetry_enabled")
        if not self._allowlist.configured:
            raise PhotonStartupRefused("allowlist_not_configured")


class PhotonCommandParser:
    """The closed, exact-token, ASCII-only Photon grammar."""

    def parse(self, text: str) -> ParsedCommand | ParseFailure:
        # INFRA-179 live retest (2026-09-06): iMessage capitalises the
        # first letter, so the operator's ``Status`` was refused. Only the
        # read-only status word tolerates case and surrounding whitespace;
        # every mutating command keeps the exact closed grammar so
        # dictation drift can never confirm or prepare one.
        if text.strip().lower() == "status":
            return ParsedCommand(RemoteIntent.STATUS, None, {})
        # INFRA-250: `orchestrator PROJECT <instruction>` is the one command
        # whose tail is free operator text, so it must be recognized (by its
        # exact-lowercase head) and parsed *before* `_ALLOWED_TEXT` would
        # reject that text outright. The blanket ASCII-token restriction is
        # never weakened for any other command.
        if text.startswith(_ORCHESTRATOR_PREFIX):
            return self._parse_orchestrator(text)
        if not _ALLOWED_TEXT.fullmatch(text):
            return ParseFailure(COMMAND_NOT_RECOGNIZED)
        tokens = text.split(" ")
        if any(not token for token in tokens):
            return ParseFailure(COMMAND_NOT_RECOGNIZED)
        head, *rest = tokens
        lowered_head = head.lower()
        # help and the project-scoped status/detail views are read-only
        # discovery aids, so — like bare ``status`` — they tolerate the
        # dictation-driven capitalisation an iMessage client applies.
        if lowered_head == "help" and not rest:
            return ParsedCommand(RemoteIntent.HELP, None, {})
        if head == "status" and not rest:
            return ParsedCommand(RemoteIntent.STATUS, None, {})
        if lowered_head == "status" and rest:
            return self._status_project(rest)
        if lowered_head == "detail" and rest:
            return self._detail(rest)
        if head == "queue" and len(rest) == 3:
            issue, project, priority = rest
            if (
                _ISSUE_PATTERN.fullmatch(issue)
                and _PROJECT_PATTERN.fullmatch(project)
                and _PRIORITY_PATTERN.fullmatch(priority)
            ):
                return ParsedCommand(
                    RemoteIntent.QUEUE_ISSUE,
                    f"project:{project}",
                    {"issue_id": issue, "priority": int(priority)},
                )
            return ParseFailure(COMMAND_NOT_RECOGNIZED)
        if head == "pause" and len(rest) == 1:
            return self._project_command(RemoteIntent.PAUSE, rest[0])
        if head == "resume" and len(rest) == 1:
            return self._project_command(RemoteIntent.RESUME, rest[0])
        if head == "retry" and len(rest) == 1:
            return self._issue_command(RemoteIntent.RETRY, rest[0])
        if head == "reprioritize" and len(rest) == 2:
            issue, priority = rest
            if _ISSUE_PATTERN.fullmatch(issue) and _PRIORITY_PATTERN.fullmatch(
                priority
            ):
                return ParsedCommand(
                    RemoteIntent.REPRIORITIZE,
                    f"issue:{issue}",
                    {"priority": int(priority)},
                )
            return ParseFailure(COMMAND_NOT_RECOGNIZED)
        if head == "approve-stall" and len(rest) == 1:
            return self._project_command(RemoteIntent.APPROVE_STALL, rest[0])
        if head == "checkpoint" and len(rest) == 1:
            return self._project_command(RemoteIntent.REQUEST_CHECKPOINT, rest[0])
        if head == "cleanup" and len(rest) == 1:
            return self._project_command(RemoteIntent.REQUEST_CLEANUP, rest[0])
        return ParseFailure(COMMAND_NOT_RECOGNIZED)

    @staticmethod
    def _project_command(
        intent: RemoteIntent, project: str
    ) -> ParsedCommand | ParseFailure:
        if not _PROJECT_PATTERN.fullmatch(project):
            return ParseFailure(COMMAND_NOT_RECOGNIZED)
        return ParsedCommand(intent, f"project:{project}", {})

    @staticmethod
    def _issue_command(
        intent: RemoteIntent, issue: str
    ) -> ParsedCommand | ParseFailure:
        if not _ISSUE_PATTERN.fullmatch(issue):
            return ParseFailure(COMMAND_NOT_RECOGNIZED)
        return ParsedCommand(intent, f"issue:{issue}", {})

    @staticmethod
    def _status_project(rest: list[str]) -> ParsedCommand | ParseFailure:
        if len(rest) not in (1, 2):
            return ParseFailure(COMMAND_NOT_RECOGNIZED)
        project = rest[0].lower()
        if not _PROJECT_PATTERN.fullmatch(project):
            return ParseFailure(COMMAND_NOT_RECOGNIZED)
        topic: str | None = None
        if len(rest) == 2:
            topic = rest[1].lower()
            if topic not in _STATUS_TOPICS:
                return ParseFailure(COMMAND_NOT_RECOGNIZED)
        return ParsedCommand(
            RemoteIntent.STATUS_PROJECT, project, {"topic": topic}
        )

    @staticmethod
    def _detail(rest: list[str]) -> ParsedCommand | ParseFailure:
        if not rest or len(rest) > 3:
            return ParseFailure(COMMAND_NOT_RECOGNIZED)
        project = rest[0].lower()
        if not _PROJECT_PATTERN.fullmatch(project):
            return ParseFailure(COMMAND_NOT_RECOGNIZED)
        topic: str | None = None
        page = 1
        remainder = rest[1:]
        if len(remainder) == 1:
            token = remainder[0].lower()
            if token in _STATUS_TOPICS:
                topic = token
            elif _PAGE_PATTERN.fullmatch(token):
                page = int(token)
            else:
                return ParseFailure(COMMAND_NOT_RECOGNIZED)
        elif len(remainder) == 2:
            topic_token, page_token = remainder
            topic = topic_token.lower()
            if topic not in _STATUS_TOPICS or not _PAGE_PATTERN.fullmatch(
                page_token
            ):
                return ParseFailure(COMMAND_NOT_RECOGNIZED)
            page = int(page_token)
        return ParsedCommand(
            RemoteIntent.DETAIL, project, {"topic": topic, "page": page}
        )

    @staticmethod
    def _instruction_invalid(instruction: str) -> bool:
        if not (1 <= len(instruction) <= _INSTRUCTION_MAX_LENGTH):
            return True
        return bool(_INSTRUCTION_DISALLOWED.search(instruction))

    def _parse_orchestrator(self, text: str) -> ParsedCommand | ParseFailure:
        remainder = text[len(_ORCHESTRATOR_PREFIX) :]
        head, _, tail = remainder.partition(" ")
        project = head.lower()
        if not project or not _PROJECT_PATTERN.fullmatch(project):
            return ParseFailure(COMMAND_NOT_RECOGNIZED)
        # The remainder of the ORIGINAL text after the project token: inner
        # spacing is preserved verbatim, only the outer ends are stripped.
        instruction = tail.strip()
        if self._instruction_invalid(instruction):
            return ParseFailure(INSTRUCTION_INVALID)
        digest = hashlib.sha256(instruction.encode()).hexdigest()
        return ParsedCommand(
            RemoteIntent.ORCHESTRATOR_INSTRUCTION,
            project,
            {"instruction": instruction, "instruction_sha256": digest},
        )


def _screen_and_truncate(text: str, code: str) -> PhotonReply:
    """Refuse any forbidden term in the WHOLE text, then bound it for a Watch.

    Screening runs over the complete text before any truncation, so a
    forbidden value beyond the visible bound is refused rather than hidden
    or half-shown. Truncation then keeps only whole leading lines -- a
    status field is never cut mid-way into view -- and ends with the
    console pointer on its own line. Status and confirmation semantics
    are composed first by every caller, so what survives is what matters.
    """

    lowered = text.lower()
    for term in FORBIDDEN_VALUE_TERMS:
        if term in lowered:
            return PhotonReply(text=_REDACTED_REPLY_TEXT, code="redaction_failure")
    if len(text) <= REPLY_MAX_LENGTH:
        return PhotonReply(text=text, code=code)
    budget = REPLY_MAX_LENGTH - len(_CONSOLE_SUFFIX) - 1
    kept: list[str] = []
    used = 0
    for line in text.splitlines():
        cost = len(line) + (1 if kept else 0)
        if used + cost > budget:
            break
        kept.append(line)
        used += cost
    if not kept:
        # Even the first line does not fit: keep its head, still whole
        # words only, never a partial trailing token.
        head = text.splitlines()[0][:budget]
        kept = [head.rsplit(" ", 1)[0] if " " in head else head]
    truncated = "\n".join([*kept, _CONSOLE_SUFFIX])
    return PhotonReply(text=truncated[:REPLY_MAX_LENGTH], code=code)


class PhotonGateway:
    """Thin caller: envelope authorization, grammar, then the real service.

    Exactly one pending confirmation is tracked per session, in memory and
    recoverable from ``remote_pending_commands`` (state ``pending``, newest
    first) so a process restart does not strand an operator mid-confirm. A
    message that matches that phrase is handed to
    :meth:`ConfirmationService.confirm` verbatim; every other gate — session
    binding, expiry, replay, idempotency — is enforced there, unchanged.
    """

    # Intents whose ParsedCommand.target is already the bare project key
    # (every other project-targeted intent uses commands.py's ``project:``
    # prefix convention, since it flows through RemoteCommand/target
    # resolution; these four are dispatched locally and never reach there).
    _BARE_PROJECT_TARGET_INTENTS = frozenset(
        {
            RemoteIntent.STATUS_PROJECT,
            RemoteIntent.DETAIL,
            RemoteIntent.ORCHESTRATOR_INSTRUCTION,
        }
    )

    def __init__(
        self,
        confirmations: ConfirmationService,
        policy: PhotonPolicy,
        parser: PhotonCommandParser,
        status_text: Callable[[], str],
        events: EventStore,
        clock: Callable[[], datetime],
        database: Database,
        *,
        commands_enabled: bool = True,
        known_projects: Callable[[], Sequence[str]] | None = None,
        project_status: Callable[[str, str | None], str] | None = None,
        project_detail: Callable[[str, str | None, int], str] | None = None,
        orchestrator_instruction: (
            Callable[[str, str, str, str], str] | None
        ) = None,
    ) -> None:
        self._confirmations = confirmations
        self._policy = policy
        self._parser = parser
        self._status_text = status_text
        self._events = events
        self._clock = clock
        self._database = database
        self._commands_enabled = commands_enabled
        self._known_projects = known_projects
        self._project_status = project_status
        self._project_detail = project_detail
        self._orchestrator_instruction = orchestrator_instruction
        self._pending: dict[str, _CachedPending] = {}

    @property
    def commands_enabled(self) -> bool:
        return self._commands_enabled

    def notification(self) -> PhotonReply:
        """Render the sanitized status view as a Watch-shaped notification.

        Notifications are available before any command is (the design's
        rollout order): this is the same sanitized status text a
        ``status`` command would return, screened and bounded exactly the
        same way, and it never carries anything the status view does not.
        """

        return self._finish(
            "notification",
            self._status_text(),
            event_type="photon_notification_rendered",
        )

    def handle(self, envelope: PhotonEnvelope) -> PhotonReply:
        authorization = self._policy.authorize(envelope)
        if not authorization.allowed:
            self._record_refused(authorization.reason)
            return PhotonReply(text=NOT_AUTHORIZED_REPLY, code=authorization.reason)
        session_id = authorization.session_id
        assert session_id is not None  # authorize() guarantees this together
        if not self._commands_enabled:
            # Notifications-first rollout: nothing is parsed and no
            # pending confirmation can be matched while commands are off.
            return self._finish(COMMANDS_DISABLED, COMMANDS_DISABLED_REPLY)

        candidate = self._pending.get(session_id)
        if candidate is None:
            candidate = self._recover_pending(session_id)
        if candidate is not None and hmac.compare_digest(
            candidate.phrase.encode(), envelope.text.encode()
        ):
            return self._confirm(session_id, candidate, envelope)

        parsed = self._parser.parse(envelope.text)
        if isinstance(parsed, ParseFailure):
            if parsed.code == INSTRUCTION_INVALID:
                return self._finish(parsed.code, INSTRUCTION_INVALID_REPLY)
            return self._finish(parsed.code, COMMAND_NOT_RECOGNIZED_REPLY)
        unknown_project_reply = self._unknown_project_reply(parsed)
        if unknown_project_reply is not None:
            return unknown_project_reply
        if parsed.intent is RemoteIntent.STATUS:
            return self._finish("status", self._status_text())
        if parsed.intent is RemoteIntent.HELP:
            return self._finish(RemoteIntent.HELP.value, HELP_TEXT)
        if parsed.intent is RemoteIntent.STATUS_PROJECT:
            if self._project_status is None:
                return self._finish(NOT_WIRED, NOT_WIRED_REPLY)
            assert parsed.target is not None  # STATUS_PROJECT always has one
            topic = parsed.parameters.get("topic")
            text = self._project_status(parsed.target, topic)
            return self._finish(RemoteIntent.STATUS_PROJECT.value, text)
        if parsed.intent is RemoteIntent.DETAIL:
            if self._project_detail is None:
                return self._finish(NOT_WIRED, NOT_WIRED_REPLY)
            assert parsed.target is not None  # DETAIL always has one
            topic = parsed.parameters.get("topic")
            page = parsed.parameters.get("page", 1)
            text = self._project_detail(parsed.target, topic, page)
            return self._finish(RemoteIntent.DETAIL.value, text)
        if parsed.intent is RemoteIntent.ORCHESTRATOR_INSTRUCTION:
            if self._orchestrator_instruction is None:
                return self._finish(NOT_WIRED, NOT_WIRED_REPLY)
            assert parsed.target is not None  # always carries a project
            instruction = parsed.parameters["instruction"]
            digest = parsed.parameters["instruction_sha256"]
            text = self._orchestrator_instruction(
                parsed.target, instruction, digest, envelope.message_id
            )
            return self._finish(RemoteIntent.ORCHESTRATOR_INSTRUCTION.value, text)
        return self._prepare(session_id, parsed)

    def _unknown_project_reply(self, parsed: ParsedCommand) -> PhotonReply | None:
        """Authorized-sender guidance when a project name isn't configured.

        Never consulted for the unauthorized path (this runs only after
        parsing, which itself only ever happens for an authorized sender).
        A no-op unless ``known_projects`` was supplied to the constructor.
        """

        if self._known_projects is None:
            return None
        project = self._project_of(parsed)
        if project is None:
            return None
        known = list(self._known_projects())
        if project in known:
            return None
        listing = ", ".join(known)
        return self._finish(
            UNKNOWN_PROJECT, f"Unknown project {project}. Known: {listing}."
        )

    @classmethod
    def _project_of(cls, parsed: ParsedCommand) -> str | None:
        if parsed.target is None:
            return None
        if parsed.intent in cls._BARE_PROJECT_TARGET_INTENTS:
            return parsed.target
        prefix = "project:"
        if parsed.target.startswith(prefix):
            return parsed.target[len(prefix) :]
        return None

    def _prepare(self, session_id: str, parsed: ParsedCommand) -> PhotonReply:
        assert parsed.target is not None  # every non-STATUS intent has one
        parameters = dict(parsed.parameters)
        if parsed.intent is RemoteIntent.QUEUE_ISSUE:
            # Minted here, never taken from operator text (mirrors
            # console.py's console_prepare): a distinct identity per
            # prepare, stable across an idempotent retry of the same one.
            parameters["operator_instruction_id"] = (
                f"photon-{session_id}-{secrets.token_urlsafe(16)}"
            )
        try:
            pending = self._confirmations.prepare(
                RemoteCommand(
                    intent=parsed.intent,
                    target=parsed.target,
                    parameters=parameters,
                ),
                session_id=session_id,
            )
        except RemoteCommandError as error:
            code = _ERROR_CODES.get(type(error), "unsupported_intent")
            return self._finish(code, f"Error: {code}.")
        self._pending[session_id] = _CachedPending(
            confirmation_id=pending.confirmation_id,
            phrase=pending.confirmation_phrase,
        )
        seconds = int(CONFIRMATION_LIFETIME.total_seconds())
        text = f"Reply exactly: {pending.confirmation_phrase} (expires in {seconds}s)"
        return self._finish("confirmation_required", text)

    def _confirm(
        self, session_id: str, candidate: _CachedPending, envelope: PhotonEnvelope
    ) -> PhotonReply:
        idempotency_key = hashlib.sha256(
            f"{session_id}:{envelope.message_id}".encode()
        ).hexdigest()
        try:
            result = self._confirmations.confirm(
                candidate.confirmation_id,
                envelope.text,
                idempotency_key,
                session_id=session_id,
            )
        except RemoteCommandError as error:
            code = _ERROR_CODES.get(type(error), "unsupported_intent")
            return self._finish(code, f"Error: {code}.")
        # The correlation id stays in the audit trail; a Watch reply carries
        # nothing that would have to be copied.
        return self._finish(result.code, f"Result: {result.code}.")

    def _recover_pending(self, session_id: str) -> _CachedPending | None:
        row = self._database.execute(
            "SELECT confirmation_id, confirmation_phrase "
            "FROM remote_pending_commands "
            "WHERE session_id = ? AND state = 'pending' "
            "ORDER BY prepared_at DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        return _CachedPending(
            confirmation_id=str(row["confirmation_id"]),
            phrase=str(row["confirmation_phrase"]),
        )

    def _record_refused(self, reason: str) -> None:
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="photon_message_refused",
                    aggregate_type="photon_message",
                    aggregate_id=reason,
                    payload={"reason": reason},
                    actor="remote",
                    occurred_at=self._clock().isoformat(),
                ),
            )

    def _finish(
        self, code: str, text: str, *, event_type: str = "photon_message_handled"
    ) -> PhotonReply:
        reply = _screen_and_truncate(text, code)
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type="photon_message",
                    aggregate_id=reply.code,
                    payload={"code": reply.code},
                    actor="remote",
                    occurred_at=self._clock().isoformat(),
                ),
            )
        return reply
