"""Loopback-only authenticated operations API (INFRA-175).

``create_operations_app`` builds the FastAPI application for the remote
operations console. The app refuses at construction time to serve on any
bind host other than 127.0.0.1, attaches the mandated security headers to
every response, authenticates every route against the INFRA-173 session
service, requires a CSRF proof on every mutation, and renders reads only
through the sanitized INFRA-174 view models. Error responses are short
static codes — no exception text, input echo, or internal state ever
reaches a response body.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from hermes_orchestrator.project_registry import ProjectRegistry
from hermes_orchestrator.remote.auth import (
    SESSION_COOKIE_NAME,
    CsrfService,
    LoginRateLimiter,
    RemoteAuthError,
    RemoteCredentialService,
    SessionClaims,
    SessionService,
)
from hermes_orchestrator.remote.board_api import BoardApi
from hermes_orchestrator.remote.commands import (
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
    UnknownConfirmation,
    UnknownTarget,
    UnsupportedIntent,
)
from hermes_orchestrator.remote.console import (
    TaskLinearDrain,
    build_console_router,
    new_local_session_id,
)
from hermes_orchestrator.remote.policy import RemoteIntent, RemotePolicy
from hermes_orchestrator.remote.profile_rollout import ProfileRolloutProvider
from hermes_orchestrator.remote.project_console import (
    LaneStarter,
    build_project_router,
)
from hermes_orchestrator.remote.task_page import (
    DatabaseTaskEvidenceProvider,
    contextual_actions,
    screen_page,
)
from hermes_orchestrator.remote.views import OperationsSummary, RedactionError
from hermes_orchestrator.task_edits import TaskEditService

if TYPE_CHECKING:
    # A1 (INFRA-350) is landing these projection view models in views.py
    # concurrently; guarding the import keeps this module importable
    # (and every existing route working) before that lands, since
    # ``from __future__ import annotations`` already defers evaluation of
    # every annotation in this module to a string -- this import only
    # exists for static tooling, never at runtime.
    from hermes_orchestrator.remote.views import (
        ProjectionChangesView,
        ProjectionSnapshotView,
    )

LOOPBACK_HOST = "127.0.0.1"

_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; frame-ancestors 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
}


class BindHostNotLoopback(ValueError):
    """The configured bind host is not the loopback address."""


class _ApiError(Exception):
    """A short static error code with its HTTP status; never a value."""

    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code


# Service failures map to static codes; the exception messages themselves
# are never rendered.
_SERVICE_ERRORS: tuple[tuple[type[Exception], int, str], ...] = (
    (UnknownTarget, 404, "unknown_target"),
    (UnknownConfirmation, 404, "unknown_confirmation"),
    (PhraseMismatch, 409, "phrase_mismatch"),
    (ConfirmationExpired, 410, "confirmation_expired"),
    (ConfirmationReplayed, 409, "confirmation_replayed"),
    (IntentDenied, 403, "forbidden_intent"),
    (UnsupportedIntent, 400, "unsupported_intent"),
    (IncompatibleTarget, 400, "incompatible_target"),
    (InvalidParameters, 400, "invalid_parameters"),
    (ExecutionUnresolved, 409, "execution_unresolved"),
    (IdempotencyKeyConflict, 409, "idempotency_key_conflict"),
    (RedactionError, 500, "redaction_failure"),
)


class StatusProvider(Protocol):
    """The sanitized read surface; StatusViewService satisfies this."""

    def summary(self) -> OperationsSummary: ...


class ProjectionProvider(Protocol):
    """The bounded projection read surface (INFRA-350).

    ``ProjectionViewService`` (landing in views.py alongside this route)
    satisfies this. ``cursor`` is an opaque string token bound to journal
    identity entirely by the provider -- this module never parses,
    compares, or constructs one, only validates its shape before it is
    ever handed to the provider. ``changes`` also takes the route's own
    validated ``limit`` (1..500, default 500); the provider still applies
    its own server-side maximum, so a client can only narrow the bound.
    """

    def snapshot(
        self, project_keys: Sequence[str] | None
    ) -> ProjectionSnapshotView: ...

    def changes(self, cursor: str, *, limit: int) -> ProjectionChangesView: ...


# The identifier grammar the status views already allow for a curated
# alias/slug: letters, digits, ``-``, ``_``, ``.``, at most 64 characters.
_PROJECT_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_MAX_PROJECTION_PROJECT_KEYS = 8
_MAX_PROJECTION_CHANGES_LIMIT = 500
# Cursor token v10 (correction 56b3ed15, DESIGN B, adding a SIGNATURE
# and an explicit LIFETIME to v9's shape): base64url(JSON) carrying two
# sequence numbers, three FIXED-SIZE SHA-256 hex digests/identities (64
# or 32 hex characters each), an expiry (unix seconds), and one 32-byte
# HMAC-SHA256 signature (base64url, 43 characters) -- never a raw,
# unboundedly long ``event_id``/``payload_json`` -- so every real token
# is a FIXED, small size regardless of how long any event's own fields
# are: 444 bytes is the measured worst case (max int64 sequence
# numbers, the widest they can ever be). A token is honored for at
# most ``hermes_orchestrator.events.CURSOR_LIFETIME_SECONDS`` (7 days)
# from issuance -- an expired ``x`` refuses before any row is even
# read, regardless of this length bound. 512 leaves comfortable
# headroom while still being meaningfully bounded, opaque, and rejected
# outright past this.
_MAX_PROJECTION_CURSOR_LENGTH = 512
# Any ASCII control character (including the DEL 0x7F); whitespace is
# covered separately below since ``\s`` already spans the control-range
# whitespace characters (tab, newline, ...) this also has to reject.
_CONTROL_CHAR_PATTERN = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class RemoteDependencies:
    """Everything the operations app needs, injected by the wiring."""

    sessions: SessionService
    csrf: CsrfService
    policy: RemotePolicy
    status: StatusProvider
    confirmations: ConfirmationService
    credentials: RemoteCredentialService
    login_limiter: LoginRateLimiter
    bind_host: str = LOOPBACK_HOST
    # None keeps every existing wiring valid; the projection routes refuse
    # closed (503 projection_unavailable) until a provider is wired.
    projection: ProjectionProvider | None = None
    # INFRA-354: the task evidence read; None refuses closed (503
    # task_evidence_unavailable) and mounts no task page.
    task_evidence: DatabaseTaskEvidenceProvider | None = None
    # INFRA-353: the project registry pages (``/console/projects``). None
    # keeps every existing wiring valid and simply leaves them unmounted.
    projects: ProjectConsole | None = None
    # INFRA-355: read-only instance profile / worker model rollout view.
    # None refuses closed (503 profile_rollout_unavailable).
    profile_rollout: ProfileRolloutProvider | None = None
    # INFRA-352: the dashboard's inline task editor and its Linear drain.
    # None keeps every existing wiring valid; the dashboard then renders
    # read-only and the task routes refuse with a typed 503.
    task_edits: TaskEditService | None = None
    linear_sync: TaskLinearDrain | None = None
    # INFRA-560 slice A: the read-only board/explain/projects JSON API
    # (``GET /dashboard/api/board|explain/{id}|projects|projects/{key}/
    # archive-preview``) plus the slice D ``GET /dashboard/api/jobs`` read.
    # None refuses each with a typed 503 board_unavailable.
    board: BoardApi | None = None


@dataclass(frozen=True)
class ProjectConsole:
    """The INFRA-353 project pages' collaborators."""

    registry: ProjectRegistry
    starter: LaneStarter
    known_profiles: Callable[[], Collection[str]] = lambda: ()


