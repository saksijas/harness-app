"""Loopback-only operations API tests (INFRA-175).

The app is exercised in-process through httpx's ASGI transport — no real
socket is ever bound; the loopback guard is tested via configuration
alone. Requests run on the test's own event loop so the temp sqlite
database keeps its same-thread ownership. Auth uses the INFRA-173 fakes,
status uses a canned sanitized summary, and commands run against a temp
sqlite database with a recording executor.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pydantic
import pytest

from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.hermes_tools import HermesCommandResult
from hermes_orchestrator.lead_children import LeadChildTracker
from hermes_orchestrator.project_work_graph import (
    WorkGraphStore,
    issue_node_id,
    roadmap_node_id,
)
from hermes_orchestrator.remote.api import (
    _MAX_PROJECTION_CURSOR_LENGTH,
    BindHostNotLoopback,
    RemoteDependencies,
    create_operations_app,
)
from hermes_orchestrator.remote.auth import (
    REMOTE_SERVICE,
    SESSION_COOKIE_NAME,
    CsrfService,
    LoginRateLimiter,
    RemoteCredentialService,
    SessionService,
)
from hermes_orchestrator.remote.commands import ConfirmationService
from hermes_orchestrator.remote.policy import AuthorizationDecision, RemotePolicy
from hermes_orchestrator.remote.serve import build_console_dependencies
from hermes_orchestrator.remote.views import (
    FORBIDDEN_VALUE_TERMS,
    REDACTED_PLACEHOLDER,
    DatabaseProjectionSource,
    OperationsSummary,
    ProjectView,
    SystemOperatingStateView,
)
from hermes_orchestrator.work_claims import WorkClaims
from tests.remote.test_auth import FakeClock, FakeKeychain

# --- INFRA-350 projection fakes ---------------------------------------------
#
# A1 (INFRA-350) is landing ProjectionSnapshotView/ProjectionChangesView and
# ProjectionViewService in views.py/test_views.py concurrently with this
# slice. These local stand-ins satisfy the same shape the real pydantic
# views will (``.model_dump(mode="json")`` over the fields the routes
# forward verbatim) without stubbing anything into views.py itself.


class FakeProjectionSnapshotView(pydantic.BaseModel):
    cursor: str = "snap-cursor-1"
    revision: int
    generated_at: str
    projects: tuple[dict, ...] = ()
    truncated: bool = False
    stale: bool = False
    unavailable: tuple[str, ...] = ()


class FakeProjectionChangesView(pydantic.BaseModel):
    cursor: str
    next_cursor: str
    revision: int
    expired: bool = False
    snapshot_required: bool = False
    changed_project_keys: tuple[str, ...] = ()
    changed_task_ids: tuple[str, ...] = ()
    event_count: int = 0
    truncated: bool = False


# A fixed multi-event backlog the fake ``changes`` bounds by whatever
# ``limit`` the route threads through -- five events available lets a
# ``limit=1`` request prove it is actually honored (event_count == 1,
# truncated == True) rather than discarded (P2).
_FAKE_CHANGES_EVENT_COUNT = 5


class FakeProjectionProvider:
    """Stands in for ProjectionViewService, shaped to the CONTRACT this
    slice codes against (opaque string cursor, provider-owned ``limit``)
    ahead of the INFRA-350 A1 slice landing the real service in views.py.
    """

    def __init__(self) -> None:
        self.snapshot_calls: list[tuple[str, ...] | None] = []
        self.changes_calls: list[tuple[str, int]] = []
        self.raise_on_snapshot: Exception | None = None
        self.raise_on_changes: Exception | None = None

    def snapshot(
        self, project_keys: tuple[str, ...] | None
    ) -> FakeProjectionSnapshotView:
        self.snapshot_calls.append(project_keys)
        if self.raise_on_snapshot is not None:
            raise self.raise_on_snapshot
        return FakeProjectionSnapshotView(
            revision=42,
            generated_at="2026-09-16T00:00:00Z",
            projects=(),
            truncated=False,
            stale=False,
            unavailable=(),
        )

    def changes(self, cursor: str, *, limit: int) -> FakeProjectionChangesView:
        self.changes_calls.append((cursor, limit))
        if self.raise_on_changes is not None:
            raise self.raise_on_changes
        bounded_count = min(limit, _FAKE_CHANGES_EVENT_COUNT)
        return FakeProjectionChangesView(
            cursor=cursor,
            next_cursor=f"{cursor}+{bounded_count}",
            revision=42,
            expired=False,
            snapshot_required=False,
            changed_project_keys=("demo",),
            changed_task_ids=tuple(f"t-{i}" for i in range(bounded_count)),
            event_count=bounded_count,
            truncated=bounded_count < _FAKE_CHANGES_EVENT_COUNT,
        )


class DenyStatusPolicy:
    """A policy double that denies every intent, including STATUS."""

    def authorize(self, intent) -> AuthorizationDecision:
        return AuthorizationDecision(
            allowed=False, intent=intent, reason="denied for test"
        )

CLIENT_ADDRESS = ("127.0.0.1", 9999)
USER_AGENT = "operator-console"
FINGERPRINT = f"{CLIENT_ADDRESS[0]}|{USER_AGENT}"

EXPECTED_HEADERS = {
    "cache-control": "no-store",
    "content-security-policy": (
        "default-src 'self'; frame-ancestors 'none'; form-action 'self'"
    ),
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "permissions-policy": (
        "camera=(), microphone=(), geolocation=(), payment=()"
    ),
}


class FakeStatus:
    """Sanitized summary provider standing in for StatusViewService."""

    def summary(self) -> OperationsSummary:
        return OperationsSummary(
            projects=(
                ProjectView(project_alias="demo", state="active", age_seconds=4),
            ),
            workers=(),
            queue=(),
            resources=None,
            reviews=(),
            stalls=(),
            system_state=SystemOperatingStateView(
                intent="on", phase="on", reason="", execution_allowed=True
            ),
            project_pauses=(),
        )


class FakeTargets:
    def exists(self, kind: str, name: str) -> bool:
        return (kind, name) == ("project", "demo")


class SimulatedCrash(RuntimeError):
    """Stands in for a process death at the mutation boundary."""


class FakeExecutor:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.crash_next = False

    def supports(self, intent: str) -> bool:
        return True

    def execute(self, raw: object) -> HermesCommandResult:
        self.calls.append(dict(raw))
        if self.crash_next:
            self.crash_next = False
            raise SimulatedCrash("process died before persistence")
        return HermesCommandResult(
            f"corr-{len(self.calls)}", "accepted", {"outcome": "applied"}
        )


@dataclass
class Harness:
    app: object
    sessions: SessionService
    csrf_service: CsrfService
    clock: FakeClock
    executor: FakeExecutor
    database: Database
    clients: list[httpx.AsyncClient] = field(default_factory=list)
    projection: FakeProjectionProvider | None = None

    def _client(self) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(self.app, client=CLIENT_ADDRESS),
            base_url="http://testserver",
            headers={"user-agent": USER_AGENT},
        )
        self.clients.append(client)
        return client

    def anonymous_client(self) -> httpx.AsyncClient:
        return self._client()

    def authenticated_client(self) -> httpx.AsyncClient:
        client = self._client()
        cookie = self.sessions.create(FINGERPRINT)
        claims = self.sessions.verify(cookie.value, FINGERPRINT)
        client.cookies.set(SESSION_COOKIE_NAME, cookie.value)
        client.csrf = self.csrf_service.issue(claims.session_id)
        client.executor = self.executor
        return client

    async def aclose(self) -> None:
        for client in self.clients:
            await client.aclose()


@pytest.fixture
def harness(tmp_path: Path):
    clock = FakeClock()
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    database = Database.open(tmp_path / "state.db")
    executor = FakeExecutor()
    confirmations = ConfirmationService(
        database=database,
        events=EventStore(database),
        policy=RemotePolicy(),
        targets=FakeTargets(),
        executor=executor,
        now=clock.now,
    )
    dependencies = RemoteDependencies(
        sessions=SessionService(keychain=keychain, now=clock.now),
        csrf=CsrfService(keychain=keychain),
        policy=RemotePolicy(),
        status=FakeStatus(),
        confirmations=confirmations,
        credentials=RemoteCredentialService(keychain=keychain),
        login_limiter=LoginRateLimiter(now=clock.now),
    )
    built = Harness(
        app=create_operations_app(dependencies),
        sessions=dependencies.sessions,
        csrf_service=dependencies.csrf,
        clock=clock,
        executor=executor,
        database=database,
    )
    yield built
    database.close()


@pytest.fixture
def projection_harness(tmp_path: Path):
    """Same wiring as ``harness``, with a fake projection provider wired."""
    clock = FakeClock()
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    database = Database.open(tmp_path / "state.db")
    executor = FakeExecutor()
    confirmations = ConfirmationService(
        database=database,
        events=EventStore(database),
        policy=RemotePolicy(),
        targets=FakeTargets(),
        executor=executor,
        now=clock.now,
    )
    projection = FakeProjectionProvider()
    dependencies = RemoteDependencies(
        sessions=SessionService(keychain=keychain, now=clock.now),
        csrf=CsrfService(keychain=keychain),
        policy=RemotePolicy(),
        status=FakeStatus(),
        confirmations=confirmations,
        credentials=RemoteCredentialService(keychain=keychain),
        login_limiter=LoginRateLimiter(now=clock.now),
        projection=projection,
    )
    built = Harness(
        app=create_operations_app(dependencies),
        sessions=dependencies.sessions,
        csrf_service=dependencies.csrf,
        clock=clock,
        executor=executor,
        database=database,
        projection=projection,
    )
    yield built
    database.close()


@pytest.fixture
def projection_denied_harness(tmp_path: Path):
    """A projection provider wired behind a policy that denies STATUS."""
    clock = FakeClock()
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    database = Database.open(tmp_path / "state.db")
    executor = FakeExecutor()
    confirmations = ConfirmationService(
        database=database,
        events=EventStore(database),
        policy=RemotePolicy(),
        targets=FakeTargets(),
        executor=executor,
        now=clock.now,
    )
    projection = FakeProjectionProvider()
    dependencies = RemoteDependencies(
        sessions=SessionService(keychain=keychain, now=clock.now),
        csrf=CsrfService(keychain=keychain),
        policy=DenyStatusPolicy(),
        status=FakeStatus(),
        confirmations=confirmations,
        credentials=RemoteCredentialService(keychain=keychain),
        login_limiter=LoginRateLimiter(now=clock.now),
        projection=projection,
    )
    built = Harness(
        app=create_operations_app(dependencies),
        sessions=dependencies.sessions,
        csrf_service=dependencies.csrf,
        clock=clock,
        executor=executor,
        database=database,
        projection=projection,
    )
    yield built
    database.close()


async def prepare_pause(client: httpx.AsyncClient) -> dict:
    response = await client.post(
        "/api/commands/prepare",
        json={"intent": "pause", "target": "project:demo"},
        headers={"x-csrf-token": client.csrf},
    )
    assert response.status_code == 200
    return response.json()


async def confirm_pause(
    client: httpx.AsyncClient, idempotency_key: str
) -> httpx.Response:
    pending = await prepare_pause(client)
    return await client.post(
        "/api/commands/confirm",
        json={
            "confirmation_id": pending["confirmation_id"],
            "confirmation_phrase": "PAUSE DEMO",
            "idempotency_key": idempotency_key,
        },
        headers={"x-csrf-token": client.csrf},
    )


# --- authentication ---------------------------------------------------------


@pytest.mark.asyncio
async def test_status_requires_authentication(harness: Harness) -> None:
    try:
        response = await harness.anonymous_client().get("/api/status")
    finally:
        await harness.aclose()

    assert response.status_code == 401
    assert response.json() == {"code": "unauthorized"}


@pytest.mark.asyncio
async def test_expired_session_is_unauthorized(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        harness.clock.advance(seconds=900)
        response = await client.get("/api/status")
    finally:
        await harness.aclose()

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_mutations_require_authentication(harness: Harness) -> None:
    try:
        response = await harness.anonymous_client().post(
            "/api/commands/prepare",
            json={"intent": "pause", "target": "project:demo"},
        )
    finally:
        await harness.aclose()

    assert response.status_code == 401


# --- status -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_authenticated_status_is_no_store(harness: Harness) -> None:
    try:
        response = await harness.authenticated_client().get("/api/status")
    finally:
        await harness.aclose()

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_status_renders_only_sanitized_view_fields(harness: Harness) -> None:
    try:
        body = (await harness.authenticated_client().get("/api/status")).json()
    finally:
        await harness.aclose()

    assert body["projects"] == [
        {"project_alias": "demo", "state": "active", "age_seconds": 4}
    ]
    assert set(body) == {
        "projects",
        "workers",
        "queue",
        "resources",
        "reviews",
        "stalls",
        "system_state",
        "project_pauses",
    }


# --- headers and bind guard -------------------------------------------------


@pytest.mark.asyncio
async def test_security_headers_are_present_on_every_response(
    harness: Harness,
) -> None:
    try:
        anonymous = harness.anonymous_client()
        authenticated = harness.authenticated_client()
        responses = [
            await anonymous.get("/api/status"),
            await authenticated.get("/api/status"),
            await anonymous.get("/api/definitely-not-a-route"),
            await authenticated.post(
                "/api/commands/confirm",
                json={"confirmation_id": 7},
                headers={"x-csrf-token": authenticated.csrf},
            ),
        ]
    finally:
        await harness.aclose()

    for response in responses:
        for header, value in EXPECTED_HEADERS.items():
            assert response.headers.get(header) == value, (
                response.request.url,
                header,
            )


def test_non_loopback_bind_hosts_are_rejected_at_startup(harness: Harness) -> None:
    for bad_host in ("0.0.0.0", "localhost", "192.168.1.4", "::1"):
        with pytest.raises(BindHostNotLoopback):
            create_operations_app(
                RemoteDependencies(
                    sessions=harness.sessions,
                    csrf=harness.csrf_service,
                    policy=RemotePolicy(),
                    status=FakeStatus(),
                    confirmations=None,
                    credentials=RemoteCredentialService(
                        keychain=FakeKeychain()
                    ),
                    login_limiter=LoginRateLimiter(),
                    bind_host=bad_host,
                )
            )


# --- CSRF -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mutations_without_csrf_are_rejected(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        missing = await client.post(
            "/api/commands/prepare",
            json={"intent": "pause", "target": "project:demo"},
        )
        wrong = await client.post(
            "/api/commands/prepare",
            json={"intent": "pause", "target": "project:demo"},
            headers={"x-csrf-token": "nonce.not-a-real-mac"},
        )
    finally:
        await harness.aclose()

    assert missing.status_code == 403
    assert wrong.status_code == 403
    assert missing.json() == {"code": "csrf_rejected"}
    assert harness.executor.calls == []


@pytest.mark.asyncio
async def test_csrf_from_another_session_is_rejected(harness: Harness) -> None:
    try:
        first = harness.authenticated_client()
        second = harness.authenticated_client()
        response = await first.post(
            "/api/commands/prepare",
            json={"intent": "pause", "target": "project:demo"},
            headers={"x-csrf-token": second.csrf},
        )
    finally:
        await harness.aclose()

    assert response.status_code == 403


# --- confirmation flow ------------------------------------------------------


@pytest.mark.asyncio
async def test_mutation_requires_csrf_and_confirmation(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        pending = await prepare_pause(client)
        assert pending["confirmation_phrase"] == "PAUSE DEMO"
        denied = await client.post(
            "/api/commands/confirm",
            json={
                "confirmation_id": pending["confirmation_id"],
                "confirmation_phrase": "wrong",
                "idempotency_key": "key-1",
            },
            headers={"x-csrf-token": client.csrf},
        )
    finally:
        await harness.aclose()

    assert denied.status_code == 409
    assert harness.executor.calls == []


@pytest.mark.asyncio
async def test_retried_confirm_with_same_key_executes_once(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        pending = await prepare_pause(client)
        payload = {
            "confirmation_id": pending["confirmation_id"],
            "confirmation_phrase": "PAUSE DEMO",
            "idempotency_key": "same-key",
        }
        headers = {"x-csrf-token": client.csrf}
        first = await client.post(
            "/api/commands/confirm", json=payload, headers=headers
        )
        second = await client.post(
            "/api/commands/confirm", json=payload, headers=headers
        )
    finally:
        await harness.aclose()

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json() == second.json()
    assert len(harness.executor.calls) == 1


@pytest.mark.asyncio
async def test_key_reuse_for_a_different_confirmation_conflicts(
    harness: Harness,
) -> None:
    try:
        client = harness.authenticated_client()
        first = await confirm_pause(client, "same-key")
        second = await confirm_pause(client, "same-key")
    finally:
        await harness.aclose()

    assert first.status_code == 200
    assert second.status_code == 409
    assert second.json() == {"code": "idempotency_key_conflict"}
    assert len(harness.executor.calls) == 1


@pytest.mark.asyncio
async def test_unresolved_claimed_execution_fails_closed(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        pending = await prepare_pause(client)
        payload = {
            "confirmation_id": pending["confirmation_id"],
            "confirmation_phrase": "PAUSE DEMO",
            "idempotency_key": "key-1",
        }
        headers = {"x-csrf-token": client.csrf}
        harness.executor.crash_next = True
        with pytest.raises(SimulatedCrash):
            await client.post(
                "/api/commands/confirm", json=payload, headers=headers
            )
        retry = await client.post(
            "/api/commands/confirm", json=payload, headers=headers
        )
    finally:
        await harness.aclose()

    assert retry.status_code == 409
    assert retry.json() == {"code": "execution_unresolved"}
    assert len(harness.executor.calls) == 1


@pytest.mark.asyncio
async def test_expired_confirmation_is_rejected(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        pending = await prepare_pause(client)
        harness.clock.advance(seconds=121)
        response = await client.post(
            "/api/commands/confirm",
            json={
                "confirmation_id": pending["confirmation_id"],
                "confirmation_phrase": "PAUSE DEMO",
                "idempotency_key": "key-1",
            },
            headers={"x-csrf-token": client.csrf},
        )
    finally:
        await harness.aclose()

    assert response.status_code == 410
    assert harness.executor.calls == []


@pytest.mark.asyncio
async def test_replayed_confirmation_is_rejected(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        pending = await prepare_pause(client)
        payload = {
            "confirmation_id": pending["confirmation_id"],
            "confirmation_phrase": "PAUSE DEMO",
            "idempotency_key": "key-1",
        }
        headers = {"x-csrf-token": client.csrf}
        first = await client.post(
            "/api/commands/confirm", json=payload, headers=headers
        )
        replayed = await client.post(
            "/api/commands/confirm",
            json={**payload, "idempotency_key": "key-2"},
            headers=headers,
        )
    finally:
        await harness.aclose()

    assert first.status_code == 200
    assert replayed.status_code == 409
    assert len(harness.executor.calls) == 1


@pytest.mark.asyncio
async def test_confirming_another_sessions_command_is_unknown(
    harness: Harness,
) -> None:
    try:
        owner = harness.authenticated_client()
        intruder = harness.authenticated_client()
        pending = await prepare_pause(owner)
        response = await intruder.post(
            "/api/commands/confirm",
            json={
                "confirmation_id": pending["confirmation_id"],
                "confirmation_phrase": "PAUSE DEMO",
                "idempotency_key": "key-1",
            },
            headers={"x-csrf-token": intruder.csrf},
        )
    finally:
        await harness.aclose()

    assert response.status_code == 404
    assert harness.executor.calls == []


# --- policy and validation --------------------------------------------------


@pytest.mark.asyncio
async def test_forbidden_intent_is_denied_and_never_executes(
    harness: Harness,
) -> None:
    try:
        client = harness.authenticated_client()
        response = await client.post(
            "/api/commands/prepare",
            json={"intent": "shell", "target": "project:demo"},
            headers={"x-csrf-token": client.csrf},
        )
    finally:
        await harness.aclose()

    assert response.status_code == 403
    assert response.json() == {"code": "forbidden_intent"}
    assert harness.executor.calls == []


@pytest.mark.asyncio
async def test_unknown_intent_is_a_client_error_not_a_crash(
    harness: Harness,
) -> None:
    try:
        client = harness.authenticated_client()
        response = await client.post(
            "/api/commands/prepare",
            json={"intent": "frobnicate", "target": "project:demo"},
            headers={"x-csrf-token": client.csrf},
        )
    finally:
        await harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "invalid_intent"}


@pytest.mark.asyncio
async def test_unknown_target_is_rejected(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        response = await client.post(
            "/api/commands/prepare",
            json={"intent": "pause", "target": "project:ghost"},
            headers={"x-csrf-token": client.csrf},
        )
    finally:
        await harness.aclose()

    assert response.status_code == 404
    assert response.json() == {"code": "unknown_target"}


@pytest.mark.asyncio
async def test_validation_errors_never_echo_the_input(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        response = await client.post(
            "/api/commands/confirm",
            json={"confirmation_id": {"sneaky": "hunter2-value"}},
            headers={"x-csrf-token": client.csrf},
        )
    finally:
        await harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "invalid_request"}
    assert "hunter2" not in response.text


# --- redaction --------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_forbidden_term_appears_in_any_response_body(
    harness: Harness,
) -> None:
    try:
        anonymous = harness.anonymous_client()
        client = harness.authenticated_client()
        csrf_headers = {"x-csrf-token": client.csrf}
        responses = [
            await anonymous.get("/api/status"),
            await client.get("/api/status"),
            await client.post(
                "/api/commands/prepare",
                json={"intent": "pause", "target": "project:demo"},
                headers=csrf_headers,
            ),
            await client.post(
                "/api/commands/prepare",
                json={"intent": "credentials", "target": "project:demo"},
                headers=csrf_headers,
            ),
            await client.post(
                "/api/commands/prepare",
                json={"intent": "pause", "target": "project:ghost"},
                headers=csrf_headers,
            ),
            await client.post(
                "/api/commands/confirm",
                json={"confirmation_id": 7},
                headers=csrf_headers,
            ),
            await confirm_pause(client, "clean-key"),
            await anonymous.post(
                "/api/commands/prepare",
                json={"intent": "pause", "target": "project:demo"},
            ),
        ]
    finally:
        await harness.aclose()

    for response in responses:
        lowered = response.text.lower()
        for term in FORBIDDEN_VALUE_TERMS:
            assert term not in lowered, (response.request.url, term)


# --- intent-specific parameters (packet 2) ----------------------------------


@pytest.mark.asyncio
async def test_prepare_accepts_intent_specific_parameters(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        response = await client.post(
            "/api/commands/prepare",
            json={
                "intent": "queue_issue",
                "target": "project:demo",
                "parameters": {
                    "issue_id": "ENG-7",
                    "priority": 2,
                    "operator_instruction_id": "chat-7",
                },
            },
            headers={"x-csrf-token": client.csrf},
        )
    finally:
        await harness.aclose()

    assert response.status_code == 200
    assert response.json()["confirmation_phrase"] == "QUEUE_ISSUE DEMO"


@pytest.mark.asyncio
async def test_missing_required_parameters_are_a_static_code(
    harness: Harness,
) -> None:
    try:
        client = harness.authenticated_client()
        response = await client.post(
            "/api/commands/prepare",
            json={
                "intent": "queue_issue",
                "target": "project:demo",
                "parameters": {"issue_id": "hunter2-issue"},
            },
            headers={"x-csrf-token": client.csrf},
        )
    finally:
        await harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "invalid_parameters"}
    assert "hunter2" not in response.text
    assert harness.executor.calls == []


@pytest.mark.asyncio
async def test_incompatible_intent_target_pair_is_a_static_code(
    harness: Harness,
) -> None:
    try:
        client = harness.authenticated_client()
        response = await client.post(
            "/api/commands/prepare",
            json={"intent": "retry", "target": "project:demo"},
            headers={"x-csrf-token": client.csrf},
        )
    finally:
        await harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "incompatible_target"}
    assert harness.executor.calls == []


@pytest.mark.asyncio
async def test_status_cannot_be_prepared_as_a_mutation(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        response = await client.post(
            "/api/commands/prepare",
            json={"intent": "status", "target": "project:demo"},
            headers={"x-csrf-token": client.csrf},
        )
    finally:
        await harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "unsupported_intent"}
    assert harness.executor.calls == []


# --- projection snapshot/changes (INFRA-350 A2) ------------------------------


@pytest.mark.asyncio
async def test_projection_snapshot_returns_provider_view(
    projection_harness: Harness,
) -> None:
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/snapshot"
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 200
    body = response.json()
    assert body["revision"] == 42
    assert body["projects"] == []
    assert projection_harness.projection.snapshot_calls == [None]


@pytest.mark.asyncio
async def test_projection_snapshot_requires_authentication(
    projection_harness: Harness,
) -> None:
    try:
        response = await projection_harness.anonymous_client().get(
            "/api/projection/snapshot"
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 401
    assert response.json() == {"code": "unauthorized"}
    assert projection_harness.projection.snapshot_calls == []


@pytest.mark.asyncio
async def test_projection_snapshot_denied_by_policy_is_forbidden(
    projection_denied_harness: Harness,
) -> None:
    try:
        response = await projection_denied_harness.authenticated_client().get(
            "/api/projection/snapshot"
        )
    finally:
        await projection_denied_harness.aclose()

    assert response.status_code == 403
    assert response.json() == {"code": "forbidden_intent"}
    assert projection_denied_harness.projection.snapshot_calls == []


@pytest.mark.asyncio
async def test_projection_snapshot_without_provider_is_unavailable(
    harness: Harness,
) -> None:
    try:
        response = await harness.authenticated_client().get(
            "/api/projection/snapshot"
        )
    finally:
        await harness.aclose()

    assert response.status_code == 503
    assert response.json() == {"code": "projection_unavailable"}


@pytest.mark.asyncio
async def test_projection_snapshot_accepts_bound_project_list(
    projection_harness: Harness,
) -> None:
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/snapshot", params={"projects": "demo,other-1"}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 200
    assert projection_harness.projection.snapshot_calls == [("demo", "other-1")]


@pytest.mark.asyncio
async def test_projection_snapshot_rejects_too_many_projects(
    projection_harness: Harness,
) -> None:
    too_many = ",".join(f"p{i}" for i in range(9))
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/snapshot", params={"projects": too_many}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "invalid_projects"}
    assert projection_harness.projection.snapshot_calls == []


@pytest.mark.asyncio
async def test_projection_snapshot_rejects_bad_characters(
    projection_harness: Harness,
) -> None:
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/snapshot", params={"projects": "bad key!"}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "invalid_projects"}


@pytest.mark.asyncio
async def test_projection_snapshot_rejects_too_long_key(
    projection_harness: Harness,
) -> None:
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/snapshot", params={"projects": "a" * 65}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "invalid_projects"}


@pytest.mark.asyncio
async def test_projection_snapshot_rejects_trailing_comma(
    projection_harness: Harness,
) -> None:
    """A trailing comma yields an empty interior segment; the old parser
    silently dropped it, letting ``demo,`` through as ``("demo",)``."""
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/snapshot", params={"projects": "demo,"}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "invalid_projects"}
    assert projection_harness.projection.snapshot_calls == []


@pytest.mark.asyncio
async def test_projection_snapshot_rejects_empty_interior_segment(
    projection_harness: Harness,
) -> None:
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/snapshot", params={"projects": "demo,,other"}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "invalid_projects"}
    assert projection_harness.projection.snapshot_calls == []


@pytest.mark.asyncio
async def test_projection_snapshot_rejects_duplicate_keys(
    projection_harness: Harness,
) -> None:
    """``demo,demo`` used to succeed and return a duplicated tuple."""
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/snapshot", params={"projects": "demo,demo"}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "invalid_projects"}
    assert projection_harness.projection.snapshot_calls == []


@pytest.mark.asyncio
async def test_projection_snapshot_provider_failure_is_projection_failed(
    projection_harness: Harness,
) -> None:
    projection_harness.projection.raise_on_snapshot = RuntimeError(
        "a very secret internal detail xyz123"
    )
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/snapshot"
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 503
    assert response.json() == {"code": "projection_failed"}
    assert "xyz123" not in response.text
    for header, value in EXPECTED_HEADERS.items():
        assert response.headers[header] == value
    # Refused, not retried: the provider was asked exactly once.
    assert projection_harness.projection.snapshot_calls == [None]


@pytest.mark.asyncio
async def test_projection_changes_passes_cursor_through(
    projection_harness: Harness,
) -> None:
    """The cursor is an opaque token: a non-numeric value must pass
    through byte-for-byte unchanged (P1), and the default limit (server
    max, 500) is what reaches the provider when the client omits it."""
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/changes", params={"cursor": "cursor-token-abc123"}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 200
    body = response.json()
    assert body["cursor"] == "cursor-token-abc123"
    assert body["next_cursor"] == "cursor-token-abc123+5"
    assert body["revision"] == 42
    assert projection_harness.projection.changes_calls == [("cursor-token-abc123", 500)]


@pytest.mark.asyncio
async def test_projection_changes_requires_authentication(
    projection_harness: Harness,
) -> None:
    try:
        response = await projection_harness.anonymous_client().get(
            "/api/projection/changes", params={"cursor": "0"}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 401
    assert response.json() == {"code": "unauthorized"}


@pytest.mark.asyncio
async def test_projection_changes_denied_by_policy_is_forbidden(
    projection_denied_harness: Harness,
) -> None:
    try:
        response = await projection_denied_harness.authenticated_client().get(
            "/api/projection/changes", params={"cursor": "0"}
        )
    finally:
        await projection_denied_harness.aclose()

    assert response.status_code == 403
    assert response.json() == {"code": "forbidden_intent"}


@pytest.mark.asyncio
async def test_projection_changes_without_provider_is_unavailable(
    harness: Harness,
) -> None:
    try:
        response = await harness.authenticated_client().get(
            "/api/projection/changes", params={"cursor": "0"}
        )
    finally:
        await harness.aclose()

    assert response.status_code == 503
    assert response.json() == {"code": "projection_unavailable"}


@pytest.mark.asyncio
async def test_projection_changes_missing_cursor_is_invalid(
    projection_harness: Harness,
) -> None:
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/changes"
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "invalid_cursor"}
    assert projection_harness.projection.changes_calls == []


@pytest.mark.asyncio
async def test_projection_changes_empty_cursor_is_invalid(
    projection_harness: Harness,
) -> None:
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/changes", params={"cursor": ""}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "invalid_cursor"}
    assert projection_harness.projection.changes_calls == []


@pytest.mark.asyncio
async def test_projection_changes_whitespace_cursor_is_invalid(
    projection_harness: Harness,
) -> None:
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/changes", params={"cursor": "abc def"}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "invalid_cursor"}
    assert projection_harness.projection.changes_calls == []


@pytest.mark.asyncio
async def test_projection_changes_control_character_cursor_is_invalid(
    projection_harness: Harness,
) -> None:
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/changes", params={"cursor": "abc\x01def"}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "invalid_cursor"}
    assert projection_harness.projection.changes_calls == []


@pytest.mark.asyncio
async def test_projection_changes_oversized_cursor_is_invalid(
    projection_harness: Harness,
) -> None:
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/changes",
            params={"cursor": "a" * (_MAX_PROJECTION_CURSOR_LENGTH + 1)},
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "invalid_cursor"}
    assert projection_harness.projection.changes_calls == []


@pytest.mark.asyncio
async def test_projection_changes_non_numeric_cursor_is_accepted(
    projection_harness: Harness,
) -> None:
    """P1: the cursor is opaque, never parsed as an integer -- a value
    that would have failed ``int()`` must now pass through unchanged."""
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/changes", params={"cursor": "abc"}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 200
    assert response.json()["cursor"] == "abc"
    assert projection_harness.projection.changes_calls == [("abc", 500)]


@pytest.mark.asyncio
async def test_projection_changes_limit_one_bounds_and_is_passed_to_provider(
    projection_harness: Harness,
) -> None:
    """P2: five events are available; ``limit=1`` must actually bound the
    provider call, not be discarded in favor of an unconditional
    ``changes(cursor)`` call."""
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/changes", params={"cursor": "tok", "limit": "1"}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 200
    body = response.json()
    assert body["event_count"] == 1
    assert body["truncated"] is True
    assert projection_harness.projection.changes_calls == [("tok", 1)]


@pytest.mark.asyncio
async def test_projection_changes_default_limit_is_server_max(
    projection_harness: Harness,
) -> None:
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/changes", params={"cursor": "tok"}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 200
    body = response.json()
    assert body["event_count"] == 5
    assert body["truncated"] is False
    assert projection_harness.projection.changes_calls == [("tok", 500)]


@pytest.mark.asyncio
async def test_projection_changes_provider_failure_is_projection_failed(
    projection_harness: Harness,
) -> None:
    projection_harness.projection.raise_on_changes = RuntimeError(
        "a very secret internal detail xyz123"
    )
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/changes", params={"cursor": "tok"}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 503
    assert response.json() == {"code": "projection_failed"}
    assert "xyz123" not in response.text
    for header, value in EXPECTED_HEADERS.items():
        assert response.headers[header] == value
    assert projection_harness.projection.changes_calls == [("tok", 500)]


@pytest.mark.asyncio
async def test_projection_changes_limit_zero_is_invalid(
    projection_harness: Harness,
) -> None:
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/changes", params={"cursor": "0", "limit": "0"}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "invalid_limit"}
    assert projection_harness.projection.changes_calls == []


@pytest.mark.asyncio
async def test_projection_changes_limit_over_max_is_invalid(
    projection_harness: Harness,
) -> None:
    try:
        response = await projection_harness.authenticated_client().get(
            "/api/projection/changes", params={"cursor": "0", "limit": "501"}
        )
    finally:
        await projection_harness.aclose()

    assert response.status_code == 400
    assert response.json() == {"code": "invalid_limit"}


@pytest.mark.asyncio
async def test_projection_routes_are_no_store(projection_harness: Harness) -> None:
    try:
        client = projection_harness.authenticated_client()
        snapshot_response = await client.get("/api/projection/snapshot")
        changes_response = await client.get(
            "/api/projection/changes", params={"cursor": "0"}
        )
    finally:
        await projection_harness.aclose()

    assert snapshot_response.headers["cache-control"] == "no-store"
    assert changes_response.headers["cache-control"] == "no-store"


# --- production wiring (INFRA-350 A2, build_console_dependencies) -----------
#
# tests/remote/test_serve.py is A1's file, not this slice's claim, so this
# minimal wiring harness is re-created here rather than reusing (or
# editing) it: a fresh sqlite database, a keychain pre-seeded with the
# session-signing secret exactly like ``harness`` above, and one
# configured github repo -- just enough to prove
# ``build_console_dependencies`` (serve.py) now wires a live
# ``ProjectionViewService``/``DatabaseProjectionSource`` into
# ``RemoteDependencies.projection`` and that the real app built from it
# answers both projection routes.

_PRODUCTION_GITHUB_REPOS = {"demo": "j-paterson/hermes-orchestrator"}


@dataclass
class ProductionWiring:
    dependencies: RemoteDependencies
    app: object
    cookie_value: str
    expected_revision: int

    def client(self) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(self.app, client=CLIENT_ADDRESS),
            base_url="http://testserver",
            headers={"user-agent": USER_AGENT},
        )
        client.cookies.set(SESSION_COOKIE_NAME, self.cookie_value)
        return client


@pytest.fixture
def production_wiring(tmp_path: Path):
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    database = Database.open(tmp_path / "state.db")
    # ``journal_identity`` (migration 0115, correction 73280303) is now
    # minted by ``Database.open`` itself -- no per-test seeding needed.
    events = EventStore(database)
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="test_seed",
                aggregate_type="test",
                aggregate_id="seed-1",
                payload={},
            ),
        )
    expected_revision = database.scalar(
        "SELECT coalesce(max(sequence), 0) FROM events"
    )
    dependencies = build_console_dependencies(
        database=database,
        github_repos=_PRODUCTION_GITHUB_REPOS,
        playbook_path=tmp_path / "playbooks.yaml",
        secret_store=keychain,
    )
    app = create_operations_app(dependencies)
    cookie = dependencies.sessions.create(FINGERPRINT)
    try:
        yield ProductionWiring(
            dependencies=dependencies,
            app=app,
            cookie_value=cookie.value,
            expected_revision=expected_revision,
        )
    finally:
        database.close()


def test_build_console_dependencies_yields_a_live_projection(
    production_wiring: ProductionWiring,
) -> None:
    assert production_wiring.dependencies.projection is not None


@pytest.mark.asyncio
async def test_production_snapshot_reports_the_events_revision_and_repos(
    production_wiring: ProductionWiring,
) -> None:
    client = production_wiring.client()
    try:
        response = await client.get("/api/projection/snapshot")
    finally:
        await client.aclose()

    assert response.status_code == 200
    body = response.json()
    assert body["revision"] == production_wiring.expected_revision
    assert len(body["projects"]) == len(_PRODUCTION_GITHUB_REPOS)
    assert {project["project_key"] for project in body["projects"]} == set(
        _PRODUCTION_GITHUB_REPOS
    )


@pytest.mark.asyncio
async def test_production_changes_at_current_revision_is_empty_and_not_expired(
    production_wiring: ProductionWiring,
) -> None:
    """P1: the cursor is an opaque token the provider itself mints, never
    ``str(revision)`` -- fetch the real snapshot's own ``cursor`` and pass
    THAT through unchanged, the only way a caller can honestly be "at the
    current revision" under the opaque-cursor contract."""
    client = production_wiring.client()
    try:
        snapshot_response = await client.get("/api/projection/snapshot")
        current_cursor = snapshot_response.json()["cursor"]
        response = await client.get(
            "/api/projection/changes",
            params={"cursor": current_cursor},
        )
    finally:
        await client.aclose()

    assert response.status_code == 200
    body = response.json()
    assert body["event_count"] == 0
    assert body["expired"] is False


