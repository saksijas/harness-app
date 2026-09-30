"""Durable, sanitized provider session-start acknowledgements
(INFRA-215 Slice A, comment 357731fe; hardened per independent review of
d20d06d).

Today, actual alternate-runtime/provider dispatch is provable only in
pieces: the classic implementer launch (``cmux_surfaces.py``) journals
``cmux_binding.bound`` with session/surface identity but never the
package origin; the orchestrator workspace has no event store at all;
the Codex Merger records only the channel row, no package-bound
acknowledgement. :class:`ProviderSessionReceipts` is the one durable
record that closes that gap: at every REAL provider launch -- proven
live, never merely requested -- one sanitized
``provider_session.acknowledged`` event is appended to the EXISTING
``events`` journal (no new table), binding the exact live session
identity a provider handed back to the exact immutable package origin
(its content hash, capabilities, ordered skill manifest, digests of
its goal/instructions text, and its policy/experiment/variant cohort)
that was actually launched under the software revision that launched
it.

Every field this module ever stores is either an identifier
(role/seat/generation/runtime/provider/model/capabilities/skills/
cohort), a digest, or a validated, bounded, sanitized session
reference -- NEVER raw prompt text, goal text, a token, a cookie, or an
environment value. ``goal_sha256`` and ``instructions_sha256`` are read
directly off the resolved :class:`~hermes_orchestrator.launch_packages.
LaunchPackage` (or supplied explicitly by a caller with no
``LaunchPackage`` object, e.g. the Codex Merger), themselves computed
from the materialized document -- never the source text held in this
module.

Persistence-boundary sanitization (:func:`record`) is mandatory and
happens BEFORE any database read or write: ``session_ref`` must match
the exact grammar its ``transport`` implies (a UUID for ``cmux_classic``,
a bounded token for ``hermes_chat``/``codex_app_server``) and must not
look like a secret/token/cookie/environment value; ``extra`` is
allowlisted by key, and every value is grammar- and secret-checked
identically. A provider-returned value (e.g. a Codex thread id) is
untrusted input and receives the exact same validation as any other
caller-supplied value -- a refusal raises :class:`ValueError` before
touching the database, so ``record`` either persists a fully sanitized
receipt or persists nothing at all.

``software_revision`` is never sampled from ``runtime_activations`` (or
anywhere else) inside this module -- it is always the caller's
explicit, immutable, pre-launch value (the software that actually
launched this exact seat), so a launch under a different revision is
never silently merged into an older receipt.

A launch that produced no acknowledgement records NOTHING here --
every composer (:mod:`cmux_surfaces`, :mod:`orchestrator_workspace`,
:mod:`codex_merger`) is responsible for calling :func:`record` only
when a launch actually happened AND was proven live, with genuinely
observed values; this module never fabricates a receipt for a launch
it did not verify happened.

Idempotency: a deterministic ``receipt_key`` -- the sha256 hex digest
of the canonical JSON of every materially distinct launch dimension
(transport, runtime, provider, model, software_revision, policy_hash,
experiment_id, variant_id, package content_hash, seat_id, generation,
session_ref) -- is computed before the database is touched, stored in
the payload, and checked BOTH before and (again, inside the same
``BEGIN IMMEDIATE`` write transaction) immediately before the insert,
so two processes or connections racing to record the identical launch
identity can never both insert a row.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore

if TYPE_CHECKING:
    from hermes_orchestrator.launch_packages import LaunchPackage

#: The one event type every provider-session receipt is journaled as.
EVENT_TYPE = "provider_session.acknowledged"
#: The aggregate every receipt is filed under, keyed
#: ``f"{seat_id}:{generation}"`` -- see :meth:`ProviderSessionReceipts.
#: record`.
AGGREGATE_TYPE = "provider_session"

#: The transports a receipt may be recorded for -- the classic cmux
#: implementer launch, the Orchestrator's durable hermes chat session,
#: the Codex Merger's App Server thread, and (INFRA-395) the
#: Coordinator's Claude Code pane. ``claude_code_pane`` is the one
#: transport whose ``session_ref`` is NOT provider-observed: it is the
#: launcher-assigned ``claude --name`` value, proven in the pane's own
#: process argv together with the bound package's materialized
#: instructions digest -- a launch marker, not a provider
#: acknowledgement.
TRANSPORTS = frozenset(
    {"cmux_classic", "hermes_chat", "codex_app_server", "claude_code_pane"}
)

#: INFRA-302 packet 5: the ``generation`` a STAGED visible-takeover's
#: provider-session receipt is recorded under, at :meth:`
#: ProviderSessionReceipts.record` time, alongside
#: :func:`staged_takeover_seat_id` -- never a real worker generation
#: (those start at 1), so it can never collide with, or be confused
#: for, a committed seat generation.
STAGED_TAKEOVER_GENERATION = 0


def staged_takeover_seat_id(cell_id: str, session_id: str) -> str:
    """The dedicated aggregate a STAGED replacement's provider-session
    receipt is filed under (INFRA-302 packet 5), before the transfer
    that would give it a real worker generation ever commits.

    A staged takeover's replacement session has no worker generation
    of its own yet -- only the cell's still-active INCUMBENT does --
    so a receipt recorded for a staged launch must never be filed
    under ``cell_id``/the incumbent's current generation (the exact
    misattribution packet 5 found live). Keying instead by this
    composite id (paired with :data:`STAGED_TAKEOVER_GENERATION`)
    gives each staged takeover attempt its own aggregate, distinct
    from every real ``(seat_id, generation)`` pair a committed seat
    ever uses, and distinct across different sessions staged for the
    same cell over time. :meth:`ProviderSessionReceipts.
    reattribute_staged` carries the receipt filed here onto the
    replacement's actual committed generation once the transfer
    commits.
    """

    return f"{cell_id}:staged-takeover:{session_id}"

#: A UUID (any RFC 4122 variant/version) -- the session identity a
#: classic cmux/claude-code launch carries.
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{12}$"
)
#: A bounded, shell/argv-inert token -- the shape a durable hermes
#: session name or a Codex App Server thread id carries. Extended with
#: ``_`` beyond the coordinator-specified
#: ``^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$`` because real Codex thread ids
#: (``thr_...``) and common hermes session names use underscores; still
#: no whitespace, ``=``, or shell/argv metacharacters of any kind.
_BOUNDED_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

#: Per-transport session_ref grammar. A transport not listed here (never
#: expected -- ``transport`` is itself validated against
#: :data:`TRANSPORTS` first) falls back to the bounded-token grammar.
_SESSION_REF_GRAMMARS: dict[str, re.Pattern[str]] = {
    "cmux_classic": _UUID_RE,
    "hermes_chat": _BOUNDED_TOKEN_RE,
    "codex_app_server": _BOUNDED_TOKEN_RE,
    "claude_code_pane": _BOUNDED_TOKEN_RE,
}

#: The only ``extra`` keys a caller may record -- an unlisted key is
#: refused outright rather than silently persisted.
ALLOWED_EXTRA_KEYS = frozenset({"note"})

#: Case-insensitive substrings that mark a value as secret-shaped
#: (a bearer token, an API key, a session cookie, ...) and therefore
#: refused regardless of grammar/length.
_SECRET_MARKERS = ("bearer", "sk-", "token", "cookie", "key")

#: The longest a ``session_ref`` or ``extra`` value may be. Anything
#: longer is refused outright as secret-shaped -- no legitimate
#: identifier this module ever handles is this long.
_MAX_VALUE_LENGTH = 256

#: The exact shape every content-addressed digest field this module
#: persists must have: a sha256 hex digest, lowercase, nothing else.
#: Applies to ``content_hash``, ``policy_hash``, ``goal_sha256``,
#: ``instructions_sha256``, and this module's own computed
#: ``receipt_key`` -- checked by grammar, never by truthiness alone, so
#: a caller-supplied human-readable placeholder (or anything else that
#: is merely non-empty) is refused rather than silently persisted as if
#: it were a genuine digest.
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

#: The exact shape ``software_revision`` must have: a git commit sha,
#: lowercase, full-length (40 hex characters) -- never a short/
#: abbreviated sha, and never a human-readable placeholder.
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _validate_hex64(field_name: str, value: str | None) -> None:
    if value is not None and _HEX64_RE.fullmatch(value) is None:
        raise ValueError(
            f"{field_name} must be a 64-character lowercase hex digest, "
            f"got {value!r}"
        )


def _validate_git_sha(value: str | None) -> None:
    if value is not None and _GIT_SHA_RE.fullmatch(value) is None:
        raise ValueError(
            "software_revision must be a 40-character lowercase hex git "
            f"sha, got {value!r}"
        )


def _looks_like_secret(value: str) -> bool:
    """Whether ``value`` has the shape of a token/cookie/credential
    rather than a bounded identifier -- checked on every ``session_ref``
    and every ``extra`` value, INCLUDING provider-returned values
    (a Codex thread id is untrusted input and gets the identical
    check)."""

    if len(value) > _MAX_VALUE_LENGTH:
        return True
    if any(character.isspace() for character in value):
        return True
    if "=" in value:
        return True
    lowered = value.lower()
    return any(marker in lowered for marker in _SECRET_MARKERS)


def _validate_session_ref(transport: str, session_ref: str) -> None:
    if not session_ref:
        raise ValueError("session_ref must not be empty")
    if len(session_ref) > _MAX_VALUE_LENGTH:
        raise ValueError("session_ref exceeds the maximum allowed length")
    grammar = _SESSION_REF_GRAMMARS.get(transport, _BOUNDED_TOKEN_RE)
    if grammar.fullmatch(session_ref) is None:
        raise ValueError(
            f"session_ref {session_ref!r} does not match the expected "
            f"grammar for transport {transport!r}"
        )
    if _looks_like_secret(session_ref):
        raise ValueError(
            "session_ref looks like a secret/token/cookie value and was "
            "refused"
        )


def _validate_extra(extra: Mapping[str, str] | None) -> dict[str, str] | None:
    if not extra:
        return None
    validated: dict[str, str] = {}
    for key, value in extra.items():
        if key not in ALLOWED_EXTRA_KEYS:
            raise ValueError(f"extra key {key!r} is not allowlisted")
        if not isinstance(value, str) or _BOUNDED_TOKEN_RE.fullmatch(value) is None:
            raise ValueError(
                f"extra value for {key!r} does not match the bounded "
                "token grammar"
            )
        if _looks_like_secret(value):
            raise ValueError(
                f"extra value for {key!r} looks like a secret/token/"
                "cookie value and was refused"
            )
        validated[key] = value
    return validated


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _receipt_key(
    *,
    role: str,
    transport: str,
    runtime: str,
    provider: str | None,
    model: str,
    software_revision: str | None,
    policy_hash: str | None,
    experiment_id: str,
    variant_id: str,
    content_hash: str | None,
    package_id: str | None,
    capabilities: Sequence[str],
    required_skills: Sequence[str],
    optional_skills: Sequence[str],
    goal_sha256: str | None,
    instructions_sha256: str | None,
    seat_id: str,
    generation: int,
    session_ref: str,
) -> str:
    """The deterministic identity of one launch acknowledgement.

    Every materially distinct PERSISTED dimension feeds this digest --
    role, transport, runtime, provider, model, software_revision,
    policy_hash, experiment_id, variant_id, package content_hash,
    package_id, capabilities, ordered required/optional skills,
    goal/instructions digests, seat/generation, and session_ref -- so a
    launch that changes ANY of these (a software deploy, a config/
    provider/model change, a new or edited package, a different live
    session) is never collapsed into an existing receipt, while
    byte-identical launch identity dedupes exactly once. Skill order is
    part of the key (a reordered skill manifest is a materially
    different package, mirroring ``role_packages.resolve_snapshot``'s
    own content-hash contract).
    """

    fields = {
        "role": role,
        "transport": transport,
        "runtime": runtime,
        "provider": provider,
        "model": model,
        "software_revision": software_revision,
        "policy_hash": policy_hash,
        "experiment_id": experiment_id,
        "variant_id": variant_id,
        "content_hash": content_hash,
        "package_id": package_id,
        "capabilities": list(capabilities),
        "required_skills": list(required_skills),
        "optional_skills": list(optional_skills),
        "goal_sha256": goal_sha256,
        "instructions_sha256": instructions_sha256,
        "seat_id": seat_id,
        "generation": generation,
        "session_ref": session_ref,
    }
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ProviderSessionReceipt:
    """One durable, sanitized provider session-start acknowledgement."""

    event_id: str
    sequence: int
    occurred_at: str
    receipt_key: str
    role: str
    seat_id: str
    generation: int
    package_bound: bool
    content_hash: str | None
    package_id: str | None
    runtime: str
    provider: str | None
    model: str
    capabilities: tuple[str, ...]
    required_skills: tuple[str, ...]
    optional_skills: tuple[str, ...]
    goal_sha256: str | None
    instructions_sha256: str | None
    policy_hash: str | None
    experiment_id: str
    variant_id: str
    software_revision: str | None
    session_ref: str
    transport: str
    acknowledged_at: str
    extra: Mapping[str, str]

    @property
    def aggregate_id(self) -> str:
        return f"{self.seat_id}:{self.generation}"


def _tuple_of_str(value: object) -> tuple[str, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return ()
    return tuple(str(item) for item in value)


def _receipt_from_payload(
    *, event_id: str, sequence: int, occurred_at: str, payload: Mapping[str, Any]
) -> ProviderSessionReceipt:
    extra_raw = payload.get("extra")
    extra = (
        {str(key): str(value) for key, value in extra_raw.items()}
        if isinstance(extra_raw, dict)
        else {}
    )
    return ProviderSessionReceipt(
        event_id=event_id,
        sequence=sequence,
        occurred_at=occurred_at,
        receipt_key=str(payload.get("receipt_key") or ""),
        role=str(payload.get("role") or ""),
        seat_id=str(payload.get("seat_id") or ""),
        generation=int(payload.get("generation") or 0),
        package_bound=bool(payload.get("package_bound") or False),
        content_hash=payload.get("content_hash"),
        package_id=payload.get("package_id"),
        runtime=str(payload.get("runtime") or ""),
        provider=payload.get("provider"),
        model=str(payload.get("model") or ""),
        capabilities=_tuple_of_str(payload.get("capabilities")),
        required_skills=_tuple_of_str(payload.get("required_skills")),
        optional_skills=_tuple_of_str(payload.get("optional_skills")),
        goal_sha256=payload.get("goal_sha256"),
        instructions_sha256=payload.get("instructions_sha256"),
        policy_hash=payload.get("policy_hash"),
        experiment_id=str(payload.get("experiment_id") or ""),
        variant_id=str(payload.get("variant_id") or ""),
        software_revision=payload.get("software_revision"),
        session_ref=str(payload.get("session_ref") or ""),
        transport=str(payload.get("transport") or ""),
        acknowledged_at=str(payload.get("acknowledged_at") or ""),
        extra=extra,
    )


class ProviderSessionReceipts:
    """Append and read ``provider_session.acknowledged`` receipts over
    the existing ``events`` journal -- no dedicated table.

    A thin collaborator, following the same shape as every other store
    in this codebase built directly on :class:`~hermes_orchestrator.db.
    Database`/:class:`~hermes_orchestrator.events.EventStore` (e.g.
    ``CmuxSurfaceBindings``): reads run outside any explicit
    transaction, and the one write path re-checks for an existing
    identical receipt BOTH before opening a transaction (the common
    case: fast, no lock contention) AND again immediately inside the
    ``BEGIN IMMEDIATE`` write transaction (the race case: two processes
    or connections against the same database file), so concurrent
    callers recording the identical launch identity can never both
    insert a row.
    """

    def __init__(self, database: Database, events: EventStore) -> None:
        self._database = database
        self._events = events

    def record(
        self,
        *,
        role: str,
        seat_id: str,
        generation: int,
        runtime: str,
        provider: str | None,
        model: str,
        software_revision: str | None,
        experiment_id: str,
        variant_id: str,
        session_ref: str,
        transport: str,
        package: LaunchPackage | None = None,
        content_hash: str | None = None,
        package_id: str | None = None,
        capabilities: Sequence[str] = (),
        required_skills: Sequence[str] = (),
        optional_skills: Sequence[str] = (),
        goal_sha256: str | None = None,
        instructions_sha256: str | None = None,
        policy_hash: str | None = None,
        extra: Mapping[str, str] | None = None,
    ) -> ProviderSessionReceipt:
        """Append one sanitized provider session-start acknowledgement.

        ``package``, when given, is the exact :class:`~hermes_orchestrator.
        launch_packages.LaunchPackage` that was actually launched -- its
        ``content_hash``/``package_id``/``capabilities``/
        ``required_skills``/``optional_skills``/``goal_sha256``/
        ``instructions_sha256``/``policy_hash`` are carried into the
        payload verbatim (digests only -- never ``package.goal`` or the
        instructions text itself), and every explicit
        ``content_hash=``/``package_id=``/... keyword is ignored in
        favor of the package's own values. A caller with no full
        ``LaunchPackage`` object (the Codex Merger, whose bound
        contract is resolved separately from its own snapshot) passes
        each origin field explicitly instead; leaving every one of them
        unset records a truthful receipt of "the provider acknowledged,
        but this launch consumed no bound package" (a legacy/unmanaged
        seat), never a fabricated origin.

        ``software_revision`` is ALWAYS the caller's own immutable,
        pre-launch value -- the software that actually launched this
        exact seat -- never sampled from ``runtime_activations`` or any
        other live source inside this method. ``experiment_id``/
        ``variant_id`` are the caller-resolved cohort (the ordinary,
        no-experiment cohort when none is configured) -- resolved by
        the caller from the SAME live source
        (``attribution_source.LiveAttributionSource``) the rest of the
        codebase uses for candidate attribution, never read from
        current config inside this method.

        Every value is sanitized BEFORE any database access:
        ``transport`` must be one of :data:`TRANSPORTS`; ``session_ref``
        must match its transport's exact grammar and must not look like
        a secret/token/cookie value (a provider-returned session/thread
        id is untrusted input and receives the IDENTICAL check);
        ``extra`` keys must be in :data:`ALLOWED_EXTRA_KEYS` and every
        value must be a bounded, non-secret-shaped token. A refusal
        raises :class:`ValueError` and persists nothing at all.

        Idempotent: a receipt already recorded under the identical
        deterministic :func:`_receipt_key` (every materially distinct
        launch dimension -- transport, runtime, provider, model,
        software_revision, policy_hash, experiment_id, variant_id,
        package content_hash, seat/generation, session_ref) is returned
        unchanged rather than duplicated, checked both before and
        (again) inside the write transaction so two processes or
        connections racing to record the SAME identity can never both
        insert a row.
        """

        aggregate_id, key, payload = self._prepare_record(
            role=role,
            seat_id=seat_id,
            generation=generation,
            runtime=runtime,
            provider=provider,
            model=model,
            software_revision=software_revision,
            experiment_id=experiment_id,
            variant_id=variant_id,
            session_ref=session_ref,
            transport=transport,
            package=package,
            content_hash=content_hash,
            package_id=package_id,
            capabilities=capabilities,
            required_skills=required_skills,
            optional_skills=optional_skills,
            goal_sha256=goal_sha256,
            instructions_sha256=instructions_sha256,
            policy_hash=policy_hash,
            extra=extra,
        )

        existing = self._matching(aggregate_id, key)
        if existing is not None:
            return existing

        with self._database.transaction() as connection:
            # Re-check inside the transaction: two composers (on the
            # same connection, or on separate connections against the
            # same database file) racing to ack the IDENTICAL launch
            # identity can still interleave their pre-transaction reads
            # before either has written -- ``BEGIN IMMEDIATE`` above
            # serializes the actual writers, so whichever loses the
            # race sees the winner's already-committed row here.
            existing = self._matching(aggregate_id, key, connection=connection)
            if existing is not None:
                return existing
            record = self._events.append(
                connection,
                EventInput(
                    event_type=EVENT_TYPE,
                    aggregate_type=AGGREGATE_TYPE,
                    aggregate_id=aggregate_id,
                    payload=payload,
                    correlation_id=session_ref,
                    actor="provider_sessions",
                ),
            )
        return _receipt_from_payload(
            event_id=record.event_id,
            sequence=record.sequence,
            occurred_at=record.occurred_at,
            payload=record.payload,
        )

    def record_in(
        self,
        connection: sqlite3.Connection,
        *,
        role: str,
        seat_id: str,
        generation: int,
        runtime: str,
        provider: str | None,
        model: str,
        software_revision: str | None,
        experiment_id: str,
        variant_id: str,
        session_ref: str,
        transport: str,
        package: LaunchPackage | None = None,
        content_hash: str | None = None,
        package_id: str | None = None,
        capabilities: Sequence[str] = (),
        required_skills: Sequence[str] = (),
        optional_skills: Sequence[str] = (),
        goal_sha256: str | None = None,
        instructions_sha256: str | None = None,
        policy_hash: str | None = None,
        extra: Mapping[str, str] | None = None,
    ) -> ProviderSessionReceipt:
        """Connection-scoped :meth:`record` (INFRA-302 packet 3):
        identical sanitization/idempotency-key logic (:meth:`_prepare_
        record`), but writes through the CALLER's own transaction
        instead of opening ``BEGIN IMMEDIATE`` itself -- so a provider-
        session receipt can commit atomically with the transfer
        transaction that produces the seat generation it names, rather
        than as a separate write after the fact. A single existing-
        receipt check (against the caller's own connection) is enough
        here -- unlike :meth:`record`, there is no pre-transaction race
        window to re-check, since the caller already holds the write
        transaction this call runs inside.
        """

        aggregate_id, key, payload = self._prepare_record(
            role=role,
            seat_id=seat_id,
            generation=generation,
            runtime=runtime,
            provider=provider,
            model=model,
            software_revision=software_revision,
            experiment_id=experiment_id,
            variant_id=variant_id,
            session_ref=session_ref,
            transport=transport,
            package=package,
            content_hash=content_hash,
            package_id=package_id,
            capabilities=capabilities,
            required_skills=required_skills,
            optional_skills=optional_skills,
            goal_sha256=goal_sha256,
            instructions_sha256=instructions_sha256,
            policy_hash=policy_hash,
            extra=extra,
        )

        existing = self._matching(aggregate_id, key, connection=connection)
        if existing is not None:
            return existing
        record = self._events.append(
            connection,
            EventInput(
                event_type=EVENT_TYPE,
                aggregate_type=AGGREGATE_TYPE,
                aggregate_id=aggregate_id,
                payload=payload,
                correlation_id=session_ref,
                actor="provider_sessions",
            ),
        )
        return _receipt_from_payload(
            event_id=record.event_id,
            sequence=record.sequence,
            occurred_at=record.occurred_at,
            payload=record.payload,
        )

    def _prepare_record(
        self,
        *,
        role: str,
        seat_id: str,
        generation: int,
        runtime: str,
        provider: str | None,
        model: str,
        software_revision: str | None,
        experiment_id: str,
        variant_id: str,
        session_ref: str,
        transport: str,
        package: LaunchPackage | None,
        content_hash: str | None,
        package_id: str | None,
        capabilities: Sequence[str],
        required_skills: Sequence[str],
        optional_skills: Sequence[str],
        goal_sha256: str | None,
        instructions_sha256: str | None,
        policy_hash: str | None,
        extra: Mapping[str, str] | None,
    ) -> tuple[str, str, dict[str, Any]]:
        """Sanitize, derive the idempotency key, and compose the
        payload :meth:`record`/:meth:`record_in` would append -- shared
        so both write paths validate and derive identically. Persists
        nothing; a refusal raises :class:`ValueError` before either
        write path ever touches the database.
        """

        if transport not in TRANSPORTS:
            raise ValueError(f"unsupported transport: {transport!r}")
        _validate_session_ref(transport, session_ref)
        validated_extra = _validate_extra(extra)

        if package is not None:
            content_hash = package.content_hash
            package_id = package.package_id
            capabilities = tuple(package.capabilities)
            required_skills = tuple(package.required_skills)
            optional_skills = tuple(package.optional_skills)
            goal_sha256 = package.goal_sha256
            instructions_sha256 = package.instructions_sha256
            policy_hash = package.policy_hash
        else:
            capabilities = tuple(capabilities)
            required_skills = tuple(required_skills)
            optional_skills = tuple(optional_skills)

        if not experiment_id or not variant_id:
            raise ValueError("experiment_id and variant_id must both be non-empty")

        # INFRA-215 Slice A (hardened per fixed-checklist review of
        # d9374c0): every digest/hash field this module ever persists
        # is checked by GRAMMAR -- a genuine sha256 hex digest, exactly
        # 64 lowercase hex characters -- never by truthiness alone. A
        # caller-supplied human-readable placeholder (e.g.
        # ``"policy-hash-v1"``) is refused exactly like an empty value.
        _validate_hex64("content_hash", content_hash)
        _validate_hex64("policy_hash", policy_hash)
        _validate_hex64("goal_sha256", goal_sha256)
        _validate_hex64("instructions_sha256", instructions_sha256)
        _validate_git_sha(software_revision)

        # INFRA-215 Slice A (hardened per independent review of
        # 858a92b, and again per fixed-checklist review of d9374c0):
        # package-bound completeness is enforced HERE, at the one
        # shared receipt boundary -- a receipt claiming a package
        # origin (``content_hash`` present) must carry EVERY other
        # immutable origin dimension a bound launch is supposed to
        # prove -- package_id, policy_hash, software_revision, AND
        # both content digests (goal_sha256, instructions_sha256) --
        # or it is refused outright (never recorded partially).
        # ``ValueError`` here is caught by every composer's own
        # broad-except wrapper around ``record()``, so this is
        # fail-open for the launch -- the seat/thread/workspace still
        # succeeds, only the receipt is omitted.
        package_bound = content_hash is not None
        if package_bound:
            missing = [
                name
                for name, value in (
                    ("package_id", package_id),
                    ("policy_hash", policy_hash),
                    ("software_revision", software_revision),
                    ("goal_sha256", goal_sha256),
                    ("instructions_sha256", instructions_sha256),
                )
                if not value
            ]
            if missing:
                raise ValueError(
                    "package-bound receipt is missing required origin "
                    f"dimension(s): {', '.join(missing)}"
                )

        aggregate_id = f"{seat_id}:{generation}"
        key = _receipt_key(
            role=role,
            transport=transport,
            runtime=runtime,
            provider=provider,
            model=model,
            software_revision=software_revision,
            policy_hash=policy_hash,
            experiment_id=experiment_id,
            variant_id=variant_id,
            content_hash=content_hash,
            package_id=package_id,
            capabilities=capabilities,
            required_skills=required_skills,
            optional_skills=optional_skills,
            goal_sha256=goal_sha256,
            instructions_sha256=instructions_sha256,
            seat_id=seat_id,
            generation=generation,
            session_ref=session_ref,
        )
        # Defense in depth: ``_receipt_key`` is always this module's
        # own sha256 hexdigest, so this can only ever fail if that
        # computation itself is broken -- checked by the same grammar
        # every other digest field is, never trusted by construction
        # alone.
        _validate_hex64("receipt_key", key)

        payload: dict[str, Any] = {
            "receipt_key": key,
            "role": role,
            "seat_id": seat_id,
            "generation": generation,
            "package_bound": package_bound,
            "content_hash": content_hash,
            "package_id": package_id,
            "runtime": runtime,
            "provider": provider,
            "model": model,
            "capabilities": list(capabilities),
            "required_skills": list(required_skills),
            "optional_skills": list(optional_skills),
            "goal_sha256": goal_sha256,
            "instructions_sha256": instructions_sha256,
            "policy_hash": policy_hash,
            "experiment_id": experiment_id,
            "variant_id": variant_id,
            "software_revision": software_revision,
            "session_ref": session_ref,
            "transport": transport,
            "acknowledged_at": _now_iso(),
        }
        if validated_extra:
            payload["extra"] = validated_extra
        return aggregate_id, key, payload

    def _matching(
        self,
        aggregate_id: str,
        receipt_key: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> ProviderSessionReceipt | None:
        runner = connection if connection is not None else self._database
        rows = runner.execute(
            "SELECT event_id, sequence, occurred_at, payload_json FROM events "
            "WHERE event_type = ? AND aggregate_type = ? AND aggregate_id = ? "
            "AND json_extract(payload_json, '$.receipt_key') = ? "
            "ORDER BY sequence",
            (EVENT_TYPE, AGGREGATE_TYPE, aggregate_id, receipt_key),
        ).fetchall()
        if not rows:
            return None
        row = rows[0]
        return _receipt_from_payload(
            event_id=str(row["event_id"]),
            sequence=int(row["sequence"]),
            occurred_at=str(row["occurred_at"]),
            payload=json.loads(row["payload_json"]),
        )

    def reattribute_staged(
        self, *, cell_id: str, session_id: str, generation: int
    ) -> ProviderSessionReceipt | None:
        """Carry a staged visible-takeover's provider-session receipt
        onto its replacement's actual COMMITTED worker generation
        (INFRA-302 packet 5).

        Reads back every receipt filed under the staged aggregate
        :func:`staged_takeover_seat_id`/:data:`STAGED_TAKEOVER_
        GENERATION` for this exact ``(cell_id, session_id)`` -- the
        one :meth:`record` call a STAGED launch makes, before the
        transfer that gives the replacement a real generation ever
        commits -- and re-records the MOST RECENT one, byte-identical
        in every launch dimension, under the replacement's own
        ``(cell_id, generation)`` aggregate. ``record``'s own
        idempotency key covers this call too: reattributing the same
        staged receipt onto the same committed generation twice (a
        retried transfer) returns the existing row rather than
        duplicating it.

        The intended caller is ``ProjectCellService._finalize_transfer``,
        immediately once the transfer's worker-binding swap to
        ``generation`` actually commits -- so a reader of
        ``for_seat(cell_id, generation)`` finds the replacement's own
        provider evidence there, and a reader of the (retired)
        incumbent's own generation never finds a receipt for the
        replacement session misattributed to it.

        ``None`` when nothing was ever staged for this exact
        ``(cell_id, session_id)`` (no package binder wired, no staged
        launch reached a provider acknowledgement, or ``session_id``
        never staged at all) -- never fabricates a receipt for a
        launch this module did not itself already observe.
        """

        staged = self.for_seat(
            staged_takeover_seat_id(cell_id, session_id), STAGED_TAKEOVER_GENERATION
        )
        if not staged:
            return None
        latest = staged[-1]
        return self.record(
            role=latest.role,
            seat_id=cell_id,
            generation=generation,
            runtime=latest.runtime,
            provider=latest.provider,
            model=latest.model,
            software_revision=latest.software_revision,
            experiment_id=latest.experiment_id,
            variant_id=latest.variant_id,
            session_ref=latest.session_ref,
            transport=latest.transport,
            content_hash=latest.content_hash,
            package_id=latest.package_id,
            capabilities=latest.capabilities,
            required_skills=latest.required_skills,
            optional_skills=latest.optional_skills,
            goal_sha256=latest.goal_sha256,
            instructions_sha256=latest.instructions_sha256,
            policy_hash=latest.policy_hash,
            extra=latest.extra or None,
        )

    def reattribute_staged_in(
        self,
        connection: sqlite3.Connection,
        *,
        cell_id: str,
        session_id: str,
        generation: int,
    ) -> ProviderSessionReceipt | None:
        """Connection-scoped :meth:`reattribute_staged` (INFRA-302
        packet 3): identical logic, but writes through the CALLER's own
        transaction (:meth:`record_in`) instead of opening ``BEGIN
        IMMEDIATE`` itself -- so the staged receipt reattributes onto
        the committed replacement generation atomically with the rest
        of the transfer, rather than as a separate write after the
        fact. See :meth:`reattribute_staged` for the full contract.
        """

        staged = self.for_seat(
            staged_takeover_seat_id(cell_id, session_id), STAGED_TAKEOVER_GENERATION
        )
        if not staged:
            return None
        latest = staged[-1]
        return self.record_in(
            connection,
            role=latest.role,
            seat_id=cell_id,
            generation=generation,
            runtime=latest.runtime,
            provider=latest.provider,
            model=latest.model,
            software_revision=latest.software_revision,
            experiment_id=latest.experiment_id,
            variant_id=latest.variant_id,
            session_ref=latest.session_ref,
            transport=latest.transport,
            content_hash=latest.content_hash,
            package_id=latest.package_id,
            capabilities=latest.capabilities,
            required_skills=latest.required_skills,
            optional_skills=latest.optional_skills,
            goal_sha256=latest.goal_sha256,
            instructions_sha256=latest.instructions_sha256,
            policy_hash=latest.policy_hash,
            extra=latest.extra or None,
        )

    def for_seat(
        self, seat_id: str, generation: int
    ) -> list[ProviderSessionReceipt]:
        """Every receipt recorded for this exact seat generation, in
        durable order."""

        aggregate_id = f"{seat_id}:{generation}"
        rows = self._database.execute(
            "SELECT event_id, sequence, occurred_at, payload_json FROM events "
            "WHERE event_type = ? AND aggregate_type = ? AND aggregate_id = ? "
            "ORDER BY sequence",
            (EVENT_TYPE, AGGREGATE_TYPE, aggregate_id),
        ).fetchall()
        return [
            _receipt_from_payload(
                event_id=str(row["event_id"]),
                sequence=int(row["sequence"]),
                occurred_at=str(row["occurred_at"]),
                payload=json.loads(row["payload_json"]),
            )
            for row in rows
        ]

    def latest_for_session_ref(
        self, session_ref: str
    ) -> ProviderSessionReceipt | None:
        """The most recently recorded receipt naming this exact
        sanitized session reference, or ``None``."""

        row = self._database.execute(
            "SELECT event_id, sequence, occurred_at, payload_json FROM events "
            "WHERE event_type = ? AND aggregate_type = ? AND correlation_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (EVENT_TYPE, AGGREGATE_TYPE, session_ref),
        ).fetchone()
        if row is None:
            return None
        return _receipt_from_payload(
            event_id=str(row["event_id"]),
            sequence=int(row["sequence"]),
            occurred_at=str(row["occurred_at"]),
            payload=json.loads(row["payload_json"]),
        )