class _PrepareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: str
    target: str
    parameters: dict[str, Any] = Field(default_factory=dict)


class _ConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation_id: str
    confirmation_phrase: str
    idempotency_key: str


def _fingerprint(request: Request) -> str:
    host = request.client.host if request.client else ""
    return f"{host}|{request.headers.get('user-agent', '')}"


def _parse_projection_project_keys(raw: str | None) -> tuple[str, ...] | None:
    """Parse the optional ``projects`` bound-selection query parameter.

    Absent -> ``None`` (the provider's default bounded selection).
    Present -> every comma-separated segment must be non-empty (a leading,
    trailing, or doubled comma yields an empty segment and is rejected
    rather than silently dropped), match the identifier grammar the
    status views allow, appear at most once, and the whole list must not
    exceed 8 keys; any violation is ``invalid_projects`` raised BEFORE the
    provider is ever called. A valid list is returned as a tuple in the
    caller's own order.
    """
    if raw is None:
        return None
    segments = raw.split(",")
    if not segments or len(segments) > _MAX_PROJECTION_PROJECT_KEYS:
        raise _ApiError(400, "invalid_projects")
    seen: set[str] = set()
    keys: list[str] = []
    for segment in segments:
        if not segment or not _PROJECT_KEY_PATTERN.match(segment):
            raise _ApiError(400, "invalid_projects")
        if segment in seen:
            raise _ApiError(400, "invalid_projects")
        seen.add(segment)
        keys.append(segment)
    return tuple(keys)