# --- P3: the projection read path must be byte-for-byte read-only -----------
#
# The old wiring passed the transactional audit sink (``_TransactionAuditSink``)
# into ``ProjectionViewService``, so a redaction noticed while rendering a
# GET response appended a ``redaction_applied`` event through a committed
# transaction -- a read mutating durable state. ``build_console_dependencies``
# now wires a non-journal ``observe=`` callable instead (serve.py); this
# proves it end to end through the real service graph.

_NOW = datetime(2026, 9, 16, 12, 0, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_production_snapshot_redaction_never_appends_an_event(
    tmp_path: Path,
) -> None:
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    database = Database.open(tmp_path / "state.db")
    try:
        events = EventStore(database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, admitted_at, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "INFRA-1",
                    "demo",
                    1,
                    "queued",
                    _NOW.isoformat(),
                    _NOW.isoformat(),
                ),
            )
        store = WorkGraphStore(database, events=events, now=lambda: _NOW)
        roadmap_id = roadmap_node_id("leaky")
        store.upsert_node(
            node_id=roadmap_id, project_key="demo", title="token=abc123DEF"
        )

        dependencies = build_console_dependencies(
            database=database,
            github_repos=_PRODUCTION_GITHUB_REPOS,
            playbook_path=tmp_path / "playbooks.yaml",
            secret_store=keychain,
        )
        app = create_operations_app(dependencies)
        cookie = dependencies.sessions.create(FINGERPRINT)

        rows_before = database.scalar("SELECT count(*) FROM events")
        max_sequence_before = database.scalar(
            "SELECT coalesce(max(sequence), 0) FROM events"
        )

        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=CLIENT_ADDRESS),
            base_url="http://testserver",
            headers={"user-agent": USER_AGENT},
        )
        client.cookies.set(SESSION_COOKIE_NAME, cookie.value)
        try:
            first = await client.get("/api/projection/snapshot")
            second = await client.get("/api/projection/snapshot")
        finally:
            await client.aclose()

        rows_after = database.scalar("SELECT count(*) FROM events")
        max_sequence_after = database.scalar(
            "SELECT coalesce(max(sequence), 0) FROM events"
        )

        assert first.status_code == 200
        assert second.status_code == 200
        for response in (first, second):
            body = response.json()
            tasks_by_id = {
                task["task_id"]: task for task in body["projects"][0]["tasks"]
            }
            assert tasks_by_id[roadmap_id]["title"] == REDACTED_PLACEHOLDER
            assert "abc123DEF" not in response.text

        # The read-only invariant (P3): rendering the same suspect value
        # twice must leave the durable events journal exactly as it was --
        # no ``redaction_applied`` row, no row of any kind.
        assert rows_after == rows_before
        assert max_sequence_after == max_sequence_before
        redaction_rows = database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'redaction_applied'"
        )
        assert redaction_rows == 0
    finally:
        database.close()


