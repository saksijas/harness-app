"""Server-rendered operations console tests (INFRA-176).

The console is a thin HTML presentation layer over the existing INFRA-173
auth, INFRA-174 sanitized views, and INFRA-175 confirmed mutations. These
tests drive the app in-process through httpx's ASGI transport — never a
real socket, browser, or TestClient — and assert over the rendered markup:
accessibility (viewport, labels, landmarks, touch-target sizing), mobile
rendering, security (auth on every route, CSRF on every form POST, no
forbidden-term leakage, escaping, static codes), and the full
prepare -> typed phrase -> confirm interaction for every console action.
"""

import functools
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tomllib
import zipfile
from base64 import urlsafe_b64decode
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path, PurePosixPath

import httpx
import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.hermes_tools import HermesCommandResult
from hermes_orchestrator.remote.api import (
    RemoteDependencies,
    create_operations_app,
)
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
from hermes_orchestrator.remote.policy import (
    AuthorizationDecision,
    RemoteIntent,
    RemotePolicy,
)
from hermes_orchestrator.remote.views import (
    FORBIDDEN_VALUE_TERMS,
    ContextBand,
    OperationsSummary,
    ProjectPauseView,
    ProjectView,
    QueueItemView,
    ResourceBand,
    ResourceView,
    ReviewInput,
    ReviewView,
    StallView,
    StatusViewService,
    SystemOperatingStateView,
    WorkerView,
)
from tests.remote.dashboard_fixtures import (
    DASHBOARD_FIXTURES,
    DASHBOARD_TASK_STATES,
    STATES_FIXTURE_EXPECTATIONS,
    expected_display_state,
)
from tests.remote.test_auth import FakeClock, FakeKeychain

CLIENT_ADDRESS = ("127.0.0.1", 9999)
USER_AGENT = "operator-console"
FINGERPRINT = f"{CLIENT_ADDRESS[0]}|{USER_AGENT}"

VIEWPORT_META = '<meta name="viewport" content="width=device-width, initial-scale=1">'

# Every console action: slug, target name, extra form fields, expected
# phrase, executed intent, and the strict payload identity field/value.
MUTATION_ACTIONS = [
    ("pause", "demo", {}, "PAUSE DEMO", "pause", "project_key", "demo"),
    ("resume", "demo", {}, "RESUME DEMO", "resume", "project_key", "demo"),
    ("retry", "task-1", {}, "RETRY TASK-1", "retry", "issue_id", "task-1"),
    (
        "reprioritize",
        "task-1",
        {"priority": "2"},
        "REPRIORITIZE TASK-1",
        "reprioritize",
        "issue_id",
        "task-1",
    ),
    (
        "checkpoint",
        "demo",
        {},
        "REQUEST_CHECKPOINT DEMO",
        "request_checkpoint",
        "project_key",
        "demo",
    ),
    (
        "cleanup",
        "demo",
        {},
        "REQUEST_CLEANUP DEMO",
        "request_cleanup",
        "project_key",
        "demo",
    ),
    (
        "approve-stall",
        "demo",
        {},
        "APPROVE_STALL DEMO",
        "approve_stall",
        "project_key",
        "demo",
    ),
    (
        "queue",
        "demo",
        {"issue_id": "task-9", "priority": "2"},
        "QUEUE_ISSUE DEMO",
        "queue_issue",
        "project_key",
        "demo",
    ),
]

ACTION_SLUGS = [action[0] for action in MUTATION_ACTIONS]

# The per-project repositories the test wiring configures for review-link
# provenance and the exact canonical pull request URLs the fixtures carry.
# The two aliases deliberately map to DIFFERENT repositories, neither of
# them this project's real repository: the tests must prove the approved
# link is configuration-driven per project, never a hard-coded literal.
CONFIGURED_GITHUB_REPOS = {
    "demo": "acme/widgets",
    "orbit": "nova/lanterns",
}
CANONICAL_PR_URL = "https://github.com/acme/widgets/pull/7"
MARKER_PR_URL = "https://github.com/nova/lanterns/pull/88"


def sanitized_summary(project_alias: str = "demo") -> OperationsSummary:
    return OperationsSummary(
        projects=(
            ProjectView(project_alias=project_alias, state="active", age_seconds=4),
        ),
        workers=(
            WorkerView(
                worker_alias="lead-1",
                profile_alias="max-a",
                project_alias="demo",
                state="working",
                age_seconds=30,
                context_band=ContextBand.OK,
            ),
        ),
        queue=(
            QueueItemView(
                issue_alias="task-1",
                project_alias="demo",
                state="queued",
                age_seconds=12,
            ),
        ),
        resources=ResourceView(
            band=ResourceBand.GREEN,
            available_memory_gib=24.0,
            total_memory_gib=64.0,
            load_one=2.5,
            logical_cpus=12,
            disk_free_gib=310.0,
        ),
        reviews=(
            ReviewView(
                issue_alias="task-2",
                project_alias="demo",
                state="in_review",
                pr_url=CANONICAL_PR_URL,
                ci_status="green",
                age_seconds=90,
            ),
        ),
        stalls=(
            StallView(
                worker_alias="lead-1",
                project_alias="demo",
                stall_summary="waiting on review",
                age_seconds=200,
                checkpoint_eligible=True,
            ),
        ),
        system_state=SystemOperatingStateView(
            intent="on", phase="on", reason="", execution_allowed=True
        ),
        project_pauses=(),
    )


class FakeStatus:
    """Configurable sanitized summary standing in for StatusViewService."""

    def __init__(self) -> None:
        self.summary_value = sanitized_summary()
        # When set, every read delegates to a real provider (for example a
        # StatusViewService) so its fail-closed behavior is exercised
        # through the console end to end.
        self.provider = None
        # INFRA-351: counts every call, so a test can prove a route (the
        # fixture-backed ``/dashboard`` shell) never reads this source.
        self.calls = 0

    def summary(self) -> OperationsSummary:
        self.calls += 1
        if self.provider is not None:
            return self.provider.summary()
        return self.summary_value


class FakeTargets:
    _KNOWN = frozenset(
        {
            ("project", "demo"),
            ("issue", "task-1"),
            ("handoff", "relay-1"),
        }
    )

    def exists(self, kind: str, name: str) -> bool:
        return (kind, name) in self._KNOWN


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
    status: FakeStatus
    database: Database
    clients: list[httpx.AsyncClient] = field(default_factory=list)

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
        client.cookies.set(SESSION_COOKIE_NAME, cookie.value)
        return client

    async def aclose(self) -> None:
        for client in self.clients:
            await client.aclose()


@pytest.fixture
def harness(tmp_path: Path):
    clock = FakeClock()
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    keychain.create(REMOTE_SERVICE, TOKEN_ACCOUNT, "application-value-for-tests")
    database = Database.open(tmp_path / "state.db")
    executor = FakeExecutor()
    status = FakeStatus()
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
        status=status,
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
        status=status,
        database=database,
    )
    yield built
    database.close()


# The correction mandates these exact literals on the login field while
# 'password' stays a forbidden term everywhere else, so sweeps strip each of
# them at most once from login markup only; any other occurrence — and any
# submitted value — still trips.
LOGIN_FIELD_ALLOWANCES = ('type="password"', 'autocomplete="current-password"')


def sweepable_text(response: httpx.Response) -> str:
    """Lowercased response text for forbidden-term sweeps."""

    text = response.text
    if response.request.url.path == "/login":
        for literal in LOGIN_FIELD_ALLOWANCES:
            text = text.replace(literal, "", 1)
    return text.lower()


def client_session_id(client: httpx.AsyncClient) -> str:
    """The session id inside the client's cookie; claims are compact JSON."""

    payload = client.cookies.get(SESSION_COOKIE_NAME).split(".")[0]
    padded = payload + "=" * (-len(payload) % 4)
    return str(json.loads(urlsafe_b64decode(padded.encode()))["session_id"])


def hidden_field(html: str, name: str) -> str:
    match = re.search(rf'name="{name}" value="([^"]*)"', html)
    assert match is not None, f"hidden field {name!r} not found in page"
    return match.group(1)


async def get_form(client: httpx.AsyncClient, action: str) -> httpx.Response:
    return await client.get(f"/console/actions/{action}")


async def prepare_action(
    client: httpx.AsyncClient,
    action: str,
    target: str,
    extra: dict | None = None,
) -> httpx.Response:
    form_page = await get_form(client, action)
    assert form_page.status_code == 200, (action, form_page.status_code)
    csrf = hidden_field(form_page.text, "csrf")
    return await client.post(
        f"/console/actions/{action}/prepare",
        data={"target": target, "csrf": csrf, **(extra or {})},
    )


async def confirm_action(
    client: httpx.AsyncClient,
    action: str,
    confirm_page_html: str,
    phrase: str,
    idempotency_key: str | None = None,
) -> httpx.Response:
    key = (
        idempotency_key
        if idempotency_key is not None
        else hidden_field(confirm_page_html, "idempotency_key")
    )
    return await client.post(
        f"/console/actions/{action}/confirm",
        data={
            "confirmation_id": hidden_field(confirm_page_html, "confirmation_id"),
            "confirmation_phrase": phrase,
            "idempotency_key": key,
            "csrf": hidden_field(confirm_page_html, "csrf"),
        },
    )