def _parse_projection_cursor(raw: str | None) -> str:
    """Parse the required opaque ``cursor`` query parameter.

    The cursor is an opaque token bound to journal identity entirely by
    the provider (docs/review-contract.md P1) -- this route never parses
    it as an integer or any other structured value, only validates its
    shape: present, non-empty, at most 512 characters
    (``_MAX_PROJECTION_CURSOR_LENGTH``), and free of whitespace or
    control characters. A valid token is passed through to the provider
    byte-for-byte unchanged; the provider itself additionally verifies
    the token's signature and rejects one issued more than
    ``hermes_orchestrator.events.CURSOR_LIFETIME_SECONDS`` (7 days) ago
    -- this route never inspects either.
    """
    if not raw:
        raise _ApiError(400, "invalid_cursor")
    if len(raw) > _MAX_PROJECTION_CURSOR_LENGTH:
        raise _ApiError(400, "invalid_cursor")
    if any(character.isspace() for character in raw) or _CONTROL_CHAR_PATTERN.search(
        raw
    ):
        raise _ApiError(400, "invalid_cursor")
    return raw


def _parse_projection_limit(raw: str | None) -> int:
    """Parse the optional ``limit`` query parameter (1..500, default 500).

    The validated value is threaded through, unchanged, to
    ``ProjectionProvider.changes(cursor, limit=...)``; the provider still
    retains its own server-side maximum, so a client-supplied limit can
    only narrow the bound, never widen it.
    """
    if raw is None:
        return _MAX_PROJECTION_CHANGES_LIMIT
    try:
        limit = int(raw)
    except ValueError:
        raise _ApiError(400, "invalid_limit") from None
    if not (1 <= limit <= _MAX_PROJECTION_CHANGES_LIMIT):
        raise _ApiError(400, "invalid_limit")
    return limit


def _read_projection(
    provider_call: Callable[..., Any], *args: Any, **kwargs: Any
) -> Any:
    """The typed projection failure boundary (P2).

    Every exception the provider raises, except an already-typed
    ``_ApiError``, is mapped to 503 ``projection_failed`` -- the same
    static body shape (``{"code": ...}``) every other typed error in this
    module uses, with no exception text, input, or internal state echoed.
    The mandatory security headers still apply: they are set by the
    module's own ``_security_headers`` middleware for every response,
    including one produced by the ``_ApiError`` exception handler this
    raises into, so no separate header application is needed here.
    """
    try:
        return provider_call(*args, **kwargs)
    except _ApiError:
        raise
    except Exception as error:
        raise _ApiError(503, "projection_failed") from error