# --- P2: a worker-side (occupancy OR per-session detail) failure never -----
# --- discards otherwise-valid graph/task facts as a route-level 503 -------


@pytest.mark.asyncio
async def test_production_snapshot_survives_per_session_worker_detail_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2 correction c826b827: ``_project_snapshot`` used to construct
    per-session worker DETAIL (``_worker_view``/``_session_issue_ids``,
    which itself queries ``subagent_packets``/``work_claims``) OUTSIDE
    the occupancy try/except -- an ``OperationalError`` there escaped
    all the way to the route boundary and returned 503, discarding this
    (and every other) project's valid graph/task facts. Through the
    real, authenticated route: the failure must instead surface as
    ``worker_count=None``/``workers=()``/a ``workers_unavailable:``
    marker, with ``tasks`` intact and the response still 200.
    """
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    database = Database.open(tmp_path / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, admitted_at, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("INFRA-90", "demo", 1, "queued", _NOW.isoformat(), _NOW.isoformat()),
            )
            # A live worker session for "demo" (execution_occupancy's own
            # ACTIVE cell/child shape) -- enough that ``active_workers``
            # itself succeeds and ``_worker_view`` is actually reached.
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "session_id, created_at, updated_at) VALUES "
                "('cell-1', 'demo', 'active', 'session-1', ?, ?)",
                (_NOW.isoformat(), _NOW.isoformat()),
            )
            connection.execute(
                "INSERT INTO lead_children(session_id, child_id, execution, "
                "state, started_at, completed_at, tool_use_id) VALUES "
                "('session-1', 'child-a', 1, 'started', ?, NULL, NULL)",
                (_NOW.isoformat(),),
            )

        def failing_session_issue_ids(self, snap, *, cell_id, live_executions):
            raise RuntimeError("boom")

        monkeypatch.setattr(
            DatabaseProjectionSource, "_session_issue_ids", failing_session_issue_ids
        )

        dependencies = build_console_dependencies(
            database=database,
            github_repos=_PRODUCTION_GITHUB_REPOS,
            playbook_path=tmp_path / "playbooks.yaml",
            secret_store=keychain,
        )
        app = create_operations_app(dependencies)
        cookie = dependencies.sessions.create(FINGERPRINT)

        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=CLIENT_ADDRESS),
            base_url="http://testserver",
            headers={"user-agent": USER_AGENT},
        )
        client.cookies.set(SESSION_COOKIE_NAME, cookie.value)
        try:
            response = await client.get("/api/projection/snapshot")
        finally:
            await client.aclose()

        assert response.status_code == 200
        body = response.json()
        project = next(
            project for project in body["projects"] if project["project_key"] == "demo"
        )
        assert len(project["tasks"]) == 1
        assert project["tasks"][0]["issue_id"] == "INFRA-90"
        assert project["worker_count"] is None
        assert project["workers"] == []
        assert any(
            item.startswith("workers_unavailable:") for item in project["unavailable"]
        )
    finally:
        database.close()


# --- e8ab1af3 packet 1: the first LeadChildTracker execution is now --------
# --- journaled, so ``changes()`` sees it before a later snapshot's own -----
# --- worker_count silently moves --------------------------------------------


@pytest.mark.asyncio
async def test_first_child_execution_is_observed_in_changes_before_a_later_snapshot(
    tmp_path: Path,
) -> None:
    """The exact repro this closes: ``LeadChildTracker.child_started``'s
    first-execution insert used to append no event at all, so
    ``changes()`` from a valid cursor reported ``event_count=0``,
    ``snapshot_required=False`` while a LATER ``snapshot()`` already
    showed ``worker_count`` advance 0 -> 1. Through the real
    authenticated route and the real writer: the cell has exactly one
    active development claim, so the durable binding is EXACT and
    ``changes()`` must report it -- never ``snapshot_required`` just
    because the event happened -- strictly BEFORE the later snapshot is
    even taken.
    """
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    database = Database.open(tmp_path / "state.db")
    try:
        events = EventStore(database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, admitted_at, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "INFRA-95",
                    "demo",
                    1,
                    "in_development",
                    _NOW.isoformat(),
                    _NOW.isoformat(),
                ),
            )
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "session_id, created_at, updated_at) VALUES "
                "('cell-95', 'demo', 'active', 'session-95', ?, ?)",
                (_NOW.isoformat(), _NOW.isoformat()),
            )
        WorkClaims(database, events=events, now=lambda: _NOW).open(
            project_key="demo",
            issue_id="INFRA-95",
            cell_id="cell-95",
            role="development",
        )

        dependencies = build_console_dependencies(
            database=database,
            github_repos=_PRODUCTION_GITHUB_REPOS,
            playbook_path=tmp_path / "playbooks.yaml",
            secret_store=keychain,
        )
        app = create_operations_app(dependencies)
        cookie = dependencies.sessions.create(FINGERPRINT)

        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=CLIENT_ADDRESS),
            base_url="http://testserver",
            headers={"user-agent": USER_AGENT},
        )
        client.cookies.set(SESSION_COOKIE_NAME, cookie.value)
        try:
            snapshot_before = await client.get("/api/projection/snapshot")
            cursor = snapshot_before.json()["cursor"]

            tracker = LeadChildTracker(
                database,
                control=ControlOperations(database, events=events),
                now=lambda: _NOW,
            )
            assert tracker.child_started("session-95", "child-a") is True

            changes_response = await client.get(
                "/api/projection/changes", params={"cursor": cursor}
            )
            snapshot_after = await client.get("/api/projection/snapshot")
        finally:
            await client.aclose()

        assert changes_response.status_code == 200
        changes_body = changes_response.json()
        assert changes_body["event_count"] >= 1
        assert changes_body["snapshot_required"] is False
        assert "demo" in changes_body["changed_project_keys"]
        assert issue_node_id("INFRA-95") in changes_body["changed_task_ids"]

        after_body = snapshot_after.json()
        project = next(
            project
            for project in after_body["projects"]
            if project["project_key"] == "demo"
        )
        assert project["worker_count"] == 1
    finally:
        database.close()


@pytest.mark.asyncio
async def test_first_child_execution_with_no_exact_binding_requires_snapshot(
    tmp_path: Path,
) -> None:
    """The converse: no claim, no assignment, no packet -- durable
    ownership genuinely cannot be resolved exactly, so the event still
    reaches the journal (never silently dropped) but ``changes()``
    honestly reports ``snapshot_required=True`` rather than guessing."""
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    database = Database.open(tmp_path / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "session_id, created_at, updated_at) VALUES "
                "('cell-96', 'demo', 'active', 'session-96', ?, ?)",
                (_NOW.isoformat(), _NOW.isoformat()),
            )

        dependencies = build_console_dependencies(
            database=database,
            github_repos=_PRODUCTION_GITHUB_REPOS,
            playbook_path=tmp_path / "playbooks.yaml",
            secret_store=keychain,
        )
        app = create_operations_app(dependencies)
        cookie = dependencies.sessions.create(FINGERPRINT)

        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=CLIENT_ADDRESS),
            base_url="http://testserver",
            headers={"user-agent": USER_AGENT},
        )
        client.cookies.set(SESSION_COOKIE_NAME, cookie.value)
        try:
            snapshot_before = await client.get("/api/projection/snapshot")
            cursor = snapshot_before.json()["cursor"]

            tracker = LeadChildTracker(
                database,
                control=ControlOperations(database, events=EventStore(database)),
                now=lambda: _NOW,
            )
            assert tracker.child_started("session-96", "child-a") is True

            changes_response = await client.get(
                "/api/projection/changes", params={"cursor": cursor}
            )
        finally:
            await client.aclose()

        assert changes_response.status_code == 200
        changes_body = changes_response.json()
        assert changes_body["event_count"] >= 1
        assert changes_body["snapshot_required"] is True
    finally:
        database.close()


# --- INFRA-409: the mirror half -- a FREED Builder slot names its ---------
# --- project in the JSON the browser's own endpoint serves ----------------


@pytest.mark.asyncio
async def test_a_freed_builder_slot_names_its_project_in_the_changes_endpoint(
    tmp_path: Path,
) -> None:
    """INFRA-409, closing INFRA-379 finding F1 -- the exact mirror of
    the ``child_started`` repro above, through the same real
    authenticated route, the real console wiring and the real writer.

    ``LeadChildTracker.child_completed``'s ordinary settlement (nothing
    durably waiting, so no control operation at all) used to journal
    NOTHING: the browser's ``changes`` poll reported
    ``changed_project_keys: []`` while a later ``snapshot`` already
    showed ``worker_count`` fall 1 -> 0, so a cursor-polling client kept
    the stale capacity until its next unconditional full snapshot. The
    freed slot must now name ``demo`` -- and its task -- in the JSON the
    endpoint serves, strictly BEFORE that later snapshot is taken.
    """
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    database = Database.open(tmp_path / "state.db")
    try:
        events = EventStore(database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, admitted_at, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "INFRA-409",
                    "demo",
                    1,
                    "in_development",
                    _NOW.isoformat(),
                    _NOW.isoformat(),
                ),
            )
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "session_id, created_at, updated_at) VALUES "
                "('cell-409', 'demo', 'active', 'session-409', ?, ?)",
                (_NOW.isoformat(), _NOW.isoformat()),
            )
        WorkClaims(database, events=events, now=lambda: _NOW).open(
            project_key="demo",
            issue_id="INFRA-409",
            cell_id="cell-409",
            role="development",
        )
        tracker = LeadChildTracker(
            database,
            control=ControlOperations(database, events=events),
            now=lambda: _NOW,
        )
        assert tracker.child_started("session-409", "child-a") is True

        dependencies = build_console_dependencies(
            database=database,
            github_repos=_PRODUCTION_GITHUB_REPOS,
            playbook_path=tmp_path / "playbooks.yaml",
            secret_store=keychain,
        )
        app = create_operations_app(dependencies)
        cookie = dependencies.sessions.create(FINGERPRINT)

        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=CLIENT_ADDRESS),
            base_url="http://testserver",
            headers={"user-agent": USER_AGENT},
        )
        client.cookies.set(SESSION_COOKIE_NAME, cookie.value)
        try:
            snapshot_before = await client.get("/api/projection/snapshot")
            before_body = snapshot_before.json()
            occupied = next(
                project
                for project in before_body["projects"]
                if project["project_key"] == "demo"
            )
            assert occupied["worker_count"] == 1
            cursor = before_body["cursor"]

            assert tracker.child_completed("session-409", "child-a") is None

            changes_response = await client.get(
                "/api/projection/changes", params={"cursor": cursor}
            )
            snapshot_after = await client.get("/api/projection/snapshot")
        finally:
            await client.aclose()

        assert changes_response.status_code == 200
        changes_body = changes_response.json()
        assert changes_body["event_count"] >= 1
        assert changes_body["snapshot_required"] is False
        assert "demo" in changes_body["changed_project_keys"]
        assert issue_node_id("INFRA-409") in changes_body["changed_task_ids"]

        after_body = snapshot_after.json()
        freed = next(
            project
            for project in after_body["projects"]
            if project["project_key"] == "demo"
        )
        assert freed["worker_count"] == 0
    finally:
        database.close()


# --- P4: the resolved Settings' slot limit reaches production wiring -------
#
# ``build_console_dependencies`` already threads ``configured_slot_limit``
# through when given ``settings=``; the remaining gap is that the actual
# CLI entry point, ``_serve_console`` (src/hermes_orchestrator/cli.py,
# ~line 14677), calls ``build_console_dependencies`` with exactly
# ``database=``/``github_repos=``/``playbook_path=`` and NO ``settings=``
# keyword. These two tests drive that identical argument set: one exactly
# as the CLI calls it today (documenting the unnarrowed production gap),
# and one with ``settings=`` added (the one-line fix the lead is applying
# to cli.py separately) to prove the narrowing actually reaches the wire.


@dataclass(frozen=True)
class _FakeThroughputPolicy:
    max_slices: int | None


@dataclass(frozen=True)
class _FakePolicy:
    throughput: _FakeThroughputPolicy


@dataclass(frozen=True)
class _FakeNarrowedSettings:
    """A minimal Settings-shaped double: ``configured_slot_limit`` only
    ever reads ``policy.throughput.max_slices`` (and an optional
    ``roles.resolve(...)``, duck-typed absent here), so that is the only
    attribute this needs to narrow the shared six-slot bound."""

    policy: _FakePolicy


def _build_console_dependencies_as_serve_console_would(
    *, tmp_path: Path, database: Database, settings: object | None = None
) -> RemoteDependencies:
    """The identical keyword argument set cli.py's ``_serve_console``
    passes to ``build_console_dependencies`` -- ``database``,
    ``github_repos``, ``playbook_path`` -- plus ``settings`` when given."""

    kwargs: dict[str, object] = {
        "database": database,
        "github_repos": _PRODUCTION_GITHUB_REPOS,
        "playbook_path": tmp_path / "playbooks.yaml",
    }
    if settings is not None:
        kwargs["settings"] = settings
    return build_console_dependencies(**kwargs)


@pytest.mark.asyncio
async def test_caller_that_legitimately_omits_settings_keeps_the_default_worker_limit(
    tmp_path: Path,
) -> None:
    """A composition that deliberately passes no ``settings=`` (tests,
    ad hoc tooling) resolves the documented default worker limit, 6.
    This is NOT a description of the production ``_serve_console``
    caller: that caller must forward its resolved ``Settings`` (Merger
    correction e8ab1af3, packet 2), and the composition test proving it
    lives with the CLI entry point, outside this issue's file claims."""
    database = Database.open(tmp_path / "state.db")
    try:
        dependencies = _build_console_dependencies_as_serve_console_would(
            tmp_path=tmp_path, database=database
        )
        app = create_operations_app(dependencies)
        cookie = dependencies.sessions.create(FINGERPRINT)
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=CLIENT_ADDRESS),
            base_url="http://testserver",
            headers={"user-agent": USER_AGENT},
        )
        client.cookies.set(SESSION_COOKIE_NAME, cookie.value)
        try:
            response = await client.get("/api/projection/snapshot")
        finally:
            await client.aclose()
    finally:
        database.close()

    assert response.status_code == 200
    body = response.json()
    project = next(p for p in body["projects"] if p["project_key"] == "demo")
    assert project["worker_limit"] == 6