async def run_action(
    client: httpx.AsyncClient,
    action: str,
    target: str,
    phrase: str,
    extra: dict | None = None,
) -> httpx.Response:
    prepared = await prepare_action(client, action, target, extra)
    assert prepared.status_code == 200, (action, prepared.status_code)
    return await confirm_action(client, action, prepared.text, phrase)


# --- authentication ---------------------------------------------------------


@pytest.mark.asyncio
async def test_every_console_route_requires_authentication(
    harness: Harness,
) -> None:
    try:
        client = harness.anonymous_client()
        responses = [
            await client.get("/console"),
            await client.get("/console/actions/pause"),
            await client.post(
                "/console/actions/pause/prepare",
                data={"target": "demo", "csrf": "nonce.mac"},
            ),
            await client.post(
                "/console/actions/pause/confirm",
                data={
                    "confirmation_id": "cid",
                    "confirmation_phrase": "PAUSE DEMO",
                    "idempotency_key": "k",
                    "csrf": "nonce.mac",
                },
            ),
        ]
    finally:
        await harness.aclose()

    for response in responses:
        assert response.status_code == 401, response.request.url
        assert "unauthorized" in response.text


@pytest.mark.asyncio
async def test_expired_session_cannot_use_the_console(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        harness.clock.advance(seconds=900)
        response = await client.get("/console")
    finally:
        await harness.aclose()

    assert response.status_code == 401


# --- CSRF -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_form_post_without_csrf_is_rejected(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        response = await client.post(
            "/console/actions/pause/prepare", data={"target": "demo"}
        )
    finally:
        await harness.aclose()

    assert response.status_code == 403
    assert "csrf_rejected" in response.text
    assert harness.executor.calls == []


