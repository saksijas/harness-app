"""Server-rendered mobile-first operations console (INFRA-176).

A thin HTML presentation layer over capabilities that already exist: reads
render the INFRA-174 sanitized views, and every mutation flows through the
INFRA-175 ``ConfirmationService`` prepare -> typed-phrase confirm path with
CSRF, idempotency keys, replay protection, and audits — the console adds no
intent, no policy grant, and no mutation path of its own. Plain HTML forms
carry the INFRA-173 CSRF token as a hidden field, so every flow works
without JavaScript. Templates render only sanitized view fields and static
codes; no caller input, exception text, or executor state ever reaches a
page.
"""

from __future__ import annotations

import ipaddress
import json
import re
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from typing import Any, Protocol

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from jinja2 import Environment, PackageLoader
from starlette.datastructures import FormData

from hermes_orchestrator.remote.auth import (
    SESSION_COOKIE_NAME,
    SESSION_LIFETIME,
    CsrfService,
    LoginRateLimiter,
    RateLimited,
    RemoteAuthError,
    RemoteCredentialService,
    SessionClaims,
    SessionService,
    cleared_session_cookie_header,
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
    RemoteCommandError,
    UnknownConfirmation,
    UnknownTarget,
    UnsupportedIntent,
)
from hermes_orchestrator.remote.policy import (
    ALLOWED_INTENTS,
    RemoteIntent,
    RemotePolicy,
)
from hermes_orchestrator.remote.profile_rollout import (
    NEEDS,
    OBSERVATION_LABELS,
    OPERATION_LABELS,
    SCOPE_LABELS,
    ProfileRolloutProvider,
)
from hermes_orchestrator.remote.task_page import (
    DatabaseTaskEvidenceProvider,
    contextual_actions,
    register_task_page_routes,
    screen_page,
)
from hermes_orchestrator.remote.views import (
    OperationsSummary,
    ProjectionSnapshotView,
    RedactionError,
    sanitize_plan,
)
from hermes_orchestrator.task_edits import (
    TaskEditRefused,
    TaskEditResult,
    TaskEditService,
)

#: INFRA-515: the only executor-state value the result page renders: a
#: worker revert's ``rotate-lead`` for the cell its reverted row left
#: waiting (``instance_profiles._filed_checkpoint_command``).
#: INFRA-582 slice 2: ``seat rotate`` is the same command's new spelling.
_NEXT_COMMAND = re.compile(
    r"hermes-orchestrator (?:rotate-lead|seat rotate) --cell [A-Za-z0-9:_.-]+"
)


@dataclass(frozen=True, slots=True)
class ConsoleField:
    """One labeled operator input on an action form."""

    name: str
    label: str
    input_type: str = "text"


@dataclass(frozen=True, slots=True)
class ConsoleAction:
    """One console action bound to an existing allowlisted intent."""

    slug: str
    title: str
    intent: RemoteIntent
    target_kind: str
    target_label: str
    fields: tuple[ConsoleField, ...] = ()


_PRIORITY = ConsoleField("priority", "Priority (1-4)", "number")
_ROLLOUT = ConsoleField("rollout_id", "Rollout", "number")

# The closed table of console actions. Every entry maps onto an intent that
# is already allowlisted and specced; the console can never name anything
# else, so a new action here without an existing capability fails loudly in
# prepare rather than widening the surface.
CONSOLE_ACTIONS: dict[str, ConsoleAction] = {
    action.slug: action
    for action in (
        ConsoleAction(
            "pause", "Pause project", RemoteIntent.PAUSE, "project", "Project"
        ),
        ConsoleAction(
            "resume", "Resume project", RemoteIntent.RESUME, "project", "Project"
        ),
        ConsoleAction("retry", "Retry issue", RemoteIntent.RETRY, "issue", "Issue"),
        ConsoleAction(
            "reprioritize",
            "Reprioritize issue",
            RemoteIntent.REPRIORITIZE,
            "issue",
            "Issue",
            (_PRIORITY,),
        ),
        ConsoleAction(
            "checkpoint",
            "Request checkpoint",
            RemoteIntent.REQUEST_CHECKPOINT,
            "project",
            "Project",
        ),
        ConsoleAction(
            "cleanup",
            "Request cleanup",
            RemoteIntent.REQUEST_CLEANUP,
            "project",
            "Project",
        ),
        ConsoleAction(
            "approve-stall",
            "Approve stall",
            RemoteIntent.APPROVE_STALL,
            "project",
            "Project",
        ),
        ConsoleAction(
            "queue",
            "Queue issue",
            RemoteIntent.QUEUE_ISSUE,
            "project",
            "Project",
            (ConsoleField("issue_id", "Issue"), _PRIORITY),
        ),
        # INFRA-513: instance development profile rollout. The profile
        # page posts these with the scope's current revision filled in;
        # the idempotency key is minted at prepare (see console_prepare).
        ConsoleAction(
            "profile-apply",
            "Apply development profile",
            RemoteIntent.PROFILE_APPLY,
            "profile",
            "Profile (instance)",
            (
                ConsoleField(
                    "scope",
                    "Scope (future_workers, new_duo_pairs, selected_workers "
                    "or orchestrator_replacement)",
                ),
                ConsoleField("implementer_model", "Implementer model"),
                ConsoleField(
                    "expected_revision",
                    "Current revision (base if none; empty for selected_workers)",
                ),
                # INFRA-515: selected_workers only (project|role|seat|
                # generation, comma-separated); the profile page posts one
                # checkbox value per ticked live worker.
                ConsoleField("workers", "Workers (selected_workers only)"),
                # INFRA-516: orchestrator_replacement only -- the active
                # orchestrator generation the page showed.
                ConsoleField(
                    "expected_generation",
                    "Orchestrator generation (orchestrator_replacement only)",
                ),
            ),
        ),
        ConsoleAction(
            "profile-retry",
            "Retry profile rollout",
            RemoteIntent.PROFILE_RETRY,
            "profile",
            "Profile (instance)",
            (_ROLLOUT,),
        ),
        ConsoleAction(
            "profile-revert",
            "Revert profile rollout",
            RemoteIntent.PROFILE_REVERT,
            "profile",
            "Profile (instance)",
            (_ROLLOUT,),
        ),
    )
}

# Structural invariant, checked at import time rather than left to a test to
# remember: every named action maps onto an allowlisted intent (the console
# can never widen the surface), and every allowlisted MUTATING intent (every
# member except the read-only STATUS) has a console action -- a capability
# that becomes allowed without a corresponding action here would otherwise
# be invisible on the phone surface with nothing to catch the omission.
_console_intents = frozenset(action.intent for action in CONSOLE_ACTIONS.values())
assert _console_intents <= ALLOWED_INTENTS, (
    "console action names a non-allowlisted intent"
)
# INFRA-352: EDIT_TASK's console surface is the dashboard's inline task
# editor (``/dashboard/api/tasks/...``), not a prepare/confirm action form.
_NON_ACTION_INTENTS = frozenset({RemoteIntent.STATUS, RemoteIntent.EDIT_TASK})
assert _console_intents >= (ALLOWED_INTENTS - _NON_ACTION_INTENTS), (
    "an allowlisted mutating intent has no console action"
)