@pytest.mark.asyncio
async def test_production_wiring_with_settings_narrows_worker_limit(
    tmp_path: Path,
) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        settings = _FakeNarrowedSettings(
            policy=_FakePolicy(throughput=_FakeThroughputPolicy(max_slices=2))
        )
        dependencies = _build_console_dependencies_as_serve_console_would(
            tmp_path=tmp_path, database=database, settings=settings
        )
        app = create_operations_app(dependencies)
        cookie = dependencies.sessions.create(FINGERPRINT)
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=CLIENT_ADDRESS),
            base_url="http://testserver",
            headers={"user-agent": USER_AGENT},
        )
        client.cookies.set(SESSION_COOKIE_NAME, cookie.value)
        try:
            response = await client.get("/api/projection/snapshot")
        finally:
            await client.aclose()
    finally:
        database.close()

    assert response.status_code == 200
    body = response.json()
    project = next(p for p in body["projects"] if p["project_key"] == "demo")
    assert project["worker_limit"] == 2


@pytest.mark.asyncio
async def test_production_snapshot_reports_a_durable_project_pause(
    production_wiring: ProductionWiring, tmp_path: Path
) -> None:
    """INFRA-410: the browser's own JSON distinguishes a deliberately
    paused project from an idle one -- through the real app built by
    ``build_console_dependencies``, over the same state database, with
    no double anywhere in the read path.
    """

    from hermes_orchestrator.project_pauses import ProjectPauses
    from hermes_orchestrator.project_work_graph import issue_node_id

    writer = Database.open(tmp_path / "state.db")
    try:
        with writer.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, admitted_at, "
                "updated_at) VALUES ('INFRA-410', 'demo', 1, 'queued', ?, ?)",
                ("2026-09-20T08:00:00+00:00", "2026-09-20T08:00:00+00:00"),
            )

        client = production_wiring.client()
        try:
            before = (await client.get("/api/projection/snapshot")).json()
        finally:
            await client.aclose()
        [idle_project] = [
            project
            for project in before["projects"]
            if project["project_key"] == "demo"
        ]
        assert idle_project["graph_wait_reason"] is None
        assert idle_project["selected_task_ids"] == [issue_node_id("INFRA-410")]

        pause = ProjectPauses(writer, events=EventStore(writer)).pause(
            "demo", reason="operator wind-down", actor="operator:jesse"
        )

        client = production_wiring.client()
        try:
            response = await client.get("/api/projection/snapshot")
        finally:
            await client.aclose()
    finally:
        writer.close()

    assert response.status_code == 200
    [project] = [
        item for item in response.json()["projects"] if item["project_key"] == "demo"
    ]
    assert project["graph_wait_reason"] == pause.describe()
    assert project["graph_wait_reason"].startswith("paused (")
    assert "operator wind-down" in project["graph_wait_reason"]
    assert "operator:jesse" in project["graph_wait_reason"]
    assert pause.paused_at in project["graph_wait_reason"]
    assert project["selected_task_ids"] == []
    assert [task for task in project["tasks"] if task["dispatch_eligible"]] == []
    assert project["unavailable"] == []