@pytest.mark.asyncio
async def test_form_post_with_wrong_csrf_is_rejected(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        response = await client.post(
            "/console/actions/pause/prepare",
            data={"target": "demo", "csrf": "nonce.not-a-real-mac"},
        )
    finally:
        await harness.aclose()

    assert response.status_code == 403
    assert "csrf_rejected" in response.text


@pytest.mark.asyncio
async def test_csrf_from_another_session_is_rejected(harness: Harness) -> None:
    try:
        first = harness.authenticated_client()
        second = harness.authenticated_client()
        second_form = await get_form(second, "pause")
        stolen = hidden_field(second_form.text, "csrf")
        response = await first.post(
            "/console/actions/pause/prepare",
            data={"target": "demo", "csrf": stolen},
        )
    finally:
        await harness.aclose()

    assert response.status_code == 403
    assert harness.executor.calls == []


@pytest.mark.asyncio
async def test_confirm_post_without_csrf_never_executes(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        prepared = await prepare_action(client, "pause", "demo")
        response = await client.post(
            "/console/actions/pause/confirm",
            data={
                "confirmation_id": hidden_field(prepared.text, "confirmation_id"),
                "confirmation_phrase": "PAUSE DEMO",
                "idempotency_key": "k-1",
            },
        )
    finally:
        await harness.aclose()

    assert response.status_code == 403
    assert harness.executor.calls == []


# --- status and queue pages -------------------------------------------------


@pytest.mark.asyncio
async def test_status_page_renders_every_summary_section(harness: Harness) -> None:
    try:
        response = await harness.authenticated_client().get("/console")
    finally:
        await harness.aclose()

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    page = response.text
    for value in (
        "demo",
        "lead-1",
        "max-a",
        "task-1",
        "task-2",
        "green",
        "waiting on review",
    ):
        assert value in page, value


@pytest.mark.asyncio
async def test_status_page_links_every_action_form(harness: Harness) -> None:
    try:
        response = await harness.authenticated_client().get("/console")
    finally:
        await harness.aclose()

    for slug in ACTION_SLUGS:
        assert f'href="/console/actions/{slug}"' in response.text, slug


@pytest.mark.asyncio
async def test_view_values_are_html_escaped(harness: Harness) -> None:
    try:
        harness.status.summary_value = sanitized_summary(
            project_alias="<script>alert(1)</script>"
        )
        response = await harness.authenticated_client().get("/console")
    finally:
        await harness.aclose()

    assert response.status_code == 200
    assert "<script>" not in response.text
    assert "&lt;script&gt;" in response.text


@pytest.mark.asyncio
async def test_status_page_renders_no_banner_when_system_is_on(
    harness: Harness,
) -> None:
    try:
        response = await harness.authenticated_client().get("/console")
    finally:
        await harness.aclose()

    assert response.status_code == 200
    assert "Execution held" not in response.text
    assert "No paused projects." in response.text


@pytest.mark.asyncio
async def test_status_page_renders_held_system_state_banner(harness: Harness) -> None:
    """INFRA-341: a held/wind-down system state must be clearly visible
    and must name the supported resume path -- the operator CLI's
    ``system-resume`` (INFRA-330) -- never a console button or form."""
    try:
        harness.status.summary_value = sanitized_summary().model_copy(
            update={
                "system_state": SystemOperatingStateView(
                    intent="off",
                    phase="off",
                    reason="operator turned the system off",
                    execution_allowed=False,
                )
            }
        )
        response = await harness.authenticated_client().get("/console")
    finally:
        await harness.aclose()

    assert response.status_code == 200
    page = response.text
    assert "Execution held" in page
    assert "operator turned the system off" in page
    assert "hermes-orchestrator system-resume" in page
    # No console mutation path for it: INFRA-330 made wind-down/resume a
    # deliberate operator CLI action, not a hermes-command/console intent.
    assert "/console/actions/system-resume" not in page


@pytest.mark.asyncio
async def test_status_page_renders_paused_project_with_resume_link(
    harness: Harness,
) -> None:
    try:
        harness.status.summary_value = sanitized_summary().model_copy(
            update={
                "project_pauses": (
                    ProjectPauseView(
                        project_alias="demo",
                        reason="investigating a flaky suite",
                        actor="operator",
                        paused_at="2026-09-14T00:00:00+00:00",
                    ),
                )
            }
        )
        response = await harness.authenticated_client().get("/console")
    finally:
        await harness.aclose()

    assert response.status_code == 200
    page = response.text
    assert "investigating a flaky suite" in page
    assert 'href="/console/actions/resume"' in page


# --- accessibility and mobile rendering -------------------------------------


@pytest.mark.asyncio
async def test_every_page_is_mobile_first_and_accessible(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        prepared = await prepare_action(client, "pause", "demo")
        result = await confirm_action(client, "pause", prepared.text, "PAUSE DEMO")
        error = await prepare_action(client, "pause", "ghost")
        pages = [
            await client.get("/console"),
            await client.get("/projects/demo"),
            await harness.anonymous_client().get("/login"),
            await get_form(client, "pause"),
            await get_form(client, "queue"),
            prepared,
            result,
            error,
        ]
    finally:
        await harness.aclose()

    for page in pages:
        html = page.text
        url = page.request.url
        assert VIEWPORT_META in html, url
        assert '<html lang="en">' in html, url
        assert "<main>" in html, url
        assert "<h1>" in html, url
        assert "<script" not in html, url
        # The production CSP has no unsafe-inline: styling must arrive only
        # through the packaged same-origin stylesheet.
        assert '<link rel="stylesheet" href="/static/console.css">' in html, url
        assert "<style" not in html, url
        assert " style=" not in html, url


@pytest.mark.asyncio
async def test_stylesheet_is_served_same_origin_with_the_touch_rules(
    harness: Harness,
) -> None:
    try:
        response = await harness.anonymous_client().get("/static/console.css")
    finally:
        await harness.aclose()

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/css")
    for rule in ("min-height: 44px", "min-width: 44px", "font-size: 16px"):
        assert rule in response.text, rule


@pytest.mark.asyncio
async def test_every_visible_input_has_a_matching_label(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        prepared = await prepare_action(
            client, "queue", "demo", MUTATION_ACTIONS[-1][2]
        )
        pages = [
            *[await get_form(client, slug) for slug in ACTION_SLUGS],
            prepared,
        ]
    finally:
        await harness.aclose()

    for page in pages:
        html = page.text
        inputs = re.findall(r"<input[^>]*>", html)
        assert inputs, page.request.url
        for tag in inputs:
            if 'type="hidden"' in tag:
                continue
            identifier = re.search(r'id="([^"]+)"', tag)
            assert identifier is not None, (page.request.url, tag)
            assert f'<label for="{identifier.group(1)}"' in html, (
                page.request.url,
                tag,
            )


@pytest.mark.asyncio
async def test_status_page_has_navigation_landmark(harness: Harness) -> None:
    try:
        response = await harness.authenticated_client().get("/console")
    finally:
        await harness.aclose()

    assert "<nav>" in response.text


@pytest.mark.asyncio
async def test_security_headers_apply_to_console_pages(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        responses = [
            await client.get("/console"),
            await client.get("/"),
            await client.get("/projects/demo"),
            await get_form(client, "pause"),
            await harness.anonymous_client().get("/console"),
            await harness.anonymous_client().get("/"),
            await harness.anonymous_client().get("/login"),
            await harness.anonymous_client().get("/static/console.css"),
        ]
    finally:
        await harness.aclose()

    for response in responses:
        assert response.headers.get("cache-control") == "no-store", (
            response.request.url
        )
        assert response.headers.get("x-content-type-options") == "nosniff"
        assert response.headers.get("content-security-policy") == (
            "default-src 'self'; frame-ancestors 'none'; form-action 'self'"
        )


# --- interaction: the full flow for every action ----------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("slug", "target", "extra", "phrase", "intent", "id_field", "id_value"),
    MUTATION_ACTIONS,
)
async def test_each_action_flows_prepare_confirm_execute(
    harness: Harness,
    slug: str,
    target: str,
    extra: dict,
    phrase: str,
    intent: str,
    id_field: str,
    id_value: str,
) -> None:
    try:
        client = harness.authenticated_client()
        prepared = await prepare_action(client, slug, target, extra)
        assert prepared.status_code == 200
        assert phrase in prepared.text
        result = await confirm_action(client, slug, prepared.text, phrase)
    finally:
        await harness.aclose()

    assert result.status_code == 200
    assert "accepted" in result.text
    assert "corr-1" in result.text
    assert len(harness.executor.calls) == 1
    payload = harness.executor.calls[0]
    assert payload["intent"] == intent
    assert payload[id_field] == id_value


@pytest.mark.asyncio
async def test_result_page_never_renders_executor_state_values(
    harness: Harness,
) -> None:
    try:
        client = harness.authenticated_client()
        result = await run_action(client, "pause", "demo", "PAUSE DEMO")
    finally:
        await harness.aclose()

    assert result.status_code == 200
    assert "applied" not in result.text


@pytest.mark.asyncio
async def test_wrong_phrase_is_a_static_conflict_page(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        prepared = await prepare_action(client, "pause", "demo")
        response = await confirm_action(client, "pause", prepared.text, "wrong")
    finally:
        await harness.aclose()

    assert response.status_code == 409
    assert "phrase_mismatch" in response.text
    assert harness.executor.calls == []


@pytest.mark.asyncio
async def test_double_submit_of_the_same_confirm_form_executes_once(
    harness: Harness,
) -> None:
    try:
        client = harness.authenticated_client()
        prepared = await prepare_action(client, "pause", "demo")
        first = await confirm_action(client, "pause", prepared.text, "PAUSE DEMO")
        second = await confirm_action(client, "pause", prepared.text, "PAUSE DEMO")
    finally:
        await harness.aclose()

    assert first.status_code == 200
    assert second.status_code == 200
    assert "accepted" in second.text
    assert len(harness.executor.calls) == 1


@pytest.mark.asyncio
async def test_replayed_confirmation_with_new_key_is_rejected(
    harness: Harness,
) -> None:
    try:
        client = harness.authenticated_client()
        prepared = await prepare_action(client, "pause", "demo")
        first = await confirm_action(client, "pause", prepared.text, "PAUSE DEMO")
        replay = await confirm_action(
            client, "pause", prepared.text, "PAUSE DEMO", idempotency_key="other"
        )
    finally:
        await harness.aclose()

    assert first.status_code == 200
    assert replay.status_code == 409
    assert "confirmation_replayed" in replay.text
    assert len(harness.executor.calls) == 1


@pytest.mark.asyncio
async def test_key_reuse_across_confirmations_conflicts(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        first_prepared = await prepare_action(client, "pause", "demo")
        key = hidden_field(first_prepared.text, "idempotency_key")
        first = await confirm_action(client, "pause", first_prepared.text, "PAUSE DEMO")
        second_prepared = await prepare_action(client, "resume", "demo")
        second = await confirm_action(
            client, "resume", second_prepared.text, "RESUME DEMO", idempotency_key=key
        )
    finally:
        await harness.aclose()

    assert first.status_code == 200
    assert second.status_code == 409
    assert "idempotency_key_conflict" in second.text
    assert len(harness.executor.calls) == 1


@pytest.mark.asyncio
async def test_expired_confirmation_renders_a_static_gone_page(
    harness: Harness,
) -> None:
    try:
        client = harness.authenticated_client()
        prepared = await prepare_action(client, "pause", "demo")
        harness.clock.advance(seconds=121)
        response = await confirm_action(client, "pause", prepared.text, "PAUSE DEMO")
    finally:
        await harness.aclose()

    assert response.status_code == 410
    assert "confirmation_expired" in response.text
    assert harness.executor.calls == []


@pytest.mark.asyncio
async def test_crash_at_the_mutation_boundary_fails_closed(
    harness: Harness,
) -> None:
    try:
        client = harness.authenticated_client()
        prepared = await prepare_action(client, "pause", "demo")
        harness.executor.crash_next = True
        with pytest.raises(SimulatedCrash):
            await confirm_action(client, "pause", prepared.text, "PAUSE DEMO")
        retry = await confirm_action(client, "pause", prepared.text, "PAUSE DEMO")
    finally:
        await harness.aclose()

    assert retry.status_code == 409
    assert "execution_unresolved" in retry.text
    assert len(harness.executor.calls) == 1


@pytest.mark.asyncio
async def test_another_sessions_confirmation_is_unknown(harness: Harness) -> None:
    try:
        owner = harness.authenticated_client()
        intruder = harness.authenticated_client()
        prepared = await prepare_action(owner, "pause", "demo")
        intruder_form = await get_form(intruder, "pause")
        response = await intruder.post(
            "/console/actions/pause/confirm",
            data={
                "confirmation_id": hidden_field(prepared.text, "confirmation_id"),
                "confirmation_phrase": "PAUSE DEMO",
                "idempotency_key": "k-1",
                "csrf": hidden_field(intruder_form.text, "csrf"),
            },
        )
    finally:
        await harness.aclose()

    assert response.status_code == 404
    assert "unknown_confirmation" in response.text
    assert harness.executor.calls == []


# --- queue instruction identity ---------------------------------------------


@pytest.mark.asyncio
async def test_queue_form_offers_no_operator_instruction_input(
    harness: Harness,
) -> None:
    try:
        response = await get_form(harness.authenticated_client(), "queue")
    finally:
        await harness.aclose()

    assert response.status_code == 200
    assert 'name="issue_id"' in response.text
    assert 'name="priority"' in response.text
    assert "operator_instruction" not in response.text


@pytest.mark.asyncio
async def test_queue_executes_with_a_generated_session_bound_instruction_id(
    harness: Harness,
) -> None:
    try:
        client = harness.authenticated_client()
        prepared = await prepare_action(
            client, "queue", "demo", {"issue_id": "task-9", "priority": "2"}
        )
        result = await confirm_action(
            client, "queue", prepared.text, "QUEUE_ISSUE DEMO"
        )
    finally:
        await harness.aclose()

    assert result.status_code == 200
    assert len(harness.executor.calls) == 1
    instruction_id = harness.executor.calls[0]["operator_instruction_id"]
    assert instruction_id
    assert client_session_id(client) in instruction_id
    # The generated identity is audit data, never page content.
    assert instruction_id not in prepared.text
    assert instruction_id not in result.text


@pytest.mark.asyncio
async def test_injected_operator_instruction_id_never_reaches_the_executor(
    harness: Harness,
) -> None:
    try:
        response = await prepare_action(
            harness.authenticated_client(),
            "queue",
            "demo",
            {
                "issue_id": "task-9",
                "priority": "2",
                "operator_instruction_id": "chat-7",
            },
        )
    finally:
        await harness.aclose()

    assert response.status_code == 400
    assert "invalid_request" in response.text
    assert "chat-7" not in response.text
    assert harness.executor.calls == []


@pytest.mark.asyncio
async def test_distinct_submissions_receive_distinct_instruction_ids(
    harness: Harness,
) -> None:
    try:
        client = harness.authenticated_client()
        for _ in range(2):
            result = await run_action(
                client,
                "queue",
                "demo",
                "QUEUE_ISSUE DEMO",
                {"issue_id": "task-9", "priority": "2"},
            )
            assert result.status_code == 200
    finally:
        await harness.aclose()

    assert len(harness.executor.calls) == 2
    first, second = (
        call["operator_instruction_id"] for call in harness.executor.calls
    )
    assert first and second
    assert first != second


@pytest.mark.asyncio
async def test_idempotent_retry_keeps_the_original_instruction_identity(
    harness: Harness,
) -> None:
    try:
        client = harness.authenticated_client()
        prepared = await prepare_action(
            client, "queue", "demo", {"issue_id": "task-9", "priority": "2"}
        )
        first = await confirm_action(
            client, "queue", prepared.text, "QUEUE_ISSUE DEMO"
        )
        retry = await confirm_action(
            client, "queue", prepared.text, "QUEUE_ISSUE DEMO"
        )
    finally:
        await harness.aclose()

    assert first.status_code == 200
    assert retry.status_code == 200
    assert "accepted" in retry.text
    # One prepare means one minted identity: the retry returns the stored
    # result instead of executing a second command.
    assert len(harness.executor.calls) == 1
    assert harness.executor.calls[0]["operator_instruction_id"]


# --- root and project pages -------------------------------------------------


def two_project_summary() -> OperationsSummary:
    """Rows for 'demo' plus a second project whose values act as markers."""

    base = sanitized_summary()
    return OperationsSummary(
        projects=(
            *base.projects,
            ProjectView(project_alias="orbit", state="paused", age_seconds=8),
        ),
        workers=(
            *base.workers,
            WorkerView(
                worker_alias="lead-9",
                profile_alias="max-b",
                project_alias="orbit",
                state="working",
                age_seconds=45,
                context_band=ContextBand.OK,
            ),
        ),
        queue=(
            *base.queue,
            QueueItemView(
                issue_alias="task-77",
                project_alias="orbit",
                state="queued",
                age_seconds=6,
            ),
        ),
        resources=base.resources,
        reviews=(
            *base.reviews,
            ReviewView(
                issue_alias="task-88",
                project_alias="orbit",
                state="in_review",
                pr_url=MARKER_PR_URL,
                ci_status="amber",
                age_seconds=70,
            ),
        ),
        stalls=(
            *base.stalls,
            StallView(
                worker_alias="lead-9",
                project_alias="orbit",
                stall_summary="waiting on ci",
                age_seconds=300,
                checkpoint_eligible=False,
            ),
        ),
        system_state=base.system_state,
        project_pauses=base.project_pauses,
    )


@pytest.mark.asyncio
async def test_root_sends_anonymous_visitors_to_the_login_flow(
    harness: Harness,
) -> None:
    try:
        client = harness.anonymous_client()
        response = await client.get("/")
        login_page = await client.get("/login")
    finally:
        await harness.aclose()

    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert login_page.status_code == 200


@pytest.mark.asyncio
async def test_root_sends_authenticated_operators_to_the_dashboard(
    harness: Harness,
) -> None:
    try:
        client = harness.authenticated_client()
        response = await client.get("/")
        assert response.status_code == 303
        dashboard = await client.get(response.headers["location"])
    finally:
        await harness.aclose()

    # INFRA-357: the service origin (what the cmux console pane opens)
    # lands on the live dashboard, which links the status console.
    assert response.headers["location"] == "/dashboard"
    assert dashboard.status_code == 200
    # INFRA-560: the dashboard is the thin shell; console.js renders its
    # navigation (and the Settings view's link to /console) from the
    # config block.
    assert 'id="dashboard-config"' in dashboard.text
    assert 'id="mainNav"' in dashboard.text


@pytest.mark.asyncio
async def test_project_page_requires_authentication(harness: Harness) -> None:
    try:
        response = await harness.anonymous_client().get("/projects/demo")
    finally:
        await harness.aclose()

    assert response.status_code == 401
    assert "unauthorized" in response.text


@pytest.mark.asyncio
async def test_project_page_renders_only_that_projects_rows(
    harness: Harness,
) -> None:
    try:
        harness.status.summary_value = two_project_summary()
        response = await harness.authenticated_client().get("/projects/demo")
    finally:
        await harness.aclose()

    assert response.status_code == 200
    page = response.text
    for value in (
        "demo",
        "lead-1",
        "task-1",
        "task-2",
        CANONICAL_PR_URL,
        "waiting on review",
    ):
        assert value in page, value
    for marker in (
        "orbit",
        "lead-9",
        "task-77",
        "task-88",
        MARKER_PR_URL,
        "waiting on ci",
    ):
        assert marker not in page, marker


@pytest.mark.asyncio
async def test_second_project_page_renders_only_its_own_rows(
    harness: Harness,
) -> None:
    try:
        harness.status.summary_value = two_project_summary()
        response = await harness.authenticated_client().get("/projects/orbit")
    finally:
        await harness.aclose()

    assert response.status_code == 200
    page = response.text
    for value in (
        "orbit",
        "lead-9",
        "task-77",
        "task-88",
        MARKER_PR_URL,
        "waiting on ci",
    ):
        assert value in page, value
    for marker in (
        "lead-1",
        "task-1",
        "task-2",
        CANONICAL_PR_URL,
        "waiting on review",
    ):
        assert marker not in page, marker


@pytest.mark.asyncio
async def test_unknown_project_is_a_static_not_found_without_echo(
    harness: Harness,
) -> None:
    try:
        client = harness.authenticated_client()
        plain = await client.get("/projects/ghost-hunter2")
        hostile = await client.get("/projects/%3Cscript%3Ealert(1)%3C-script%3E")
    finally:
        await harness.aclose()

    for response in (plain, hostile):
        assert response.status_code == 404
        assert "unknown_project" in response.text
    assert "ghost" not in plain.text
    assert "hunter2" not in plain.text
    assert "<script" not in hostile.text
    assert "alert" not in hostile.text


@pytest.mark.asyncio
async def test_dashboard_and_project_pages_link_projects_and_prs_only(
    harness: Harness,
) -> None:
    try:
        harness.status.summary_value = two_project_summary()
        client = harness.authenticated_client()
        dashboard = await client.get("/console")
        demo = await client.get("/projects/demo")
        orbit = await client.get("/projects/orbit")
    finally:
        await harness.aclose()

    assert 'href="/projects/demo"' in dashboard.text
    assert 'href="/projects/orbit"' in dashboard.text
    internal = {
        "/",
        "/console",
        # INFRA-353: the status page links the project registry pages.
        "/console/projects",
        "/console/profiles",  # INFRA-355 profile/rollout page
        "/dashboard",  # INFRA-357 live dashboard
        "/projects/demo",
        "/projects/orbit",
        "/static/console.css",
        # INFRA-513: the instance profile rollout actions.
        "/console/actions/profile-apply",
        "/console/actions/profile-retry",
        "/console/actions/profile-revert",
    } | {f"/console/actions/{slug}" for slug in ACTION_SLUGS}
    # Each page may carry exactly its own projects' canonical PR links: the
    # dashboard both, each project page only its own repository's URL.
    expected_external = (
        (dashboard, {CANONICAL_PR_URL, MARKER_PR_URL}),
        (demo, {CANONICAL_PR_URL}),
        (orbit, {MARKER_PR_URL}),
    )
    for page, external in expected_external:
        assert page.status_code == 200
        hrefs = re.findall(r'href="([^"]+)"', page.text)
        assert {
            href for href in hrefs if not href.startswith("/")
        } == external, page.request.url
        for href in hrefs:
            assert href in internal | external, (page.request.url, href)
        assert "admin" not in page.text.lower()


class _PoisonedReviewSource:
    """A StatusSource whose only review carries an unprovable link binding."""

    def __init__(self, pr_url: str, project_alias: str = "demo") -> None:
        self._pr_url = pr_url
        self._project_alias = project_alias

    def projects(self):
        return []

    def workers(self):
        return []

    def queue_items(self):
        return []

    def resources(self):
        return None

    def reviews(self):
        return [
            ReviewInput(
                issue_alias="task-2",
                project_alias=self._project_alias,
                state="in_review",
                pr_url=self._pr_url,
                ci_status="green",
                age_seconds=90,
            )
        ]

    def stalls(self):
        return []


class _ListAuditSink:
    def __init__(self) -> None:
        self.events = []

    def append(self, event) -> None:
        self.events.append(event)


@pytest.mark.asyncio
async def test_unverified_review_link_fails_closed_without_leaking(
    harness: Harness,
) -> None:
    """An unprovable pr_url aborts the real sanitized view, so the console
    serves the static redaction page and the value reaches no response."""

    hostile = "https://phishing.example/pull/7"
    sink = _ListAuditSink()
    harness.status.provider = StatusViewService(
        source=_PoisonedReviewSource(hostile),
        audit=sink,
        github_repos=CONFIGURED_GITHUB_REPOS,
    )
    try:
        client = harness.authenticated_client()
        dashboard = await client.get("/console")
        project = await client.get("/projects/demo")
    finally:
        await harness.aclose()

    for response in (dashboard, project):
        assert response.status_code == 500
        assert "redaction_failure" in response.text
        assert hostile not in response.text
        assert "phishing" not in response.text
    assert len(sink.events) == 2
    for event in sink.events:
        assert event.payload["field"] == "pr_url"
        assert hostile not in json.dumps(event.payload)


@pytest.mark.parametrize(
    ("project_alias", "pr_url"),
    [
        # Project B carrying project A's canonical URL: canonical somewhere
        # is not canonical HERE — the binding to the row's project must hold.
        ("orbit", CANONICAL_PR_URL),
        ("demo", MARKER_PR_URL),
        # An unmapped alias fails closed even with a canonical-looking URL.
        ("ghost-project", CANONICAL_PR_URL),
    ],
)
@pytest.mark.asyncio
async def test_misbound_review_link_fails_closed_without_leaking(
    harness: Harness, project_alias: str, pr_url: str
) -> None:
    """A pr_url not provably bound to its own project's repository aborts
    the sanitized view: the static redaction page is served and neither the
    URL nor the alias reaches a response body or an audit payload."""

    sink = _ListAuditSink()
    harness.status.provider = StatusViewService(
        source=_PoisonedReviewSource(pr_url, project_alias),
        audit=sink,
        github_repos=CONFIGURED_GITHUB_REPOS,
    )
    try:
        client = harness.authenticated_client()
        dashboard = await client.get("/console")
        project = await client.get(f"/projects/{project_alias}")
    finally:
        await harness.aclose()

    for response in (dashboard, project):
        assert response.status_code == 500
        assert "redaction_failure" in response.text
        assert pr_url not in response.text
        assert project_alias not in response.text
    assert len(sink.events) == 2
    for event in sink.events:
        assert event.payload["field"] == "pr_url"
        serialized = json.dumps(event.payload)
        assert pr_url not in serialized
        assert project_alias not in serialized


# --- validation and static codes --------------------------------------------


@pytest.mark.asyncio
async def test_unknown_action_is_a_static_not_found(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        page = await client.get("/console/actions/frobnicate")
        form = await get_form(client, "pause")
        posted = await client.post(
            "/console/actions/frobnicate/prepare",
            data={"target": "demo", "csrf": hidden_field(form.text, "csrf")},
        )
    finally:
        await harness.aclose()

    assert page.status_code == 404
    assert "unknown_action" in page.text
    assert posted.status_code == 404
    assert "frobnicate" not in page.text


@pytest.mark.asyncio
async def test_unknown_target_is_a_static_not_found(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        response = await prepare_action(client, "pause", "ghost")
    finally:
        await harness.aclose()

    assert response.status_code == 404
    assert "unknown_target" in response.text
    assert "ghost" not in response.text


@pytest.mark.asyncio
async def test_invalid_parameters_are_a_static_code(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        response = await prepare_action(
            client,
            "queue",
            "demo",
            {"issue_id": "hunter2-issue", "priority": "9"},
        )
    finally:
        await harness.aclose()

    assert response.status_code == 400
    assert "invalid_parameters" in response.text
    assert "hunter2" not in response.text
    assert harness.executor.calls == []


@pytest.mark.asyncio
async def test_extra_form_fields_are_rejected_without_echo(
    harness: Harness,
) -> None:
    try:
        client = harness.authenticated_client()
        form = await get_form(client, "pause")
        response = await client.post(
            "/console/actions/pause/prepare",
            data={
                "target": "demo",
                "csrf": hidden_field(form.text, "csrf"),
                "sneaky": "hunter2-value",
            },
        )
    finally:
        await harness.aclose()

    assert response.status_code == 400
    assert "invalid_request" in response.text
    assert "hunter2" not in response.text
    assert harness.executor.calls == []


@pytest.mark.asyncio
async def test_missing_form_fields_are_rejected(harness: Harness) -> None:
    try:
        client = harness.authenticated_client()
        form = await get_form(client, "pause")
        response = await client.post(
            "/console/actions/pause/prepare",
            data={"csrf": hidden_field(form.text, "csrf")},
        )
    finally:
        await harness.aclose()

    assert response.status_code == 400
    assert "invalid_request" in response.text


# --- leakage sweep ----------------------------------------------------------


@pytest.mark.asyncio
async def test_no_forbidden_term_appears_in_any_console_page(
    harness: Harness,
) -> None:
    try:
        client = harness.authenticated_client()
        anonymous = harness.anonymous_client()
        prepared = await prepare_action(client, "pause", "demo")
        responses = [
            await anonymous.get("/console"),
            await anonymous.get("/"),
            await anonymous.get("/static/console.css"),
            await client.get("/console"),
            await client.get("/"),
            await client.get("/projects/demo"),
            await client.get("/projects/ghost"),
            *[await get_form(client, slug) for slug in ACTION_SLUGS],
            prepared,
            await confirm_action(client, "pause", prepared.text, "wrong"),
            await confirm_action(client, "pause", prepared.text, "PAUSE DEMO"),
            await prepare_action(client, "pause", "ghost"),
            await client.get("/console/actions/frobnicate"),
            await client.post(
                "/console/actions/pause/prepare", data={"target": "demo"}
            ),
        ]
    finally:
        await harness.aclose()

    for response in responses:
        lowered = sweepable_text(response)
        for term in FORBIDDEN_VALUE_TERMS:
            assert term not in lowered, (response.request.url, term)


# --- INFRA-351 dashboard shell (fixture-backed) ------------------------------


class _DenyStatusPolicy:
    """Denies every intent; stands in for a policy that has not granted
    STATUS, to exercise the same 403 shape ``/console`` itself defines."""

    def authorize(self, intent: RemoteIntent) -> AuthorizationDecision:
        return AuthorizationDecision(
            allowed=False, intent=intent, reason="denied for test"
        )


@pytest.fixture
def deny_policy_harness(tmp_path: Path):
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    keychain.create(REMOTE_SERVICE, TOKEN_ACCOUNT, "application-value-for-tests")
    database = Database.open(tmp_path / "deny-state.db")
    executor = FakeExecutor()
    status = FakeStatus()
    dependencies = RemoteDependencies(
        sessions=SessionService(keychain=keychain),
        csrf=CsrfService(keychain=keychain),
        policy=_DenyStatusPolicy(),
        status=status,
        confirmations=ConfirmationService(
            database=database,
            events=EventStore(database),
            policy=RemotePolicy(),
            targets=FakeTargets(),
            executor=executor,
        ),
        credentials=RemoteCredentialService(keychain=keychain),
        login_limiter=LoginRateLimiter(),
    )
    app = create_operations_app(dependencies)
    yield app, dependencies.sessions, status
    database.close()


@pytest.mark.asyncio
async def test_dashboard_requires_authentication(harness: Harness) -> None:
    try:
        response = await harness.anonymous_client().get("/dashboard")
    finally:
        await harness.aclose()

    assert response.status_code == 401
    assert "unauthorized" in response.text


@pytest.mark.asyncio
async def test_dashboard_requires_the_same_status_policy_grant(
    deny_policy_harness,
) -> None:
    app, sessions, status = deny_policy_harness
    cookie = sessions.create(FINGERPRINT)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app, client=CLIENT_ADDRESS),
        base_url="http://testserver",
        headers={"user-agent": USER_AGENT},
    )
    client.cookies.set(SESSION_COOKIE_NAME, cookie.value)
    try:
        response = await client.get("/dashboard")
    finally:
        await client.aclose()

    assert response.status_code == 403
    assert "forbidden_intent" in response.text
    assert status.calls == 0


@pytest.mark.asyncio
async def test_dashboard_shell_never_reads_the_live_status_source(
    harness: Harness,
) -> None:
    # The page is a thin shell: it renders only its config island and
    # never touches the sanitized status read path (the script polls the
    # JSON endpoints). ``/console`` exercises the live path for contrast.
    harness.status.provider = None
    try:
        client = harness.authenticated_client()
        response = await client.get("/dashboard")
        assert harness.status.calls == 0
        await client.get("/console")
    finally:
        await harness.aclose()

    assert response.status_code == 200
    assert harness.status.calls == 1


@pytest.mark.asyncio
async def test_dashboard_default_route_renders_the_shell(harness: Harness) -> None:
    # INFRA-560: the product route is the live dashboard, a thin shell --
    # no inlined snapshot, no sample data; a leftover ``?fixture=`` is
    # ignored. The page's script names any reason from snapshot.json.
    try:
        client = harness.authenticated_client()
        response = await client.get("/dashboard")
        with_fixture = await client.get("/dashboard?fixture=branching")
    finally:
        await harness.aclose()

    assert response.status_code == 200
    body = response.text
    assert 'id="dashboard-config"' in body
    assert 'id="dashboard-snapshot"' not in body
    assert "data-mockup" not in body
    assert 'id="themePreference"' in body
    assert "System" in body and "Light" in body and "Dark" in body
    assert with_fixture.status_code == 200
    assert 'id="dashboard-snapshot"' not in with_fixture.text
    assert "task-b" not in with_fixture.text


@pytest.mark.asyncio
async def test_design_mockup_route_is_retired(harness: Harness) -> None:
    # INFRA-560 slice D retired the INFRA-357 ``/dashboard/mockup`` route
    # and its ``dashboard_mockup`` flag: no sample data ships in the
    # package and the route does not exist under any wiring.
    paths = {getattr(route, "path", None) for route in harness.app.routes}
    try:
        response = await harness.authenticated_client().get(
            "/dashboard/mockup?fixture=branching"
        )
    finally:
        await harness.aclose()

    assert "/dashboard" in paths
    assert "/dashboard/mockup" not in paths
    assert response.status_code == 404
    retired = "hermes_orchestrator.remote.dashboard_mockup"
    assert importlib.util.find_spec(retired) is None


def test_large_dashboard_fixture_yields_100_nested_task_nodes() -> None:
    tasks = [
        task
        for project in DASHBOARD_FIXTURES["large"]()["projects"]
        for task in project["tasks"]
    ]
    task_ids = [task["task_id"] for task in tasks]
    assert len(task_ids) == 100
    # Real multi-level grouping, not just a flat list: many tasks name
    # another task in the fixture as their parent.
    nested = [task["parent_task_id"] for task in tasks if task["parent_task_id"]]
    assert len(nested) >= 80
    assert set(nested) <= set(task_ids)


def test_states_fixture_names_every_display_bucket() -> None:
    # The "states" fixture covers every display bucket, and the reference
    # mapping (which test_console_browser holds console.js's
    # ``displayState`` to) maps each task as its id documents.
    tasks = {
        task["task_id"]: task
        for project in DASHBOARD_FIXTURES["states"]()["projects"]
        for task in project["tasks"]
    }
    assert set(tasks) == set(STATES_FIXTURE_EXPECTATIONS)
    for task_id, expected in STATES_FIXTURE_EXPECTATIONS.items():
        assert expected_display_state(tasks[task_id]) == expected, task_id
    assert set(STATES_FIXTURE_EXPECTATIONS.values()) == set(DASHBOARD_TASK_STATES)


# --- INFRA-351 slice C2: vendored/static routes and CSP ---------------------


# (route, packaged-resource path, expected content-type prefix)
_STATIC_ASSET_ROUTES: tuple[tuple[str, str, str], ...] = (
    ("/static/console.js", "static/console.js", "text/javascript"),
    ("/static/task_editor.js", "static/task_editor.js", "text/javascript"),
    ("/static/theme.js", "static/theme.js", "text/javascript"),
    ("/static/theme.css", "static/theme.css", "text/css"),
    ("/static/vendor/README.md", "static/vendor/README.md", "text/markdown"),
    (
        "/static/vendor/anime-4.5.0.umd.min.js",
        "static/vendor/anime-4.5.0.umd.min.js",
        "text/javascript",
    ),
    (
        "/static/vendor/anime-LICENSE.md",
        "static/vendor/anime-LICENSE.md",
        "text/markdown",
    ),
    ("/static/vendor/jo-ui/jo.css", "static/vendor/jo-ui/jo.css", "text/css"),
    (
        "/static/vendor/jo-ui/jo-ui.js",
        "static/vendor/jo-ui/jo-ui.js",
        "text/javascript",
    ),
    (
        "/static/vendor/jo-ui/tokens.css",
        "static/vendor/jo-ui/tokens.css",
        "text/css",
    ),
    (
        "/static/vendor/jo-ui/InterVariable.woff2",
        "static/vendor/jo-ui/InterVariable.woff2",
        "font/woff2",
    ),
    (
        "/static/vendor/jo-ui/Inter-LICENSE.txt",
        "static/vendor/jo-ui/Inter-LICENSE.txt",
        "text/plain",
    ),
    (
        "/static/vendor/jo-ui/README.md",
        "static/vendor/jo-ui/README.md",
        "text/markdown",
    ),
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "package_path", "content_type"), _STATIC_ASSET_ROUTES
)
async def test_new_static_and_vendored_routes_serve_exact_packaged_bytes(
    harness: Harness, route: str, package_path: str, content_type: str
) -> None:
    try:
        response = await harness.anonymous_client().get(route)
    finally:
        await harness.aclose()

    assert response.status_code == 200, route
    assert response.headers["content-type"].startswith(content_type), route
    expected = (
        resources.files("hermes_orchestrator.remote")
        .joinpath(package_path)
        .read_bytes()
    )
    assert response.content == expected
    assert (
        hashlib.sha256(response.content).hexdigest()
        == hashlib.sha256(expected).hexdigest()
    )


_SCRIPT_TAG = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.S)


@pytest.mark.asyncio
async def test_dashboard_html_carries_no_inline_script_or_style(
    harness: Harness,
) -> None:
    """The production CSP is default-src 'self' with no unsafe-inline: every
    ``<script>`` on the page must either be external (a ``src=`` attribute
    and no body) or the one JSON data island carrying the fixture snapshot
    (``type="application/json"``, never executed as script) -- and no
    ``style`` attribute or ``<style>`` tag may appear anywhere."""

    try:
        response = await harness.authenticated_client().get("/dashboard")
    finally:
        await harness.aclose()

    assert response.status_code == 200
    body = response.text
    assert "<style" not in body
    assert " style=" not in body
    scripts = _SCRIPT_TAG.findall(body)
    assert scripts, "expected at least the snapshot and loader scripts"
    saw_json_island = False
    for attrs, content in scripts:
        if 'type="application/json"' in attrs:
            saw_json_island = True
            continue
        assert "src=" in attrs, (attrs, content)
        assert content.strip() == "", (attrs, content)
    assert saw_json_island


# --- INFRA-351 correction packet P3: claims, evidence, history, labels -----
#
# INFRA-560: the task inspector renders client-side, so the claims,
# dependencies, owner, evidence/history honesty and worker-label proofs
# live in tests/remote/test_console_browser.py (``test_inspector_*`` and
# ``test_worker_count_is_labelled_observed_and_limit_configured``).


# --- INFRA-351 packaged artifact -- wheel build/import/serve (slice C4, ---
# --- correction 404b6a03 P1) ------------------------------------------------
#
# ``console.py`` constructs a Jinja2 ``PackageLoader`` for ``remote/templates``
# and reads ``console.js``, ``theme.js``, ``theme.css``, the whole vendored
# tree, and the packaged font at import time (see the module docstring's
# INFRA-351 slice C2 comment). None of that is exercised by the in-process
# ``httpx.ASGITransport`` tests above, which import ``console`` straight out
# of the source tree and never touch what ``setuptools``/``uv`` actually
# package. These tests build the real wheel, inspect it, and import the
# *production* console from an isolated unpack with no source tree on
# ``sys.path`` at all -- the only way to prove the packaging bug the P1
# packet described (a wheel missing templates/vendor/font assets, import
# failing with ``PackageLoader could not find a 'templates' directory``)
# cannot recur.

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PACKAGE_ROOT = _REPO_ROOT / "src" / "hermes_orchestrator"

# (wheel member path relative to the package, source file) -- every asset
# ``console.py`` reads at import time or serves by route.
_PACKAGED_ASSETS = [
    (
        "remote/templates/console.html",
        _PACKAGE_ROOT / "remote/templates/console.html",
    ),
    ("remote/static/console.js", _PACKAGE_ROOT / "remote/static/console.js"),
    (
        "remote/static/task_editor.js",
        _PACKAGE_ROOT / "remote/static/task_editor.js",
    ),
    ("remote/static/theme.js", _PACKAGE_ROOT / "remote/static/theme.js"),
    ("remote/static/theme.css", _PACKAGE_ROOT / "remote/static/theme.css"),
    ("remote/static/console.css", _PACKAGE_ROOT / "remote/static/console.css"),
    (
        "remote/static/vendor/README.md",
        _PACKAGE_ROOT / "remote/static/vendor/README.md",
    ),
    (
        "remote/static/vendor/anime-4.5.0.umd.min.js",
        _PACKAGE_ROOT / "remote/static/vendor/anime-4.5.0.umd.min.js",
    ),
    (
        "remote/static/vendor/anime-LICENSE.md",
        _PACKAGE_ROOT / "remote/static/vendor/anime-LICENSE.md",
    ),
    (
        "remote/static/vendor/jo-ui/jo.css",
        _PACKAGE_ROOT / "remote/static/vendor/jo-ui/jo.css",
    ),
    (
        "remote/static/vendor/jo-ui/jo-ui.js",
        _PACKAGE_ROOT / "remote/static/vendor/jo-ui/jo-ui.js",
    ),
    (
        "remote/static/vendor/jo-ui/tokens.css",
        _PACKAGE_ROOT / "remote/static/vendor/jo-ui/tokens.css",
    ),
    (
        "remote/static/vendor/jo-ui/InterVariable.woff2",
        _PACKAGE_ROOT / "remote/static/vendor/jo-ui/InterVariable.woff2",
    ),
    (
        "remote/static/vendor/jo-ui/Inter-LICENSE.txt",
        _PACKAGE_ROOT / "remote/static/vendor/jo-ui/Inter-LICENSE.txt",
    ),
    (
        "remote/static/vendor/jo-ui/README.md",
        _PACKAGE_ROOT / "remote/static/vendor/jo-ui/README.md",
    ),
]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture(scope="module")
def built_wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Builds the real wheel from the current source tree, fully offline,
    the same way a release export does. Skips (never fails) only when the
    build tool itself is unavailable in this environment -- otherwise it
    must run and its failure is this test's failure."""

    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not on PATH; cannot build the wheel artifact")
    out_dir = tmp_path_factory.mktemp("dist")
    completed = subprocess.run(
        [uv, "build", "--wheel", "--offline", "--out-dir", str(out_dir)],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        pytest.fail(
            "uv build --wheel --offline failed "
            f"(exit {completed.returncode}):\n{completed.stdout}\n{completed.stderr}"
        )
    wheels = sorted(out_dir.glob("hermes_orchestrator-*-py3-none-any.whl"))
    assert len(wheels) == 1, f"expected exactly one built wheel, found {wheels}"
    return wheels[0]


def test_wheel_packages_every_template_and_static_asset_byte_exact(
    built_wheel: Path,
) -> None:
    with zipfile.ZipFile(built_wheel) as archive:
        names = set(archive.namelist())
        for member, source in _PACKAGED_ASSETS:
            wheel_member = f"hermes_orchestrator/{member}"
            assert wheel_member in names, f"{wheel_member} missing from wheel"
            assert _sha256(archive.read(wheel_member)) == _sha256(
                source.read_bytes()
            ), f"{wheel_member} bytes differ from {source}"

        # License/provenance files stay packaged alongside the code.
        assert any(name.endswith("licenses/NOTICE") for name in names)


@pytest.fixture(scope="module")
def unpacked_wheel(
    built_wheel: Path, tmp_path_factory: pytest.TempPathFactory
) -> Path:
    unpack_dir = tmp_path_factory.mktemp("unpack")
    with zipfile.ZipFile(built_wheel) as archive:
        archive.extractall(unpack_dir)
    return unpack_dir


# Runs as a standalone ``-S`` (no site initialization) subprocess so the
# venv's editable-install ``.pth`` file -- which would otherwise splice the
# source tree back onto ``sys.path`` -- is never processed. Only the
# unpacked wheel directory and the venv's site-packages (for third-party
# dependencies) are added, both by explicit ``sys.path`` entries rather than
# ``site.addsitedir``, so no other ``.pth`` file is read either.
_ISOLATED_PROBE_SCRIPT = '''
import asyncio
import hashlib
import json
import sys
from pathlib import Path

wheel_dir, site_packages, result_path, db_path = sys.argv[1:5]
sys.path.insert(0, wheel_dir)
sys.path.append(site_packages)

import httpx  # noqa: E402
from hermes_orchestrator.db import Database  # noqa: E402
from hermes_orchestrator.events import EventStore  # noqa: E402
from hermes_orchestrator.remote.api import (  # noqa: E402
    RemoteDependencies,
    create_operations_app,
)
from hermes_orchestrator.remote.auth import (  # noqa: E402
    SESSION_COOKIE_NAME,
    CsrfService,
    LoginRateLimiter,
    RemoteCredentialService,
    SessionService,
)
from hermes_orchestrator.remote.commands import ConfirmationService  # noqa: E402
from hermes_orchestrator.remote.policy import RemotePolicy  # noqa: E402
import hermes_orchestrator.remote.console as console_module  # noqa: E402

REMOTE_SERVICE = "hermes-orchestrator-remote"
SIGNING_ACCOUNT = "session-signing"
TOKEN_ACCOUNT = "token"
CLIENT_ADDRESS = ("127.0.0.1", 9999)
USER_AGENT = "artifact-isolation-probe"


class InMemoryKeychain:
    def __init__(self):
        self._items = {}

    def read(self, service, account):
        return self._items[(service, account)]

    def read_classified(self, service, account):
        return self._items[(service, account)]

    def create(self, service, account, secret):
        self._items[(service, account)] = secret


class DummyStatus:
    def summary(self):
        raise AssertionError("the dashboard route must never read status")


class DummyTargets:
    def exists(self, kind, name):
        return False


class DummyExecutor:
    def supports(self, intent):
        return False

    def execute(self, raw):
        raise AssertionError("no mutation route is exercised by this probe")


async def _main():
    keychain = InMemoryKeychain()
    keychain.create(REMOTE_SERVICE, SIGNING_ACCOUNT, "signing-secret-for-probe")
    keychain.create(REMOTE_SERVICE, TOKEN_ACCOUNT, "application-value-for-probe")
    database = Database.open(Path(db_path))
    dependencies = RemoteDependencies(
        sessions=SessionService(keychain=keychain),
        csrf=CsrfService(keychain=keychain),
        policy=RemotePolicy(),
        status=DummyStatus(),
        confirmations=ConfirmationService(
            database=database,
            events=EventStore(database),
            policy=RemotePolicy(),
            targets=DummyTargets(),
            executor=DummyExecutor(),
        ),
        credentials=RemoteCredentialService(keychain=keychain),
        login_limiter=LoginRateLimiter(),
    )
    app = create_operations_app(dependencies)

    transport = httpx.ASGITransport(app, client=CLIENT_ADDRESS)
    results = {}
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"user-agent": USER_AGENT},
    ) as client:
        cookie = dependencies.sessions.create(f"{CLIENT_ADDRESS[0]}|{USER_AGENT}")
        client.cookies.set(SESSION_COOKIE_NAME, cookie.value)

        for path in (
            "/dashboard",
            "/static/console.js",
            "/static/vendor/jo-ui/tokens.css",
            "/static/vendor/jo-ui/InterVariable.woff2",
            "/static/vendor/anime-4.5.0.umd.min.js",
        ):
            response = await client.get(path)
            results[path] = {
                "status_code": response.status_code,
                "sha256": hashlib.sha256(response.content).hexdigest(),
                "text": response.text if "dashboard" in path else "",
            }
    database.close()

    with open(result_path, "w") as handle:
        json.dump(
            {
                "results": results,
                "module_file": console_module.__file__,
                "package_file": sys.modules["hermes_orchestrator"].__file__,
            },
            handle,
        )


asyncio.run(_main())
'''


def test_wheel_imports_and_serves_from_an_isolated_unpack_with_no_source_tree(
    unpacked_wheel: Path, tmp_path: Path
) -> None:
    script = tmp_path / "isolated_probe.py"
    script.write_text(_ISOLATED_PROBE_SCRIPT)
    result_path = tmp_path / "result.json"
    db_path = tmp_path / "probe.db"
    site_packages = sysconfig.get_paths()["purelib"]

    completed = subprocess.run(
        [
            sys.executable,
            "-S",  # no site initialization: the editable install's .pth
            # (which points back at src/) is never read.
            str(script),
            str(unpacked_wheel),
            site_packages,
            str(result_path),
            str(db_path),
        ],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
    )
    assert completed.returncode == 0, (
        "isolated import/serve probe failed:\n"
        f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    )

    payload = json.loads(result_path.read_text())

    # Proves the isolation actually held: the production module resolved
    # from the unpacked wheel, never the editable-install source tree.
    module_file = Path(payload["module_file"]).resolve()
    package_file = Path(payload["package_file"]).resolve()
    unpacked = unpacked_wheel.resolve()
    assert module_file.is_relative_to(unpacked)
    assert package_file.is_relative_to(unpacked)
    assert not module_file.is_relative_to(_REPO_ROOT / "src")

    dashboard = payload["results"]["/dashboard"]
    assert dashboard["status_code"] == 200
    assert 'id="dashboard-config"' in dashboard["text"]
    assert "/static/console.js" in dashboard["text"]

    for path, source in (
        ("/static/console.js", _PACKAGE_ROOT / "remote/static/console.js"),
        (
            "/static/vendor/jo-ui/tokens.css",
            _PACKAGE_ROOT / "remote/static/vendor/jo-ui/tokens.css",
        ),
        (
            "/static/vendor/jo-ui/InterVariable.woff2",
            _PACKAGE_ROOT / "remote/static/vendor/jo-ui/InterVariable.woff2",
        ),
        (
            "/static/vendor/anime-4.5.0.umd.min.js",
            _PACKAGE_ROOT / "remote/static/vendor/anime-4.5.0.umd.min.js",
        ),
    ):
        entry = payload["results"][path]
        assert entry["status_code"] == 200
        assert entry["sha256"] == _sha256(source.read_bytes())


def test_uv_cache_keys_cover_every_packaged_non_python_asset_class() -> None:
    """Fast static supplement, NOT a proof of invalidation: checks that a
    template, a top-level static file, and a nested vendor/font file are
    each covered by at least one uv ``cache-keys`` glob, using uv's own
    glob semantics (``pathlib.PurePath.full_match``, which is what ``**``
    recursive globbing means for uv's TOML ``cache-keys``). This only
    proves the globs *would* match those paths; it never invokes uv, never
    builds or reuses a cache, and never inspects a rebuilt artifact. The
    real, uv-driven proof that a change to each asset class invalidates a
    cached wheel and rebuilds with the new bytes is
    ``test_uv_cache_probe_invalidates_on_asset_change`` below (correction
    5b9dc9eb P1)."""

    manifest = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text())
    cache_key_globs = [
        entry["file"]
        for entry in manifest["tool"]["uv"]["cache-keys"]
        if "file" in entry
    ]

    probes = {
        "template": "src/hermes_orchestrator/remote/templates/console.html",
        "top-level script": "src/hermes_orchestrator/remote/static/console.js",
        "nested vendor/font": (
            "src/hermes_orchestrator/remote/static/vendor/jo-ui/InterVariable.woff2"
        ),
    }
    for label, probe in probes.items():
        candidate = PurePosixPath(probe)
        assert any(candidate.full_match(glob) for glob in cache_key_globs), (
            f"no uv cache-keys glob covers the {label} asset {probe!r}: "
            f"{cache_key_globs}"
        )


# --- INFRA-351 real uv cache invalidation probes (correction 5b9dc9eb P1) --
#
# The static glob-membership test above only proves each asset class is
# *named* by a cache-keys glob; it never invokes uv, never builds or reuses
# a cache, and never inspects a rebuilt artifact. These tests instead drive
# uv's real, production-equivalent cached-wheel path -- the one an exported
# runtime artifact actually goes through (see the ``[tool.uv]`` comment in
# pyproject.toml, INFRA-195) -- for a template, a top-level static script,
# and a nested vendor/font asset, independently, each against its own
# disposable project copy, venv, and ``--cache-dir``.
#
# The production-equivalent path that consults ``cache-keys`` is a
# *non-explicit* local-path install: ``uv pip install <path>`` given
# directly on the command line always rebuilds (uv marks an explicit CLI
# source tree "for reinstall" unconditionally, matching pip's own local-dir
# behaviour), so it can never demonstrate cache *reuse*. ``uv sync`` of the
# project's own root is not an explicit CLI source-tree argument, and does
# consult the cache-keys-derived "cache info" to decide whether to reuse a
# previously built, non-editable wheel install -- this is what these probes
# exercise, via ``uv sync --no-editable``.
#
# Seeding the pinned build backend (setuptools) is the one place these
# probes deliberately read the HOST's default uv cache rather than the
# probe's isolated ``--cache-dir``: setuptools is unrelated to the
# packaging/cache-keys mechanism under test, is already present in the host
# cache (the ``built_wheel`` fixture above already proves an offline build
# resolves it from there), and vendoring or network-fetching it here would
# only add flakiness without adding coverage. ``uv sync`` also prunes
# anything absent from its resolution -- including setuptools, since the
# probe project declares no build-time dependency on it -- from the probe's
# disposable venv on every call, so it is reseeded (from the host cache,
# ~5ms) immediately before every ``uv sync`` invocation, not just once.
# Every other package (pydantic, fastapi, playwright, ...) is stripped from
# the probe project's copied ``pyproject.toml`` entirely, so no other
# package ever needs to be resolved, fetched, or cached.


def _build_backend_requirement() -> str:
    """The exact ``build-system.requires`` pin from the real pyproject.toml
    (e.g. ``setuptools==83.0.0``), used to reseed each probe's disposable
    venv with the pinned build backend from the host's default uv cache."""
    manifest = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text())
    requires = manifest["build-system"]["requires"]
    assert len(requires) == 1, (
        f"expected exactly one build backend requirement, found {requires}"
    )
    return requires[0]


@functools.lru_cache(maxsize=1)
def _hermetic_probe_pyproject_text() -> str:
    """The real pyproject.toml's text with the runtime ``dependencies``,
    ``[project.scripts]``, and ``[dependency-groups]`` stripped, so a
    probe's disposable ``uv sync`` never needs to resolve or fetch
    pydantic, fastapi, playwright, or anything else unrelated to the
    packaging/cache mechanism this correction packet exercises.
    ``[tool.uv] cache-keys`` and ``[tool.setuptools.package-data]`` --  the
    configuration actually under test -- are left byte-for-byte untouched,
    and this function asserts that they survive the transform unchanged so
    a future reshuffle of pyproject.toml fails loudly here rather than
    silently degrading the probes below into something that never resolves
    the intended configuration.
    """
    original = (_REPO_ROOT / "pyproject.toml").read_text()
    text = re.sub(
        r"dependencies = \[[^\]]*\]", "dependencies = []", original, count=1
    )
    text = re.sub(r"\[project\.scripts\][^\[]*", "", text, count=1)
    text = re.sub(
        r"\[dependency-groups\].*?\n\n", "", text, count=1, flags=re.DOTALL
    )

    parsed = tomllib.loads(text)
    reference = tomllib.loads(original)
    assert parsed["project"]["dependencies"] == []
    assert "scripts" not in parsed["project"]
    assert "dependency-groups" not in parsed
    assert parsed["tool"]["uv"]["cache-keys"] == reference["tool"]["uv"]["cache-keys"]
    assert (
        parsed["tool"]["setuptools"]["package-data"]
        == reference["tool"]["setuptools"]["package-data"]
    )
    return text


def _write_hermetic_probe_project(dest: Path) -> None:
    """Copies only what a wheel build/install needs -- the stripped
    pyproject.toml, ``src/``, and the ``readme`` setuptools reads -- into
    ``dest``. No ``.git``, ``.venv``, ``tests``, or ``dist`` is copied, so
    each probe's disposable project is small and fast to materialize."""
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "pyproject.toml").write_text(_hermetic_probe_pyproject_text())
    (dest / "README.md").write_text((_REPO_ROOT / "README.md").read_text())
    shutil.copytree(_REPO_ROOT / "src", dest / "src")


def _run_uv(
    args: list[str], *, cwd: Path, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    uv = shutil.which("uv")
    assert uv is not None, "caller must check shutil.which('uv') first"
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [uv, *args], cwd=str(cwd), capture_output=True, text=True, env=env
    )


def _seed_build_backend(venv_python: Path) -> None:
    """Installs the pinned build backend into the probe's disposable venv
    from uv's default (host) cache -- read-only, and never the probe's own
    isolated ``--cache-dir`` -- then relied on by the immediately following
    ``uv sync --no-build-isolation-package`` call. See the module comment
    above for why this one dependency is seeded from the host cache."""
    completed = _run_uv(
        [
            "pip",
            "install",
            "--offline",
            "--python",
            str(venv_python),
            _build_backend_requirement(),
        ],
        cwd=venv_python.parent,
    )
    assert completed.returncode == 0, (
        "seeding the build backend from the host uv cache failed "
        f"(exit {completed.returncode}):\n{completed.stdout}\n{completed.stderr}"
    )


def _uv_sync_probe_project(
    project_dir: Path, venv_dir: Path, cache_dir: Path
) -> subprocess.CompletedProcess[str]:
    """Installs the probe project into ``venv_dir`` non-editably, offline,
    against the isolated ``cache_dir`` -- the same cached, non-editable
    install uv performs when syncing an exported runtime artifact."""
    return _run_uv(
        [
            "sync",
            "--offline",
            "--no-editable",
            "--no-build-isolation-package",
            "hermes-orchestrator",
            "--cache-dir",
            str(cache_dir),
        ],
        cwd=project_dir,
        extra_env={"UV_PROJECT_ENVIRONMENT": str(venv_dir)},
    )


# label -> (path relative to src/hermes_orchestrator/, marker bytes appended
# to mutate it). One entry per asset class the P1 correction named.
_CACHE_PROBE_ASSETS: dict[str, tuple[str, bytes]] = {
    "template": (
        "remote/templates/console.html",
        b"\n<!-- uv-cache-probe:template -->\n",
    ),
    "top-level script": (
        "remote/static/console.js",
        b"\n// uv-cache-probe:top-level-script\n",
    ),
    "nested vendor/font": (
        "remote/static/vendor/jo-ui/InterVariable.woff2",
        b"UV-CACHE-PROBE-NESTED-VENDOR-FONT-MARKER",
    ),
}


@pytest.mark.parametrize("label", sorted(_CACHE_PROBE_ASSETS))
def test_uv_cache_probe_invalidates_on_asset_change(label: str, tmp_path: Path) -> None:
    """Warms one isolated uv cache for a disposable, non-editable install
    of the project into a disposable venv; reuses that cache unchanged as a
    negative control (proving the probe is actually cache-backed, not just
    always rebuilding); then mutates ONLY the named asset and reruns the
    identical ``uv sync`` against the SAME cache dir -- proving the change
    invalidates the cache, forces a rebuild, and the new bytes land in the
    installed package. Runs independently for each of the three packaged
    non-Python asset classes P1 required (template, top-level script,
    nested vendor/font asset), each with its own project copy, venv, and
    cache dir via pytest's per-parametrization ``tmp_path``.
    """
    if shutil.which("uv") is None:
        pytest.skip("uv is not on PATH; cannot exercise the uv cache probe")

    relative_asset, marker = _CACHE_PROBE_ASSETS[label]
    project_dir = tmp_path / "project"
    cache_dir = tmp_path / "cache"
    venv_dir = tmp_path / "venv"
    cache_dir.mkdir()

    _write_hermetic_probe_project(project_dir)
    source_asset = project_dir / "src" / "hermes_orchestrator" / relative_asset
    original_bytes = source_asset.read_bytes()
    installed_asset = (
        venv_dir
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
        / "hermes_orchestrator"
        / relative_asset
    )

    venv_completed = _run_uv(
        ["venv", "--python", sys.executable, str(venv_dir)], cwd=project_dir
    )
    assert venv_completed.returncode == 0, (
        f"uv venv failed (exit {venv_completed.returncode}):\n"
        f"{venv_completed.stdout}\n{venv_completed.stderr}"
    )
    venv_python = venv_dir / "bin" / "python"

    # --- warm: first install against the isolated, empty cache ---
    _seed_build_backend(venv_python)
    warm = _uv_sync_probe_project(project_dir, venv_dir, cache_dir)
    assert warm.returncode == 0, (
        f"warm uv sync failed (exit {warm.returncode}):\n{warm.stdout}\n{warm.stderr}"
    )
    warm_output = warm.stdout + warm.stderr
    assert "Building hermes-orchestrator" in warm_output, (
        f"expected the warm install to build (empty cache); got:\n{warm_output}"
    )
    assert installed_asset.read_bytes() == original_bytes

    # --- negative control: an unchanged rerun must REUSE the warmed cache,
    # not rebuild -- otherwise this probe would never actually exercise
    # caching and could not distinguish "cache invalidated" from "always
    # rebuilds regardless of the cache." ---
    _seed_build_backend(venv_python)
    control = _uv_sync_probe_project(project_dir, venv_dir, cache_dir)
    assert control.returncode == 0, (
        f"control uv sync failed (exit {control.returncode}):\n"
        f"{control.stdout}\n{control.stderr}"
    )
    control_output = control.stdout + control.stderr
    assert "Building hermes-orchestrator" not in control_output, (
        "expected the unchanged rerun to reuse the warmed cache without "
        f"rebuilding; got:\n{control_output}"
    )
    assert installed_asset.read_bytes() == original_bytes

    # --- mutate ONLY the named asset; rerun against the SAME cache dir,
    # with no --no-cache / --refresh / --reinstall escape hatch ---
    with open(source_asset, "ab") as handle:
        handle.write(marker)
    _seed_build_backend(venv_python)
    rebuilt = _uv_sync_probe_project(project_dir, venv_dir, cache_dir)
    assert rebuilt.returncode == 0, (
        f"post-mutation uv sync failed (exit {rebuilt.returncode}):\n"
        f"{rebuilt.stdout}\n{rebuilt.stderr}"
    )
    rebuilt_output = rebuilt.stdout + rebuilt.stderr
    assert "Building hermes-orchestrator" in rebuilt_output, (
        f"expected changing the {label} asset to invalidate the cache and "
        f"force a rebuild; got:\n{rebuilt_output}"
    )
    assert installed_asset.read_bytes() == original_bytes + marker, (
        f"expected the rebuilt, installed {label} asset to contain the "
        "changed bytes"
    )
