"""INFRA-560 slice E: the local-only ``/dashboard/api`` twins of the three
``/api/*`` JSON reads the dashboard page needs (``/status``,
``/tasks/{project}/{issue}/evidence``, ``/profile-rollout``).

``/api/*`` keeps its own INFRA-356 policy unchanged (verified separately
by ``tests/remote/test_console_local_access.py``): a cookie-less local
request is refused there like any other caller. These twins reuse the
exact service/handler each ``/api/*`` route calls, gated by the SAME
``_local_status_read`` locality check the board reads
(``tests/remote/test_board_api.py``) already use -- so, like the board, a
valid remote cookie session is refused here too, not just a cookie-less
one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.remote.api import RemoteDependencies, create_operations_app
from hermes_orchestrator.remote.auth import (
    REMOTE_SERVICE,
    SESSION_COOKIE_NAME,
    TOKEN_ACCOUNT,
    CsrfService,
    LoginRateLimiter,
    RemoteCredentialService,
    SessionService,
)
from hermes_orchestrator.remote.commands import ConfirmationService
from hermes_orchestrator.remote.policy import RemotePolicy
from hermes_orchestrator.remote.profile_rollout import ProfileRolloutView
from hermes_orchestrator.remote.task_page import DatabaseTaskEvidenceProvider
from tests import task_evidence_fixtures as fx
from tests.remote.test_auth import FakeKeychain
from tests.remote.test_console import FakeExecutor, FakeStatus, FakeTargets

CLIENT_ADDRESS = ("127.0.0.1", 50224)
# The Host header httpx derives from this base URL must equal
# ``127.0.0.1:<port>`` (``request.scope["server"]``'s own port) for
# ``request_is_local`` to accept the request as local -- see
# ``tests/remote/test_board_api.py``'s ``BASE_URL`` for the same pattern.
BASE_URL = "http://127.0.0.1:8789"
REMOTE_ADDRESS = ("100.64.0.9", 50225)
REMOTE_USER_AGENT = "tailnet-browser"


class FakeProfileRollout:
    """The minimal ``ProfileRolloutProvider`` the route needs: an empty,
    schema-valid snapshot (every field is a closed-vocabulary tuple or an
    explicit ``None``, never a sample value)."""

    def snapshot(self) -> ProfileRolloutView:
        return ProfileRolloutView(
            topology_loaded=True,
            topology_invalid=False,
            desired_revision=None,
            new_duo_revision=None,
            templates=(),
            workers=(),
            duos=(),
            scopes=(),
            operations=(),
            scope_revisions=(),
            rollouts=(),
        )

    def validate(self, scope: str, implementer_model: str):
        raise NotImplementedError


@dataclass
class Harness:
    app: object
    database: Database
    sessions: SessionService
    clients: list[httpx.AsyncClient] = field(default_factory=list)

    def client(self) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(self.app, client=CLIENT_ADDRESS),
            base_url=BASE_URL,
        )
        self.clients.append(client)
        return client

    def remote_session_client(self) -> httpx.AsyncClient:
        """A NON-local caller holding a valid session cookie -- the
        tailnet console's shape (INFRA-356)."""

        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(self.app, client=REMOTE_ADDRESS),
            base_url=BASE_URL,
            headers={"user-agent": REMOTE_USER_AGENT},
        )
        cookie = self.sessions.create(f"{REMOTE_ADDRESS[0]}|{REMOTE_USER_AGENT}")
        client.cookies.set(SESSION_COOKIE_NAME, cookie.value)
        self.clients.append(client)
        return client

    async def aclose(self) -> None:
        for client in self.clients:
            await client.aclose()


@pytest.fixture
def database(tmp_path: Path):
    db = Database.open(tmp_path / "state.db")
    fx.package(db)
    fx.cell(db)
    fx.full_trace(db, "FXD-1")
    yield db
    db.close()


@pytest.fixture
def harness(database: Database):
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    keychain.create(REMOTE_SERVICE, TOKEN_ACCOUNT, "application-value-for-tests")
    events = EventStore(database)
    confirmations = ConfirmationService(
        database=database,
        events=events,
        policy=RemotePolicy(),
        targets=FakeTargets(),
        executor=FakeExecutor(),
    )
    sessions = SessionService(keychain=keychain)
    dependencies = RemoteDependencies(
        sessions=sessions,
        csrf=CsrfService(keychain=keychain),
        policy=RemotePolicy(),
        status=FakeStatus(),
        confirmations=confirmations,
        credentials=RemoteCredentialService(keychain=keychain),
        login_limiter=LoginRateLimiter(),
        task_evidence=DatabaseTaskEvidenceProvider(
            database, github_repos={fx.PROJECT: fx.REPO}
        ),
        profile_rollout=FakeProfileRollout(),
    )
    built = Harness(
        app=create_operations_app(dependencies), database=database, sessions=sessions
    )
    yield built