def create_operations_app(dependencies: RemoteDependencies) -> FastAPI:
    """Build the loopback-only operations application."""

    if dependencies.bind_host != LOOPBACK_HOST:
        raise BindHostNotLoopback(
            "the operations console only ever binds the loopback address"
        )

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    def _authenticate(request: Request) -> SessionClaims:
        cookie = request.cookies.get(SESSION_COOKIE_NAME)
        if not cookie:
            raise _ApiError(401, "unauthorized")
        try:
            return dependencies.sessions.verify(cookie, _fingerprint(request))
        except RemoteAuthError as error:
            raise _ApiError(401, "unauthorized") from error

    def _require_csrf(request: Request, claims: SessionClaims) -> None:
        presented = request.headers.get("x-csrf-token", "")
        if not presented or not dependencies.csrf.verify(
            claims.session_id, presented
        ):
            raise _ApiError(403, "csrf_rejected")

    @app.middleware("http")
    async def _security_headers(request: Request, call_next) -> Response:
        response = await call_next(request)
        for header, value in _SECURITY_HEADERS.items():
            response.headers[header] = value
        return response

    @app.exception_handler(_ApiError)
    async def _api_error(request: Request, error: _ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=error.status_code, content={"code": error.code}
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(
        request: Request, error: RequestValidationError
    ) -> JSONResponse:
        # FastAPI's default 422 body echoes the offending input; this
        # handler replaces it with a static code.
        return JSONResponse(status_code=400, content={"code": "invalid_request"})

    def _service_error_handler(status_code: int, code: str):
        async def handler(request: Request, error: Exception) -> JSONResponse:
            return JSONResponse(status_code=status_code, content={"code": code})

        return handler

    for exception_type, status_code, code in _SERVICE_ERRORS:
        app.add_exception_handler(
            exception_type, _service_error_handler(status_code, code)
        )

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        # Unauthenticated liveness probe: static and value-free, so nothing
        # is disclosed; the security-header middleware still applies.
        return {"code": "ok"}

    @app.get("/api/status")
    async def status(request: Request) -> dict[str, Any]:
        _authenticate(request)
        decision = dependencies.policy.authorize(RemoteIntent.STATUS)
        if not decision.allowed:
            raise _ApiError(403, "forbidden_intent")
        return dependencies.status.summary().model_dump(mode="json")

    @app.get("/api/tasks/{project_key}/{issue_id}/evidence")
    async def task_evidence(
        request: Request, project_key: str, issue_id: str
    ) -> dict[str, Any]:
        """INFRA-354: one task's delivery evidence, recovery facts,
        contextual actions and action records -- the JSON twin of the
        console's ``/dashboard/tasks/...`` page. A pure read; refusals are
        401 unauthorized, 403 forbidden_intent, 503
        task_evidence_unavailable (no provider wired) and 404
        unknown_task (unknown project or malformed id, never echoed)."""
        _authenticate(request)
        decision = dependencies.policy.authorize(RemoteIntent.STATUS)
        if not decision.allowed:
            raise _ApiError(403, "forbidden_intent")
        if dependencies.task_evidence is None:
            raise _ApiError(503, "task_evidence_unavailable")
        page = dependencies.task_evidence.read(project_key, issue_id)
        if page is None:
            raise _ApiError(404, "unknown_task")
        page = screen_page(page)
        return page.as_dict(
            contextual_actions(page, dependencies.confirmations.available)
        )

    @app.get("/api/projection/snapshot")
    async def projection_snapshot(request: Request) -> dict[str, Any]:
        """Bounded read of the shared dashboard projection snapshot.

        Review-contract statement (docs/review-contract.md section 1):
        entry point is this route -- the console and CLI are planned to
        consume the same ``ProjectionProvider``, never a second read
        path; state change is none, this is a read-only projection over
        the existing durable event journal -- byte-for-byte, including
        no journal write for any redaction observed while rendering it;
        identity is the returned snapshot's own opaque ``cursor`` token
        (bound to journal identity entirely by the provider) together
        with its ``revision``, the events-sequence position it was built
        from -- never a timestamp or sample value; recovery is
        client-driven -- an explicit ``stale``/``truncated``/
        ``unavailable`` snapshot asks the caller to fetch again rather
        than infer branch, attempt, capacity or connectivity; refusal is
        401 unauthorized, 403 forbidden_intent, 400 invalid_projects
        (empty/duplicate/malformed/too many project keys, decided before
        the provider is ever called), 503 projection_unavailable (no
        provider wired), or 503 projection_failed (the provider raised),
        each a typed static code with no partial, inferred, or
        exception-derived body.
        """
        _authenticate(request)
        decision = dependencies.policy.authorize(RemoteIntent.STATUS)
        if not decision.allowed:
            raise _ApiError(403, "forbidden_intent")
        if dependencies.projection is None:
            raise _ApiError(503, "projection_unavailable")
        project_keys = _parse_projection_project_keys(
            request.query_params.get("projects")
        )
        view = _read_projection(dependencies.projection.snapshot, project_keys)
        return view.model_dump(mode="json")

    @app.get("/api/projection/changes")
    async def projection_changes(request: Request) -> dict[str, Any]:
        """Bounded cursor-based incremental refresh of the projection.

        Review-contract statement (docs/review-contract.md section 1):
        entry point is this route -- the console and CLI are planned to
        consume the same ``ProjectionProvider``, never a second read
        path; state change is none, this is a read-only projection over
        the existing durable event journal -- byte-for-byte, including
        no journal write for any redaction observed while rendering it;
        identity is the request's ``cursor``, an opaque string token
        bound to journal identity entirely by the provider (this route
        never parses it as an integer or any other structured value, only
        validates its shape, and passes it through unchanged), and the
        returned ``next_cursor``/``revision``; recovery is client-driven
        -- an ``expired``/``snapshot_required``/``truncated`` result asks
        the caller to fetch a fresh snapshot rather than infer the missed
        span. A cursor is SIGNED and carries an explicit lifetime: the
        provider honors one for at most
        ``hermes_orchestrator.events.CURSOR_LIFETIME_SECONDS`` (7 days)
        from the moment it was issued -- an older cursor, or one with any
        altered field, is reported as an ordinary expired/snapshot-
        required result, identical to any other refusal, never a
        distinct error code. Refusal is 401 unauthorized, 403
        forbidden_intent, 400 invalid_cursor (missing, empty, over 512
        characters, or containing whitespace/control characters), 400
        invalid_limit, 503 projection_unavailable (no provider wired), or
        503 projection_failed (the provider raised), each a typed static
        code with no partial, inferred, or exception-derived body. A
        refused request never invokes the provider.
        """
        _authenticate(request)
        decision = dependencies.policy.authorize(RemoteIntent.STATUS)
        if not decision.allowed:
            raise _ApiError(403, "forbidden_intent")
        if dependencies.projection is None:
            raise _ApiError(503, "projection_unavailable")
        cursor = _parse_projection_cursor(request.query_params.get("cursor"))
        limit = _parse_projection_limit(request.query_params.get("limit"))
        view = _read_projection(dependencies.projection.changes, cursor, limit=limit)
        return view.model_dump(mode="json")

    @app.get("/api/profile-rollout")
    async def profile_rollout(request: Request) -> dict[str, Any]:
        """INFRA-355 read of the instance development profile and each
        worker's/duo's desired versus effective model.

        Review-contract statement: entry point is this route (and
        ``/console/profiles``, which renders the same provider); state
        change is none -- one ``read_snapshot`` over the live database,
        no journal write; effective values come only from launched-seat
        package bindings, never from desired configuration; refusal is
        401 unauthorized, 403 forbidden_intent, 503
        profile_rollout_unavailable (no provider wired) or 503
        profile_rollout_failed (the provider raised), each a static code.
        Mutations (INFRA-513) go through the prepare/confirm routes.
        """
        _authenticate(request)
        if not dependencies.policy.authorize(RemoteIntent.STATUS).allowed:
            raise _ApiError(403, "forbidden_intent")
        if dependencies.profile_rollout is None:
            raise _ApiError(503, "profile_rollout_unavailable")
        try:
            view = dependencies.profile_rollout.snapshot()
        except Exception as error:
            raise _ApiError(503, "profile_rollout_failed") from error
        return view.model_dump(mode="json")

    @app.get("/api/profile-rollout/validate")
    async def profile_rollout_validate(request: Request) -> dict[str, Any]:
        """INFRA-513: validate a proposed instance profile edit
        (``?scope=&implementer_model=``) through the INFRA-282 owner.

        Review-contract statement: zero writes (a pure validation plus a
        read of the scope's current revision); the typed issues and the
        ``expected_revision`` an apply must present are returned. The
        apply itself goes through ``POST /api/commands/prepare`` and
        ``/confirm`` (intent ``profile_apply``, target ``profile:instance``).
        Refusals are the same static codes as ``GET /api/profile-rollout``
        plus 400 invalid_request for any other query parameter.
        """
        _authenticate(request)
        if not dependencies.policy.authorize(RemoteIntent.STATUS).allowed:
            raise _ApiError(403, "forbidden_intent")
        if dependencies.profile_rollout is None:
            raise _ApiError(503, "profile_rollout_unavailable")
        query = request.query_params
        if set(query) - {"scope", "implementer_model"}:
            raise _ApiError(400, "invalid_request")
        try:
            view = dependencies.profile_rollout.validate(
                query.get("scope", ""), query.get("implementer_model", "")
            )
        except Exception as error:
            raise _ApiError(503, "profile_rollout_failed") from error
        return view.model_dump(mode="json")

    @app.post("/api/commands/prepare")
    async def prepare(request: Request, body: _PrepareRequest) -> dict[str, Any]:
        claims = _authenticate(request)
        _require_csrf(request, claims)
        try:
            intent = RemoteIntent(body.intent)
        except ValueError:
            raise _ApiError(400, "invalid_intent") from None
        pending = dependencies.confirmations.prepare(
            RemoteCommand(
                intent=intent,
                target=body.target,
                parameters=body.parameters,
            ),
            session_id=claims.session_id,
        )
        return {
            "confirmation_id": pending.confirmation_id,
            "confirmation_phrase": pending.confirmation_phrase,
            "impact_summary": pending.impact_summary,
            "expires_at": pending.expires_at.isoformat(),
        }

    @app.post("/api/commands/confirm")
    async def confirm(request: Request, body: _ConfirmRequest) -> dict[str, Any]:
        claims = _authenticate(request)
        _require_csrf(request, claims)
        result = dependencies.confirmations.confirm(
            body.confirmation_id,
            body.confirmation_phrase,
            body.idempotency_key,
            session_id=claims.session_id,
        )
        return {
            "code": result.code,
            "correlation_id": result.correlation_id,
            "state": result.state,
        }

    # One local identity for every console router, so a CSRF token from
    # ``/dashboard/api/csrf`` verifies on the project API (INFRA-560).
    local_session_id = new_local_session_id()
    app.include_router(
        build_console_router(
            sessions=dependencies.sessions,
            csrf=dependencies.csrf,
            policy=dependencies.policy,
            status=dependencies.status,
            confirmations=dependencies.confirmations,
            credentials=dependencies.credentials,
            login_limiter=dependencies.login_limiter,
            # The console's loopback-only rules (the INFRA-284 cookie
            # ``Secure`` decision and the INFRA-356 locality check) read
            # the SAME bind host this app refused to be built without.
            bind_host=dependencies.bind_host,
            projection=dependencies.projection,
            task_edits=dependencies.task_edits,
            linear_sync=dependencies.linear_sync,
            task_evidence=dependencies.task_evidence,
            profile_rollout=dependencies.profile_rollout,
            projects_console=dependencies.projects is not None,
            board_api=dependencies.board,
            local_session_id=local_session_id,
        )
    )
    if dependencies.projects is not None:
        app.include_router(
            build_project_router(
                sessions=dependencies.sessions,
                csrf=dependencies.csrf,
                policy=dependencies.policy,
                registry=dependencies.projects.registry,
                starter=dependencies.projects.starter,
                bind_host=dependencies.bind_host,
                known_profiles=dependencies.projects.known_profiles,
                local_session_id=local_session_id,
            )
        )

    return app