_CONFIRM_FORM_KEYS = frozenset(
    {"confirmation_id", "confirmation_phrase", "idempotency_key", "csrf"}
)

# Service failures render as the same static codes and statuses the JSON
# surface maps in api.py; the exception messages themselves never render.
_SERVICE_ERROR_PAGES: tuple[tuple[type[Exception], int, str], ...] = (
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

_env = Environment(
    loader=PackageLoader("hermes_orchestrator.remote", "templates"),
    autoescape=True,
)

# The production CSP is default-src 'self' with no unsafe-inline, so all
# styling ships as this packaged same-origin stylesheet.
_STYLESHEET = (
    resources.files("hermes_orchestrator.remote")
    .joinpath("static/console.css")
    .read_text()
)


def _static_asset(relative_path: str) -> bytes:
    """Read a packaged static/vendor file's exact bytes at import time --
    every served-asset route below returns this unmodified, so the route's
    body and this file's on-disk bytes are always identical."""

    return (
        resources.files("hermes_orchestrator.remote")
        .joinpath(relative_path)
        .read_bytes()
    )


# INFRA-351 slice C2: the dashboard shell's own script/theme files, and
# every vendored file (see ``static/vendor/README.md`` and
# ``static/vendor/jo-ui/README.md`` for provenance and pinned versions).
# Same-origin, same production CSP as the stylesheet above.
_CONSOLE_JS = _static_asset("static/console.js")
_TASK_EDITOR_JS = _static_asset("static/task_editor.js")
_THEME_JS = _static_asset("static/theme.js")
_THEME_CSS = _static_asset("static/theme.css")
_VENDOR_README = _static_asset("static/vendor/README.md")
_VENDOR_ANIME_JS = _static_asset("static/vendor/anime-4.5.0.umd.min.js")
_VENDOR_ANIME_LICENSE = _static_asset("static/vendor/anime-LICENSE.md")
_VENDOR_JO_CSS = _static_asset("static/vendor/jo-ui/jo.css")
_VENDOR_JO_UI_JS = _static_asset("static/vendor/jo-ui/jo-ui.js")
_VENDOR_JO_TOKENS_CSS = _static_asset("static/vendor/jo-ui/tokens.css")
_VENDOR_JO_INTER_WOFF2 = _static_asset("static/vendor/jo-ui/InterVariable.woff2")
_VENDOR_JO_INTER_LICENSE = _static_asset("static/vendor/jo-ui/Inter-LICENSE.txt")
_VENDOR_JO_README = _static_asset("static/vendor/jo-ui/README.md")

# The bind host the operations app refuses to leave (see
# ``create_operations_app``'s ``BindHostNotLoopback`` guard); duplicated
# here, like other loopback literals across this codebase, so this module
# never needs to import from ``api`` (which imports this module).
_LOOPBACK_HOST = "127.0.0.1"


def _request_is_https(request: Request) -> bool:
    """True when THIS request is genuinely TLS, directly or via a
    TLS-terminating proxy in front of the loopback listener. Only the
    first, closest-to-the-client hop of ``X-Forwarded-Proto`` counts."""

    forwarded = request.headers.get("x-forwarded-proto", "")
    if forwarded.split(",")[0].strip().lower() == "https":
        return True
    return request.url.scheme == "https"


def _cookie_secure(request: Request, *, bind_host: str) -> bool:
    """Whether the session cookie this request's response sets or clears
    must carry ``Secure`` (INFRA-284).

    The managed local launch binds loopback plain HTTP: a browser talking
    to it in plain HTTP never gets to send a ``Secure`` cookie back, so an
    unconditional ``Secure`` here is the actual cause of the
    unauthorized-after-login defect (cookie issued, silently never
    returned). A non-loopback bind -- refused outright at app construction
    today, kept here as a second, independent gate -- or genuinely
    TLS-carried traffic must still get ``Secure``: remote access never
    downgrades just because this check exists.
    """

    return bind_host != _LOOPBACK_HOST or _request_is_https(request)


# INFRA-356: the ONE listener this app ever binds (see
# ``create_operations_app``'s ``BindHostNotLoopback`` guard) is also the
# backend a relay on this host forwards remote traffic INTO -- the
# supported remote path is literally ``tailscale serve --bg --yes
# http://127.0.0.1:8787`` (docs/operations/remote-access.md). A tailnet
# request therefore arrives with a 127.0.0.1 peer, so the peer address
# alone is NOT proof of locality and can never be the whole rule.
#
# A request is local only when EVERY independent signal agrees:
#   * the router was built for the loopback bind host;
#   * the listener that accepted the connection names a port (this
#     clause establishes the port the next one compares against; it does
#     not itself prove anything about the listener's address);
#   * the TCP peer is a loopback address;
#   * NO forwarding/relay header is present (presence always refuses --
#     a forwarding header is never read to GRANT locality, so forging
#     one cannot help an attacker);
#   * the Host header is EXACTLY "127.0.0.1:<that port>" or
#     "localhost:<that port>" (a DNS-rebound page reaches us with its
#     OWN name here, and Host cannot be set from script).
# Anything failing any clause gets exactly today's behaviour.
#
# Neither of the last two clauses can be dropped: against a hostile
# tailnet client the relay-header clause is the only gate (Tailscale
# Serve forwards the CLIENT's Host verbatim, so Host is attacker-chosen
# there), and against a browser driven by a DNS-rebinding page the Host
# clause is the only gate (that browser sends no forwarding header).
# What no clause can do is tell a header-less local relay -- a container,
# an ssh/socat forward, a proxy that sets no forwarding header -- apart
# from a local browser; see docs/operations/remote-access.md.

#: Exact header names that prove a relay, proxy or tunnel handled this
#: request rather than the browser talking to us directly.
_RELAY_HEADERS = frozenset(
    {
        "forwarded",
        "via",
        "cf-connecting-ip",
        "true-client-ip",
        "x-real-ip",
        "x-client-ip",
        "fastly-client-ip",
        "x-cluster-client-ip",
        "cdn-loop",
    }
)

#: Header-name prefixes with the same meaning, so a relay variant nobody
#: listed above (``X-Forwarded-Port``, ``Tailscale-Funnel-Request``,
#: ``Tailscale-Headers-Info``, a future ``Tailscale-User-*``) refuses too
#: rather than silently passing. This is a denylist and is therefore
#: incomplete by construction, so an entry is kept whenever it might
#: match something: a name that no relay sends costs one string compare
#: per request and can only ever refuse, which is the safe direction.
_RELAY_HEADER_PREFIXES = ("x-forwarded-", "tailscale-")


def _is_loopback_address(raw: str) -> bool:
    """True only for a literal loopback IP address (127.0.0.0/8, ``::1``,
    or an IPv4-mapped loopback). A name is never resolved."""

    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    return address.is_loopback


def _carries_relay_header(request: Request) -> bool:
    for name in request.headers:
        lowered = name.lower()
        if lowered in _RELAY_HEADERS or lowered.startswith(_RELAY_HEADER_PREFIXES):
            return True
    return False


def request_is_local(request: Request, *, bind_host: str) -> bool:
    """Whether this exact request provably originated on this host."""

    if bind_host != _LOOPBACK_HOST:
        return False
    server = request.scope.get("server")
    if not server or not isinstance(server[1], int):
        return False
    client = request.client
    if client is None or not _is_loopback_address(client.host):
        return False
    if _carries_relay_header(request):
        return False
    # The two authorities a browser ON THIS HOST can put in the URL bar,
    # compared as whole strings: no parsing, so no shape (a non-ASCII or
    # leading-zero port, a scope id, userinfo, a trailing dot) can be
    # read generously or raise. Every other loopback spelling -- [::1],
    # an IPv4-mapped address, another 127.0.0.0/8 address -- is
    # unreachable here, because this listener binds IPv4 127.0.0.1 only,
    # and is therefore refused rather than accommodated.
    return request.headers.get("host", "").lower() in (
        f"127.0.0.1:{server[1]}",
        f"localhost:{server[1]}",
    )


def new_local_session_id() -> str:
    """One process's local-console identity (INFRA-356), shared by every
    console router the app mounts (INFRA-560)."""

    return f"local-{secrets.token_urlsafe(16)}"


def _local_session_claims(session_id: str) -> SessionClaims:
    """The claims a locally-proven request is authorized under.

    No cookie is minted: locality is re-proven on every request, which is
    exactly why an expired, cleared or never-created cookie needs no
    operator step to recover. ``session_id`` is the router's own
    per-process random value, so the CSRF tokens and pending
    confirmations bound to it are unguessable and lapse on restart just
    as a cookie session does.
    """

    issued_at = datetime.now(UTC)
    return SessionClaims(
        session_id=session_id,
        issued_at=issued_at,
        expires_at=issued_at + SESSION_LIFETIME,
        fingerprint="",
    )


class StatusProvider(Protocol):
    """The sanitized read surface; StatusViewService satisfies this."""

    def summary(self) -> OperationsSummary: ...


class _PageError(Exception):
    """A console-level failure rendered as a static code, never a value."""

    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code


def _render(template: str, status_code: int = 200, **context: object) -> HTMLResponse:
    page = _env.get_template(template).render(**context)
    return HTMLResponse(page, status_code=status_code)


def _error(status_code: int, code: str) -> HTMLResponse:
    return _render("error.html", status_code=status_code, code=code)


def _service_error(error: Exception) -> HTMLResponse:
    for exception_type, status_code, code in _SERVICE_ERROR_PAGES:
        if isinstance(error, exception_type):
            return _error(status_code, code)
    raise error


def _fingerprint(request: Request) -> str:
    host = request.client.host if request.client else ""
    return f"{host}|{request.headers.get('user-agent', '')}"


def _dashboard_json(value: dict[str, Any]) -> str:
    # The dashboard's page config rendered into a JSON island; ``<`` is
    # escaped so no value can ever close its ``</script>`` container.
    return json.dumps(value, sort_keys=True).replace("<", "\\u003c")


class DashboardProjection(Protocol):
    """The live projection read the dashboard renders (INFRA-352 wires the
    same ``ProjectionViewService`` the ``/api/projection`` routes use)."""

    def snapshot(
        self, project_keys: Sequence[str] | None
    ) -> ProjectionSnapshotView: ...


class TaskLinearDrain(Protocol):
    """Runs pending Linear planning effects (``TaskLinearSync``)."""

    async def run(self, node_id: str | None = None, *, limit: int = 20) -> list: ...


def live_dashboard_snapshot(view: ProjectionSnapshotView) -> dict[str, Any]:
    """The dashboard's snapshot shape from the live projection.

    INFRA-560: this read carries no inline evidence/history -- a task with
    no bound issue has no delivery evidence by construction, so it is
    marked confirmed empty; an issue-bound task carries no evidence
    placeholder at all, since ``/dashboard/tasks/{project}/{issue}`` (and
    its JSON twin) own that read."""

    snapshot = view.model_dump(mode="json")
    for project in snapshot["projects"]:
        for task in project["tasks"]:
            task.setdefault("claims_available", True)
            if not task.get("issue_id"):
                # Delivery evidence is recorded against an issue; with
                # none bound it is confirmed empty. Planning-node history
                # is not part of this read, so it is named unavailable,
                # never empty.
                task.update(
                    evidence=[],
                    evidence_available=True,
                    history=[],
                    history_available=False,
                    evidence_unavailable=None,
                    history_unavailable=(
                        "no issue bound; planning history not projected"
                    ),
                )
    return snapshot


#: The exact JSON keys each task-edit operation accepts. ``create``'s
#: optional planning fields may be omitted; every other key is required.
_EDIT_BASE = frozenset({"request_id", "node_id", "expected_revision"})
_TASK_OPERATION_KEYS: dict[str, frozenset[str]] = {
    "create": frozenset(
        {
            "request_id",
            "project_key",
            "title",
            "scope",
            "acceptance",
            "priority",
            "milestone",
            "parent",
        }
    ),
    "edit": _EDIT_BASE | {"changes"},
    "dependency": _EDIT_BASE | {"prerequisite", "present"},
    "link": _EDIT_BASE | {"issue_id"},
    "unlink": _EDIT_BASE,
    "create_issue": _EDIT_BASE,
}

#: INFRA-357: where the service origin, a completed login and an already
#: signed-in login page land -- the live dashboard. The cmux console pane
#: harness opens beside the coordinator points at the origin
#: (``orchestrator_workspace.default_console_url``), so this one constant
#: decides what that pane shows.
DASHBOARD_PATH = "/dashboard"

#: The one CSRF scope every dashboard task-edit request is bound to.
_TASK_API_CSRF_PATH = "/dashboard/api/tasks"
_LIVE_DASHBOARD_PROJECTS_MAX = 8


def build_console_router(
    *,
    sessions: SessionService,
    csrf: CsrfService,
    policy: RemotePolicy,
    status: StatusProvider,
    confirmations: ConfirmationService,
    credentials: RemoteCredentialService,
    login_limiter: LoginRateLimiter,
    bind_host: str,
    task_evidence: DatabaseTaskEvidenceProvider | None = None,
    profile_rollout: ProfileRolloutProvider | None = None,
    projection: DashboardProjection | None = None,
    task_edits: TaskEditService | None = None,
    linear_sync: TaskLinearDrain | None = None,
    projects_console: bool = False,
    board_api: BoardApi | None = None,
    local_session_id: str | None = None,
) -> APIRouter:
    """Build the console routes over the injected existing services.

    ``projection``/``task_edits``/``linear_sync`` (INFRA-352) back the live
    dashboard and its inline task editor; each ``None`` renders the
    dashboard with that capability explicitly unavailable and refuses the
    corresponding JSON route with a typed 503. ``task_evidence`` (INFRA-354)
    also fills each graph task's evidence/history (INFRA-357).
    ``projects_console`` says whether the INFRA-353 ``/console/projects``
    router is mounted beside this one (the dashboard links to it only
    then). ``board_api`` (INFRA-560) backs ``GET /dashboard/api/board``,
    ``/explain/{issue_id}``, ``/projects``,
    ``/projects/{key}/archive-preview`` and ``/jobs``; ``None`` refuses
    each with a typed 503 ``board_unavailable``. Those five reads are
    local-only (``request_is_local``): they carry account and session
    ids and unscreened free text, so a remote cookie session is refused
    403 ``forbidden_intent``. ``GET /dashboard/api/status``,
    ``/tasks/{project}/{issue}/evidence`` and ``/profile-rollout``
    (INFRA-560 slice E) are the same, local-only, twins of the
    ``/api/*`` routes of the same purpose -- those keep their own
    INFRA-356 policy unchanged (401 for a cookie-less request, local or
    not) -- and call the exact service/handler each ``/api/*`` route
    calls (``status``/``task_evidence``/``profile_rollout``), never a
    second copy of that logic.

    ``bind_host`` decides, together with each request's own scheme,
    whether the session cookie that request's response carries must be
    ``Secure`` (see ``_cookie_secure``), and it is the first clause of
    ``request_is_local``. ``create_operations_app`` already refuses to
    build this app at all for any bind host but the loopback one, so
    today's single caller never has a different value to pass. It is
    required, with no default, precisely because the permissive value is
    the one that would be inherited by omission: a future second
    construction site must state its bind host rather than be handed the
    local-console rule by accident.
    """

    router = APIRouter()

    # INFRA-356: the identity every locally-proven request shares. Random
    # per process, so the CSRF tokens and pending confirmations bound to
    # it are unguessable and lapse on a daemon restart exactly as a
    # cookie session does; stable within one process, so no cookie, code
    # or bootstrap step is needed to keep the local console open. The app
    # passes one id to every console router (INFRA-560), so a token from
    # ``/dashboard/api/csrf`` verifies on the project API too.
    if local_session_id is None:
        local_session_id = new_local_session_id()

    def _cookie_claims(request: Request) -> SessionClaims | None:
        """What a presented session cookie proves, or ``None`` when there
        is no cookie, or it is forged, lapsed, revoked or for another
        client. The single place a cookie is read."""

        cookie = request.cookies.get(SESSION_COOKIE_NAME)
        if not cookie:
            return None
        try:
            return sessions.verify(cookie, _fingerprint(request))
        except RemoteAuthError:
            return None

    def _authenticate(request: Request) -> SessionClaims:
        # INFRA-356: locality is decided FIRST, so a local browser is
        # always the one local session. Checking the cookie first meant a
        # page rendered while a cookie was still valid carried tokens
        # bound to the cookie session, and the next POST after it lapsed
        # authenticated as local and had its own page's token refused.
        # This cannot confuse a remote session: a request that is local
        # came from this host, where the console is already open without
        # any credential, and the two sessions' CSRF tokens stay
        # non-interchangeable in both directions.
        if request_is_local(request, bind_host=bind_host):
            return _local_session_claims(local_session_id)
        claims = _cookie_claims(request)
        if claims is None:
            raise _PageError(401, "unauthorized")
        return claims

    def _require_csrf(claims: SessionClaims, form: FormData) -> None:
        presented = str(form.get("csrf") or "")
        if not presented or not csrf.verify(claims.session_id, presented):
            raise _PageError(403, "csrf_rejected")

    def _action(slug: str) -> ConsoleAction:
        action = CONSOLE_ACTIONS.get(slug)
        # An action whose intent the wired executor cannot serve is treated
        # exactly like an unknown one: it must not render a form that could
        # only fail at prepare. GET and POST routes all resolve through
        # this lookup, so the removal is total.
        if action is None or not confirmations.available(action.intent):
            raise _PageError(404, "unknown_action")
        return action

    if task_evidence is not None:
        # INFRA-354: the task evidence page, behind the SAME local-or-
        # cookie authentication, STATUS authorization and CSRF issuance
        # as every other console page; its actions post to the existing
        # prepare/confirm routes below.
        register_task_page_routes(
            router,
            provider=task_evidence,
            authenticate=_authenticate,
            status_allowed=lambda: policy.authorize(RemoteIntent.STATUS).allowed,
            csrf_for=lambda claims: csrf.issue(claims.session_id),
            available=confirmations.available,
            page_error=_PageError,
            render_error=_error,
        )

    @router.get("/static/console.css")
    async def console_stylesheet() -> Response:
        # Anonymous by design: the stylesheet is static presentation with
        # no data, and the login page needs it before any session exists.
        return Response(_STYLESHEET, media_type="text/css")

    # Every other same-origin asset the dashboard shell loads (INFRA-351
    # slice C2): the console's own script and theme files, and every
    # vendored file, byte-exact off disk. Anonymous by design, same as the
    # stylesheet above -- static, data-free presentation code the login
    # page's CSP already requires to run same-origin -- and explicit
    # routes rather than a generic static mount, so the served surface
    # stays a closed, reviewable list.
    @router.get("/static/console.js")
    async def console_script() -> Response:
        return Response(_CONSOLE_JS, media_type="text/javascript")

    @router.get("/static/task_editor.js")
    async def task_editor_script() -> Response:
        return Response(_TASK_EDITOR_JS, media_type="text/javascript")

    @router.get("/static/theme.js")
    async def theme_script() -> Response:
        return Response(_THEME_JS, media_type="text/javascript")

    @router.get("/static/theme.css")
    async def theme_stylesheet() -> Response:
        return Response(_THEME_CSS, media_type="text/css")

    @router.get("/static/vendor/README.md")
    async def vendor_readme() -> Response:
        return Response(_VENDOR_README, media_type="text/markdown")

    @router.get("/static/vendor/anime-4.5.0.umd.min.js")
    async def vendor_anime_js() -> Response:
        return Response(_VENDOR_ANIME_JS, media_type="text/javascript")

    @router.get("/static/vendor/anime-LICENSE.md")
    async def vendor_anime_license() -> Response:
        return Response(_VENDOR_ANIME_LICENSE, media_type="text/markdown")

    @router.get("/static/vendor/jo-ui/jo.css")
    async def vendor_jo_css() -> Response:
        return Response(_VENDOR_JO_CSS, media_type="text/css")

    @router.get("/static/vendor/jo-ui/jo-ui.js")
    async def vendor_jo_ui_js() -> Response:
        return Response(_VENDOR_JO_UI_JS, media_type="text/javascript")

    @router.get("/static/vendor/jo-ui/tokens.css")
    async def vendor_jo_tokens_css() -> Response:
        return Response(_VENDOR_JO_TOKENS_CSS, media_type="text/css")

    @router.get("/static/vendor/jo-ui/InterVariable.woff2")
    async def vendor_jo_inter_woff2() -> Response:
        return Response(_VENDOR_JO_INTER_WOFF2, media_type="font/woff2")

    @router.get("/static/vendor/jo-ui/Inter-LICENSE.txt")
    async def vendor_jo_inter_license() -> Response:
        return Response(_VENDOR_JO_INTER_LICENSE, media_type="text/plain")

    @router.get("/static/vendor/jo-ui/README.md")
    async def vendor_jo_readme() -> Response:
        return Response(_VENDOR_JO_README, media_type="text/markdown")

    # -- INFRA-352: live dashboard data and the inline task editor --------

    def _json_error(status_code: int, code: str, **detail: Any) -> JSONResponse:
        return JSONResponse(
            status_code=status_code,
            content={"code": code, **detail},
            headers={"Cache-Control": "no-store"},
        )

    def _live_snapshot(request: Request) -> dict[str, Any]:
        """The ``snapshot.json`` body: the projection with no inline
        evidence/history; the board/explain and task evidence reads are
        the evidence path."""

        assert projection is not None
        raw = request.query_params.get("projects")
        keys: tuple[str, ...] | None = None
        if raw:
            keys = tuple(dict.fromkeys(part for part in raw.split(",") if part))
            if not keys or len(keys) > _LIVE_DASHBOARD_PROJECTS_MAX:
                raise _PageError(400, "invalid_projects")
        return live_dashboard_snapshot(projection.snapshot(keys))

    def _task_api_claims(request: Request) -> SessionClaims:
        claims = _authenticate(request)
        if not policy.authorize(RemoteIntent.EDIT_TASK).allowed:
            raise _PageError(403, "forbidden_intent")
        presented = request.headers.get("x-csrf-token", "")
        if not presented or not csrf.verify(
            claims.session_id, presented, path=_TASK_API_CSRF_PATH
        ):
            raise _PageError(403, "csrf_rejected")
        return claims

    def _result_body(result: TaskEditResult) -> dict[str, Any]:
        body = result.as_dict()
        body["plan"] = sanitize_plan(result.plan, lambda details: None)
        return body

    async def _task_call(request: Request, operation: str) -> JSONResponse:
        """One task-edit request: authenticate, CSRF, parse the JSON body,
        call the ``TaskEditService`` operation, and answer with the
        committed result or the typed refusal (zero writes)."""

        try:
            _task_api_claims(request)
        except _PageError as error:
            return _json_error(error.status_code, error.code)
        if task_edits is None:
            return _json_error(503, "task_edits_unavailable")
        try:
            body = await request.json()
        except ValueError:
            return _json_error(400, "invalid_request")
        if not isinstance(body, dict):
            return _json_error(400, "invalid_request")
        keys = _TASK_OPERATION_KEYS[operation]
        required = keys - {"scope", "acceptance", "priority", "milestone", "parent"}
        if set(body) - keys or not required <= set(body):
            return _json_error(400, "invalid_request")
        try:
            result = {
                "create": task_edits.create_task,
                "edit": task_edits.edit_task,
                "dependency": task_edits.set_dependency,
                "link": task_edits.link_linear,
                "unlink": task_edits.unlink_linear,
                "create_issue": task_edits.create_linear_issue,
            }[operation](**body)
        except TypeError:
            return _json_error(400, "invalid_request")
        except TaskEditRefused as refusal:
            detail = dict(refusal.detail)
            if isinstance(detail.get("current"), dict):
                detail["current"] = sanitize_plan(detail["current"], lambda d: None)
            return _json_error(refusal.status, refusal.code, **detail)
        return JSONResponse(
            content=_result_body(result), headers={"Cache-Control": "no-store"}
        )

    @router.get("/dashboard/snapshot.json")
    async def dashboard_snapshot(request: Request) -> JSONResponse:
        """The live dashboard's refresh read (polled every few seconds).
        Read-only; the same projection the page was rendered from.

        INFRA-560: this poll inlines no task's evidence/history -- the
        board/explain JSON routes and the task evidence read are the
        evidence path; ``plan``, ``revision`` and ``cursor`` (and every
        other projection field) are unchanged.
        """

        try:
            _authenticate(request)
            if not policy.authorize(RemoteIntent.STATUS).allowed:
                raise _PageError(403, "forbidden_intent")
            if projection is None:
                raise _PageError(503, "projection_unavailable")
            snapshot = _live_snapshot(request)
        except _PageError as error:
            return _json_error(error.status_code, error.code)
        except Exception:
            return _json_error(503, "projection_failed")
        return JSONResponse(content=snapshot, headers={"Cache-Control": "no-store"})

    # -- INFRA-560 slice A: board/explain/projects JSON reads -------------
    #
    # These reuse the SAME projection ``explain.build_board``/
    # ``explain_issue`` the ``harness board``/``explain issue`` CLI
    # commands render -- there is no second work-graph projection -- and
    # ``ProjectRegistry.list_projects``/``archive_preview`` for the
    # project reads; see ``board_api.BoardApi``. Every route below shares
    # this router's own local-or-cookie ``_authenticate`` and the STATUS
    # intent, and is then LOCAL-ONLY (``_board_read``): its bodies carry
    # account/session ids and unscreened free text the tailnet console
    # must not see, so a remote cookie session is refused 403
    # ``forbidden_intent`` -- the same locality check the project writes
    # use.

    def _local_status_read(request: Request) -> None:
        """Authenticate, authorize STATUS, and require a local request (or
        raise the typed refusal). The shared gate every LOCAL-ONLY
        ``/dashboard/api`` read (board/explain/projects/jobs here, and the
        INFRA-560 slice E project-panel reads below) builds on."""

        _authenticate(request)
        if not policy.authorize(RemoteIntent.STATUS).allowed:
            raise _PageError(403, "forbidden_intent")
        if not request_is_local(request, bind_host=bind_host):
            raise _PageError(403, "forbidden_intent")

    def _board_read(request: Request) -> BoardApi:
        """``_local_status_read`` plus the wired ``BoardApi`` (or raise the
        typed refusal)."""

        _local_status_read(request)
        if board_api is None:
            raise _PageError(503, "board_unavailable")
        return board_api

    @router.get("/dashboard/api/board")
    async def dashboard_board(request: Request) -> JSONResponse:
        """``explain.build_board`` for one ``?project=`` key. Refusals:
        401 unauthorized, 403 forbidden_intent (no STATUS grant, or not a
        local request), 503 board_unavailable (no
        provider wired), 400 invalid_project (missing/empty), 404
        unknown_project, 503 board_failed (the provider raised)."""

        try:
            api = _board_read(request)
            project = request.query_params.get("project") or ""
            if not project:
                raise _PageError(400, "invalid_project")
            board = api.board(project)
            if board is None:
                raise _PageError(404, "unknown_project")
        except _PageError as error:
            return _json_error(error.status_code, error.code)
        except Exception:
            return _json_error(503, "board_failed")
        return JSONResponse(
            content={"project": project, "board": board},
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/dashboard/api/explain/{issue_id}")
    async def dashboard_explain(request: Request, issue_id: str) -> JSONResponse:
        """``explain.explain_issue`` for one issue id of a configured
        project. Refusals: 401 unauthorized, 403 forbidden_intent (no
        STATUS grant, or not a local request), 503 board_unavailable (no
        provider wired), 404 unknown_issue (no such issue, or one outside
        this console's configured projects), 503 board_failed (the
        provider raised)."""

        try:
            explanation = _board_read(request).explain_issue(issue_id)
            if explanation is None:
                raise _PageError(404, "unknown_issue")
        except _PageError as error:
            return _json_error(error.status_code, error.code)
        except Exception:
            return _json_error(503, "board_failed")
        return JSONResponse(
            content={"issue_id": issue_id, "explain": explanation},
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/dashboard/api/projects")
    async def dashboard_projects(request: Request) -> JSONResponse:
        """Every configured or registered project. Refusals: 401
        unauthorized, 403 forbidden_intent (no STATUS grant, or not a
        local request), 503 board_unavailable (no
        board provider wired), 503 projects_unavailable (no registry
        wired), 503 projects_failed (the registry raised)."""

        try:
            projects = _board_read(request).projects()
            if projects is None:
                raise _PageError(503, "projects_unavailable")
        except _PageError as error:
            return _json_error(error.status_code, error.code)
        except Exception:
            return _json_error(503, "projects_failed")
        return JSONResponse(
            content={"projects": projects}, headers={"Cache-Control": "no-store"}
        )

    @router.get("/dashboard/api/projects/{project_key}/archive-preview")
    async def dashboard_project_archive_preview(
        request: Request, project_key: str
    ) -> JSONResponse:
        """The INFRA-353 archive wind-down preview. Refusals: 401
        unauthorized, 403 forbidden_intent (no STATUS grant, or not a
        local request), 503 board_unavailable (no
        board provider wired), 503 projects_unavailable (no registry
        wired), 404 unknown_project, 503 projects_failed (the registry
        raised)."""

        try:
            api = _board_read(request)
            preview = api.archive_preview(project_key)
            if preview is None:
                if api.registry is None:
                    raise _PageError(503, "projects_unavailable")
                raise _PageError(404, "unknown_project")
        except _PageError as error:
            return _json_error(error.status_code, error.code)
        except Exception:
            return _json_error(503, "projects_failed")
        return JSONResponse(content=preview, headers={"Cache-Control": "no-store"})

    @router.get("/dashboard/api/jobs")
    async def dashboard_jobs(request: Request) -> JSONResponse:
        """INFRA-560 slice D: every INFRA-559 ``background_jobs`` row, the
        same read (``background_jobs.read_job_rows``) the ``board`` CLI
        renders; a row ``config/jobs.yaml`` no longer names is marked
        ``configured: false``. Refusals: 401 unauthorized, 403
        forbidden_intent (no STATUS grant, or not a local request), 503
        board_unavailable (no provider wired), 503 jobs_failed (the read
        raised)."""

        try:
            jobs = _board_read(request).jobs()
        except _PageError as error:
            return _json_error(error.status_code, error.code)
        except Exception:
            return _json_error(503, "jobs_failed")
        return JSONResponse(content=jobs, headers={"Cache-Control": "no-store"})

    # -- INFRA-560 slice E: local-only twins of three /api/* JSON reads ---
    #
    # ``GET /api/status``, ``/api/tasks/{project}/{issue}/evidence`` and
    # ``/api/profile-rollout`` (``remote/api.py``) keep the INFRA-356
    # policy unchanged -- a cookie-less local request is 401
    # unauthorized there, same as any other remote caller. The dashboard
    # page still needs these three reads, so each gets a LOCAL-ONLY
    # twin here, gated by the SAME ``_local_status_read`` the board reads
    # above use (so, per that gate, a remote cookie session is refused
    # here too, exactly as it is for the board), and each calls the exact
    # service/handler the ``/api/*`` route calls -- ``status.summary()``,
    # ``task_evidence.read(...)`` + ``screen_page``/``contextual_actions``,
    # and ``profile_rollout.snapshot()`` -- never a second copy of that
    # logic.

    @router.get("/dashboard/api/status")
    async def dashboard_status(request: Request) -> JSONResponse:
        """The local-only twin of ``GET /api/status``. Refusals: 401
        unauthorized, 403 forbidden_intent (no STATUS grant, or not a
        local request)."""

        try:
            _local_status_read(request)
        except _PageError as error:
            return _json_error(error.status_code, error.code)
        return JSONResponse(
            content=status.summary().model_dump(mode="json"),
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/dashboard/api/tasks/{project_key}/{issue_id}/evidence")
    async def dashboard_task_evidence(
        request: Request, project_key: str, issue_id: str
    ) -> JSONResponse:
        """The local-only twin of ``GET /api/tasks/{project}/{issue}/
        evidence``. Refusals: 401 unauthorized, 403 forbidden_intent (no
        STATUS grant, or not a local request), 503
        task_evidence_unavailable (no provider wired) and 404
        unknown_task (unknown project or malformed id, never echoed)."""

        try:
            _local_status_read(request)
            if task_evidence is None:
                raise _PageError(503, "task_evidence_unavailable")
            page = task_evidence.read(project_key, issue_id)
            if page is None:
                raise _PageError(404, "unknown_task")
        except _PageError as error:
            return _json_error(error.status_code, error.code)
        page = screen_page(page)
        return JSONResponse(
            content=page.as_dict(contextual_actions(page, confirmations.available)),
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/dashboard/api/profile-rollout")
    async def dashboard_profile_rollout(request: Request) -> JSONResponse:
        """The local-only twin of ``GET /api/profile-rollout``. Refusals:
        401 unauthorized, 403 forbidden_intent (no STATUS grant, or not a
        local request), 503 profile_rollout_unavailable (no provider
        wired) or 503 profile_rollout_failed (the provider raised)."""

        try:
            _local_status_read(request)
            if profile_rollout is None:
                raise _PageError(503, "profile_rollout_unavailable")
            try:
                view = profile_rollout.snapshot()
            except Exception as error:
                raise _PageError(503, "profile_rollout_failed") from error
        except _PageError as error:
            return _json_error(error.status_code, error.code)
        return JSONResponse(
            content=view.model_dump(mode="json"),
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/dashboard/api/csrf")
    async def dashboard_csrf(request: Request) -> JSONResponse:
        """A fresh task-edit CSRF token for this session -- the page asks
        again after a daemon restart lapsed its local session."""

        try:
            claims = _authenticate(request)
        except _PageError as error:
            return _json_error(error.status_code, error.code)
        return JSONResponse(
            content={"csrf": csrf.issue(claims.session_id, path=_TASK_API_CSRF_PATH)},
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/dashboard/api/tasks")
    async def dashboard_task_create(request: Request) -> JSONResponse:
        return await _task_call(request, "create")

    @router.post("/dashboard/api/tasks/edit")
    async def dashboard_task_edit(request: Request) -> JSONResponse:
        return await _task_call(request, "edit")

    @router.post("/dashboard/api/tasks/dependency")
    async def dashboard_task_dependency(request: Request) -> JSONResponse:
        return await _task_call(request, "dependency")

    @router.post("/dashboard/api/tasks/linear-link")
    async def dashboard_task_link(request: Request) -> JSONResponse:
        return await _task_call(request, "link")

    @router.post("/dashboard/api/tasks/linear-unlink")
    async def dashboard_task_unlink(request: Request) -> JSONResponse:
        return await _task_call(request, "unlink")

    @router.post("/dashboard/api/tasks/linear-create")
    async def dashboard_task_linear_create(request: Request) -> JSONResponse:
        return await _task_call(request, "create_issue")

    @router.post("/dashboard/api/tasks/linear-sync")
    async def dashboard_task_linear_sync(request: Request) -> JSONResponse:
        """Drain (or retry) the pending Linear effects of one task. The
        local edit is already committed; this only reports and advances
        its external projection."""

        try:
            _task_api_claims(request)
        except _PageError as error:
            return _json_error(error.status_code, error.code)
        if linear_sync is None:
            return _json_error(503, "linear_sync_unavailable")
        try:
            body = await request.json()
        except ValueError:
            return _json_error(400, "invalid_request")
        node_id = body.get("node_id") if isinstance(body, dict) else None
        if not isinstance(node_id, str) or not node_id.startswith("roadmap:"):
            return _json_error(400, "invalid_request")
        try:
            outcomes = await linear_sync.run(node_id, limit=5)
        except Exception:
            # No token, no routing, a transport the drain could not even
            # start: every effect is left exactly as found and stays
            # visible as pending in the plan.
            return _json_error(503, "linear_sync_failed")
        return JSONResponse(
            content={"outcomes": [outcome.as_dict() for outcome in outcomes]},
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/dashboard", response_class=HTMLResponse)
    async def dashboard(request: Request) -> HTMLResponse:
        """INFRA-357: the product dashboard is ALWAYS the live projection
        (the console harness opens beside the coordinator lands here).
        When the projection is not wired or cannot be read the page still
        renders -- with no projects and the reason named -- so the
        navigation to the other console surfaces stays usable and nothing
        is invented. ``?source=live`` (the INFRA-352 opt-in) is accepted
        and means the same thing; the former ``?fixture=`` sample data and
        the ``/dashboard/mockup`` design route are gone (INFRA-560)."""

        try:
            claims = _authenticate(request)
            if not policy.authorize(RemoteIntent.STATUS).allowed:
                raise _PageError(403, "forbidden_intent")
        except _PageError as error:
            return _error(error.status_code, error.code)
        # INFRA-560: the page is a thin shell; its script reads every fact
        # from the JSON endpoints (snapshot.json first), so nothing of the
        # projection is inlined here -- only this page config.
        # M7: a remote (non-local, tailnet) session renders read-only --
        # every local-only read already refuses it 403 -- so ``editable``
        # also requires ``request_is_local``.
        editable = (
            projection is not None
            and task_edits is not None
            and policy.authorize(RemoteIntent.EDIT_TASK).allowed
            and request_is_local(request, bind_host=bind_host)
        )
        config = {
            "editable": editable,
            "linear_sync": linear_sync is not None,
            "csrf": csrf.issue(claims.session_id, path=_TASK_API_CSRF_PATH)
            if editable
            else None,
            "projects": request.query_params.get("projects"),
            "projects_console": projects_console,
            "profiles_console": profile_rollout is not None,
            "jobs": board_api is not None,
        }
        return _render("console.html", config_json=_dashboard_json(config))

    @router.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request) -> Response:
        if _cookie_claims(request) is not None:
            return RedirectResponse(DASHBOARD_PATH, status_code=303)
        return _render("login.html")

    @router.post("/login", response_class=HTMLResponse)
    async def login_submit(request: Request) -> Response:
        form = await request.form()
        if set(form.keys()) != {"passcode"}:
            return _error(400, "invalid_request")
        address = request.client.host if request.client else ""
        fingerprint = _fingerprint(request)
        # The limiter is consulted before any verification so a locked-out
        # client learns nothing about the submitted value.
        try:
            login_limiter.check(address, fingerprint)
        except RateLimited:
            return _error(429, "rate_limited")
        if not credentials.verify(str(form["passcode"])):
            login_limiter.record_failure(address, fingerprint)
            return _render("login.html", status_code=401, failed=True)
        login_limiter.record_success(address, fingerprint)
        cookie = sessions.create(
            fingerprint, secure=_cookie_secure(request, bind_host=bind_host)
        )
        # The redirect target is a fixed internal path, never caller input.
        response = RedirectResponse(DASHBOARD_PATH, status_code=303)
        response.headers.append("set-cookie", cookie.header_value())
        return response

    @router.post("/logout", response_class=HTMLResponse)
    async def logout(request: Request) -> Response:
        try:
            claims = _authenticate(request)
            form = await request.form()
            _require_csrf(claims, form)
            if set(form.keys()) != {"csrf"}:
                raise _PageError(400, "invalid_request")
        except _PageError as error:
            return _error(error.status_code, error.code)
        sessions.revoke(claims.session_id)
        cookie_claims = _cookie_claims(request)
        if cookie_claims is not None and cookie_claims.session_id != claims.session_id:
            # A local browser that had also signed in authenticates as
            # the local session, so revoking that alone would leave its
            # cookie session usable by a copy of the cookie until it
            # lapsed. Logging out revokes what the request proved.
            sessions.revoke(cookie_claims.session_id)
        # INFRA-356: the service origin, not /login. The cookie has just
        # been cleared, so a relayed browser is sent on to /login from
        # there exactly as before, while a local browser -- which needs no
        # credential -- is sent back to the console instead of being
        # stranded on a passcode form it cannot usefully fill in.
        response = RedirectResponse("/", status_code=303)
        response.headers.append(
            "set-cookie",
            cleared_session_cookie_header(
                secure=_cookie_secure(request, bind_host=bind_host)
            ),
        )
        return response

    @router.get("/", response_class=HTMLResponse)
    async def root(request: Request) -> Response:
        # Opening the service origin routes by session state alone. Both
        # redirect targets are fixed internal literals, and the anonymous
        # branch renders nothing, so no summary data exists before auth.
        # INFRA-356: a provably local browser is never sent to a login
        # page; every other request keeps today's cookie-only redirect.
        if (
            request_is_local(request, bind_host=bind_host)
            or _cookie_claims(request) is not None
        ):
            return RedirectResponse(DASHBOARD_PATH, status_code=303)
        return RedirectResponse("/login", status_code=303)

    @router.get("/projects/{project_key}", response_class=HTMLResponse)
    async def console_project(request: Request, project_key: str) -> HTMLResponse:
        try:
            _authenticate(request)
            if not policy.authorize(RemoteIntent.STATUS).allowed:
                raise _PageError(403, "forbidden_intent")
            summary = status.summary()
        except _PageError as error:
            return _error(error.status_code, error.code)
        except RedactionError as error:
            return _service_error(error)
        project = next(
            (
                item
                for item in summary.projects
                if item.project_alias == project_key
            ),
            None,
        )
        if project is None:
            # Static code only: the requested key never renders.
            return _error(404, "unknown_project")
        # Every rendered value comes from the sanitized view rows filtered
        # by the matched alias, never from the path parameter itself.
        alias = project.project_alias
        return _render(
            "project.html",
            project=project,
            workers=[i for i in summary.workers if i.project_alias == alias],
            queue=[i for i in summary.queue if i.project_alias == alias],
            reviews=[i for i in summary.reviews if i.project_alias == alias],
            stalls=[i for i in summary.stalls if i.project_alias == alias],
        )

    @router.get("/console", response_class=HTMLResponse)
    async def console_status(request: Request) -> HTMLResponse:
        try:
            claims = _authenticate(request)
            if not policy.authorize(RemoteIntent.STATUS).allowed:
                raise _PageError(403, "forbidden_intent")
            summary = status.summary()
        except _PageError as error:
            return _error(error.status_code, error.code)
        except RedactionError as error:
            return _service_error(error)
        return _render(
            "status.html",
            summary=summary,
            # Only capabilities the wired executor actually serves render;
            # the closed table itself stays intact as the naming boundary.
            actions=[
                action
                for action in CONSOLE_ACTIONS.values()
                if confirmations.available(action.intent)
            ],
            csrf=csrf.issue(claims.session_id),
        )

    @router.get("/console/profiles", response_class=HTMLResponse)
    async def console_profiles(request: Request) -> HTMLResponse:
        # INFRA-355/513: the page reads; ``?scope=&implementer_model=``
        # validates an edit (zero writes) and, when valid, renders the
        # apply form that posts to the existing profile-apply
        # prepare/confirm action. Scopes whose owner operation is missing
        # stay disabled with that operation named.
        try:
            claims = _authenticate(request)
            if not policy.authorize(RemoteIntent.STATUS).allowed:
                raise _PageError(403, "forbidden_intent")
            if profile_rollout is None:
                raise _PageError(503, "profile_rollout_unavailable")
            query = request.query_params
            if set(query) - {"scope", "implementer_model"}:
                raise _PageError(400, "invalid_request")
            try:
                view = profile_rollout.snapshot()
                validation = (
                    profile_rollout.validate(
                        query.get("scope", ""), query.get("implementer_model", "")
                    )
                    if query
                    else None
                )
            except Exception as error:
                raise _PageError(503, "profile_rollout_failed") from error
        except _PageError as error:
            return _error(error.status_code, error.code)
        return _render(
            "profile_rollout.html",
            rollout=view,
            validation=validation,
            needs=NEEDS,
            observation_labels=OBSERVATION_LABELS,
            scope_labels=SCOPE_LABELS,
            operation_labels=OPERATION_LABELS,
            rollout_actions={
                slug: confirmations.available(CONSOLE_ACTIONS[slug].intent)
                for slug in ("profile-apply", "profile-retry", "profile-revert")
            },
            csrf=csrf.issue(claims.session_id),
        )

    @router.get("/console/actions/{slug}", response_class=HTMLResponse)
    async def console_action_form(request: Request, slug: str) -> HTMLResponse:
        try:
            claims = _authenticate(request)
            action = _action(slug)
        except _PageError as error:
            return _error(error.status_code, error.code)
        return _render(
            "action_form.html", action=action, csrf=csrf.issue(claims.session_id)
        )

    @router.post("/console/actions/{slug}/prepare", response_class=HTMLResponse)
    async def console_prepare(request: Request, slug: str) -> HTMLResponse:
        try:
            claims = _authenticate(request)
            action = _action(slug)
            form = await request.form()
            _require_csrf(claims, form)
            allowed = {"target", "csrf"} | {field.name for field in action.fields}
            # INFRA-515: ``workers`` is a set of checkboxes, so a
            # profile-apply form carries it once per ticked worker and
            # not at all when none is (every broadcast-scope apply).
            multi = (
                {"workers"}
                if action.intent is RemoteIntent.PROFILE_APPLY
                else set()
            )
            # INFRA-516: only the orchestrator scope's form carries
            # ``expected_generation``; absent means empty.
            optional = (
                {"expected_generation"}
                if action.intent is RemoteIntent.PROFILE_APPLY
                else set()
            )
            if set(form.keys()) | multi | optional != allowed:
                raise _PageError(400, "invalid_request")
            parameters = {
                field.name: str(form.get(field.name, ""))
                for field in action.fields
                if field.name not in multi
            }
            if multi:
                parameters["workers"] = ",".join(
                    str(value) for value in form.getlist("workers") if str(value)
                )
            if action.intent is RemoteIntent.QUEUE_ISSUE:
                # The operator never chooses the instruction identity: it is
                # minted once per prepare and persisted with the stored
                # parameters, so an idempotent retry keeps the original
                # identity while distinct submissions get distinct values,
                # each bound to the preparing session.
                parameters["operator_instruction_id"] = (
                    f"console-{claims.session_id}-{secrets.token_urlsafe(16)}"
                )
            if action.intent is RemoteIntent.PROFILE_APPLY:
                # INFRA-513: same discipline -- the rollout's idempotency
                # key is minted once per prepare and stored with the
                # confirmation, so a confirm retry replays the same apply.
                parameters["idempotency_key"] = (
                    f"console-{claims.session_id}-{secrets.token_urlsafe(16)}"
                )
            pending = confirmations.prepare(
                RemoteCommand(
                    intent=action.intent,
                    target=f"{action.target_kind}:{form['target']}",
                    parameters=parameters,
                ),
                session_id=claims.session_id,
            )
        except _PageError as error:
            return _error(error.status_code, error.code)
        except (RemoteCommandError, RedactionError) as error:
            return _service_error(error)
        # The idempotency key is minted once per rendered confirm form, so a
        # double-tapped submit retries the same key and executes exactly once.
        return _render(
            "confirm.html",
            action=action,
            phrase=pending.confirmation_phrase,
            impact=pending.impact_summary,
            expires_at=pending.expires_at.isoformat(),
            confirmation_id=pending.confirmation_id,
            idempotency_key=secrets.token_urlsafe(16),
            csrf=csrf.issue(claims.session_id),
        )

    @router.post("/console/actions/{slug}/confirm", response_class=HTMLResponse)
    async def console_confirm(request: Request, slug: str) -> HTMLResponse:
        try:
            claims = _authenticate(request)
            _action(slug)
            form = await request.form()
            _require_csrf(claims, form)
            if set(form.keys()) != _CONFIRM_FORM_KEYS:
                raise _PageError(400, "invalid_request")
            result = confirmations.confirm(
                str(form["confirmation_id"]),
                str(form["confirmation_phrase"]),
                str(form["idempotency_key"]),
                session_id=claims.session_id,
            )
        except _PageError as error:
            return _error(error.status_code, error.code)
        except (RemoteCommandError, RedactionError) as error:
            return _service_error(error)
        # Executor state values never render; the page carries only the
        # static result code and the correlation id -- plus, INFRA-515, a
        # worker revert's ``next_command`` (the ``rotate-lead`` that
        # finishes a Builder rotation the reverted row filed), shown only
        # when it is exactly that closed-grammar command.
        next_command = result.state.get("next_command")
        return _render(
            "result.html",
            code=result.code,
            correlation_id=result.correlation_id,
            next_command=(
                next_command
                if isinstance(next_command, str)
                and _NEXT_COMMAND.fullmatch(next_command)
                else None
            ),
        )

    return router