# --- GET /dashboard/api/status -------------------------------------------


@pytest.mark.asyncio
async def test_dashboard_status_is_200_for_a_local_request(harness: Harness):
    try:
        response = await harness.client().get("/dashboard/api/status")
    finally:
        await harness.aclose()
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    # The exact ``StatusProvider.summary()`` view ``/api/status`` renders.
    body = response.json()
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


@pytest.mark.asyncio
async def test_dashboard_status_is_403_for_a_remote_cookie_session(harness: Harness):
    try:
        response = await harness.remote_session_client().get("/dashboard/api/status")
    finally:
        await harness.aclose()
    assert response.status_code == 403
    assert response.json() == {"code": "forbidden_intent"}


@pytest.mark.asyncio
async def test_api_status_still_refuses_a_cookie_less_local_read(harness: Harness):
    """INFRA-356 is unchanged on ``/api/*`` (INFRA-560 restores this):
    the local browser reads the ``/dashboard/api`` twin instead."""

    try:
        response = await harness.client().get("/api/status")
    finally:
        await harness.aclose()
    assert response.status_code == 401
    assert response.json() == {"code": "unauthorized"}


# --- GET /dashboard/api/tasks/{project}/{issue}/evidence ------------------


@pytest.mark.asyncio
async def test_dashboard_task_evidence_is_200_for_a_local_request(harness: Harness):
    try:
        response = await harness.client().get(
            f"/dashboard/api/tasks/{fx.PROJECT}/FXD-1/evidence"
        )
    finally:
        await harness.aclose()
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["issue_id"] == "FXD-1"
    assert body["project_key"] == fx.PROJECT
    assert "actions" in body and "action_records" in body


@pytest.mark.asyncio
async def test_dashboard_task_evidence_is_403_for_a_remote_cookie_session(
    harness: Harness,
):
    try:
        response = await harness.remote_session_client().get(
            f"/dashboard/api/tasks/{fx.PROJECT}/FXD-1/evidence"
        )
    finally:
        await harness.aclose()
    assert response.status_code == 403
    assert response.json() == {"code": "forbidden_intent"}


@pytest.mark.asyncio
async def test_dashboard_task_evidence_unknown_project_is_404(harness: Harness):
    # Same shape as ``test_task_page.py``'s
    # ``test_unknown_project_and_malformed_ids_are_static_404s``: a
    # project outside ``github_repos`` is unknown here too.
    try:
        response = await harness.client().get(
            "/dashboard/api/tasks/other-project/FXD-1/evidence"
        )
    finally:
        await harness.aclose()
    assert response.status_code == 404
    assert response.json() == {"code": "unknown_task"}


# --- GET /dashboard/api/profile-rollout ------------------------------------


@pytest.mark.asyncio
async def test_dashboard_profile_rollout_is_200_for_a_local_request(harness: Harness):
    try:
        response = await harness.client().get("/dashboard/api/profile-rollout")
    finally:
        await harness.aclose()
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["topology_loaded"] is True


@pytest.mark.asyncio
async def test_dashboard_profile_rollout_is_403_for_a_remote_cookie_session(
    harness: Harness,
):
    try:
        response = await harness.remote_session_client().get(
            "/dashboard/api/profile-rollout"
        )
    finally:
        await harness.aclose()
    assert response.status_code == 403
    assert response.json() == {"code": "forbidden_intent"}


@pytest.mark.asyncio
async def test_dashboard_profile_rollout_unwired_is_503(database: Database):
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    keychain.create(REMOTE_SERVICE, TOKEN_ACCOUNT, "application-value-for-tests")
    confirmations = ConfirmationService(
        database=database,
        events=EventStore(database),
        policy=RemotePolicy(),
        targets=FakeTargets(),
        executor=FakeExecutor(),
    )
    dependencies = RemoteDependencies(
        sessions=SessionService(keychain=keychain),
        csrf=CsrfService(keychain=keychain),
        policy=RemotePolicy(),
        status=FakeStatus(),
        confirmations=confirmations,
        credentials=RemoteCredentialService(keychain=keychain),
        login_limiter=LoginRateLimiter(),
    )
    harness = Harness(
        app=create_operations_app(dependencies),
        database=database,
        sessions=dependencies.sessions,
    )
    try:
        response = await harness.client().get("/dashboard/api/profile-rollout")
    finally:
        await harness.aclose()
    assert response.status_code == 503
    assert response.json() == {"code": "profile_rollout_unavailable"}
