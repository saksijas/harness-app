"""End-to-end remote security acceptance suite (INFRA-179).

This module drives the ASSEMBLED remote console graph adversarially: a real
``uvicorn.Server`` thread serving the app ``create_operations_app`` builds
from the real ``build_console_dependencies``, exercised by a real
``httpx.Client`` over loopback HTTP. Every service underneath -- the
production ``SessionService``, ``CsrfService``, ``LoginRateLimiter``,
``RemotePolicy``, ``ConfirmationService``, ``QueueService``,
``ProjectPauses``, and the real sqlite ``Database`` -- is production code.

The ONLY substituted boundary is the macOS-keychain I/O object: an isolated
in-memory ``FakeKeychain`` (from ``tests.remote.test_auth``), seeded
exclusively through the real ``RemoteCredentialService.initialize()``. A
second ``SessionService`` instance is constructed over that SAME fake
keychain with a ``FakeClock`` (also from ``tests.remote.test_auth``) solely
to forge an already-expired, otherwise-genuine session cookie -- the
signing key, the claims shape, and the verification path it is checked
against afterwards are all the real production code. Nothing here touches
the login keychain, launchctl, tailscale, or any live state database; the
serve-boundary tests (``verify_serve_status``, ``serve_enable_argv``,
``plan_install``, ``standard_inventory``) are pure functions inspected for
their return values only -- no binary is ever invoked.

Tests that share the module-scoped ``harness`` fixture run in file order:
the forbidden-intent and console-route checks run first (while the durable
command tables are still empty), then the exactly-once pause/replay flow,
then the session-control adversaries, then a redaction sweep over every
response body the suite collected along the way. The serve-boundary and
placeholder sections at the end are independent of the harness.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath

import httpx
import pytest
import uvicorn

from hermes_orchestrator.db import Database
from hermes_orchestrator.deploy.launchd import standard_inventory
from hermes_orchestrator.deploy.lifecycle import plan_install
from hermes_orchestrator.deploy.tailscale import (
    UnsafeTailscaleState,
    serve_enable_argv,
    verify_serve_status,
)
from hermes_orchestrator.remote.api import RemoteDependencies, create_operations_app
from hermes_orchestrator.remote.auth import (
    SESSION_COOKIE_NAME,
    RemoteCredentialService,
    SessionService,
)
from hermes_orchestrator.remote.policy import FORBIDDEN_INTENTS, RemoteIntent
from hermes_orchestrator.remote.serve import build_console_dependencies
from hermes_orchestrator.remote.views import FORBIDDEN_VALUE_TERMS
from tests.remote.test_auth import FakeClock, FakeKeychain

GITHUB_REPOS = {"demo": "acme/hermes-orchestrator-acceptance-demo"}
USER_AGENT = "hermes-security-acceptance-tests/1.0"
LOCKOUT_USER_AGENT = "hermes-security-acceptance-tests-lockout/1.0"
FORBIDDEN_INTENTS_SORTED = tuple(sorted(FORBIDDEN_INTENTS, key=lambda i: i.value))

# Every response body collected across the harness-driven sections, for the
# redaction sweep at the end of the module.
_RESPONSE_BODIES: list[tuple[str, str]] = []


@dataclass(frozen=True)
class Harness:
    """Everything a test needs to drive the served operations app."""

    url: str
    credential: str
    dependencies: RemoteDependencies
    database_path: Path
    store: FakeKeychain


@pytest.fixture(scope="module")
def harness(tmp_path_factory: pytest.TempPathFactory):
    store = FakeKeychain()
    # The sole seeding path: the REAL credential initialization against the
    # isolated in-memory store.
    credential = RemoteCredentialService(keychain=store).initialize()
    state_dir = tmp_path_factory.mktemp("remote-security-acceptance")
    database_path = state_dir / "state.db"
    playbook_path = state_dir / "playbooks.yaml"
    holder: dict[str, object] = {}
    configured = threading.Event()

    def serve() -> None:
        # The sqlite connection is single-thread; the database is opened,
        # wired, and used entirely inside the serving thread.
        database = Database.open(database_path)
        try:
            dependencies = build_console_dependencies(
                database=database,
                github_repos=GITHUB_REPOS,
                secret_store=store,
                playbook_path=playbook_path,
            )
            holder["dependencies"] = dependencies
            config = uvicorn.Config(
                create_operations_app(dependencies),
                host="127.0.0.1",
                port=0,
                log_level="warning",
            )
            server = uvicorn.Server(config)
            holder["server"] = server
            configured.set()
            server.run()
        finally:
            database.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    assert configured.wait(timeout=15), "server thread never configured"
    server = holder["server"]
    assert isinstance(server, uvicorn.Server)
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("uvicorn did not start inside the deadline")
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    dependencies = holder["dependencies"]
    assert isinstance(dependencies, RemoteDependencies)
    yield Harness(
        url=f"http://127.0.0.1:{port}",
        credential=credential,
        dependencies=dependencies,
        database_path=database_path,
        store=store,
    )
    server.should_exit = True
    thread.join(timeout=15)


def _client(harness: Harness, *, user_agent: str = USER_AGENT) -> httpx.Client:
    return httpx.Client(
        base_url=harness.url,
        headers={"user-agent": user_agent},
        follow_redirects=False,
    )


def _record(label: str, response: httpx.Response) -> httpx.Response:
    _RESPONSE_BODIES.append((label, response.text))
    return response


def _get(client: httpx.Client, path: str, *, label: str, **kwargs: object):
    return _record(label, client.get(path, **kwargs))


def _post(client: httpx.Client, path: str, *, label: str, **kwargs: object):
    return _record(label, client.post(path, **kwargs))


def _login(
    client: httpx.Client, credential: str, *, label: str = "login-submit"
) -> str:
    """Authenticate through the real login flow; return the cookie value."""

    response = _post(client, "/login", label=label, data={"passcode": credential})
    assert response.status_code == 303
    set_cookie = response.headers["set-cookie"]
    assert set_cookie.startswith(f"{SESSION_COOKIE_NAME}=")
    value = set_cookie.split(";", 1)[0].split("=", 1)[1]
    # The Secure attribute keeps httpx's jar from replaying the header
    # cookie over plain loopback HTTP; carry the value explicitly.
    client.cookies.set(SESSION_COOKIE_NAME, value)
    return value


def _csrf(harness: Harness, cookie_value: str, *, user_agent: str = USER_AGENT) -> str:
    """A token from the SAME production CsrfService the server verifies with."""

    claims = harness.dependencies.sessions.verify(
        cookie_value, f"127.0.0.1|{user_agent}"
    )
    return harness.dependencies.csrf.issue(claims.session_id)


def _prepare(
    client: httpx.Client,
    token: str | None,
    *,
    intent: str,
    target: str,
    parameters: dict[str, object] | None = None,
    label: str = "prepare",
) -> httpx.Response:
    headers = {"x-csrf-token": token} if token is not None else {}
    return _post(
        client,
        "/api/commands/prepare",
        label=label,
        json={"intent": intent, "target": target, "parameters": parameters or {}},
        headers=headers,
    )


def _confirm(
    client: httpx.Client,
    token: str | None,
    pending: dict[str, object],
    idempotency_key: str,
    *,
    label: str = "confirm",
) -> httpx.Response:
    headers = {"x-csrf-token": token} if token is not None else {}
    return _post(
        client,
        "/api/commands/confirm",
        label=label,
        json={
            "confirmation_id": pending["confirmation_id"],
            "confirmation_phrase": pending["confirmation_phrase"],
            "idempotency_key": idempotency_key,
        },
        headers=headers,
    )


def _query_one(
    database_path: Path, sql: str, parameters: tuple[object, ...] = ()
) -> tuple | None:
    connection = sqlite3.connect(database_path)
    try:
        return connection.execute(sql, parameters).fetchone()
    finally:
        connection.close()


def _event_payloads(
    database_path: Path, event_type: str, *, aggregate_id: str | None = None
) -> list[dict[str, object]]:
    connection = sqlite3.connect(database_path)
    try:
        if aggregate_id is None:
            rows = connection.execute(
                "SELECT payload_json FROM events WHERE event_type = ?",
                (event_type,),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT payload_json FROM events "
                "WHERE event_type = ? AND aggregate_id = ?",
                (event_type, aggregate_id),
            ).fetchall()
        return [json.loads(row[0]) for row in rows]
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# 1. Forbidden intents are unreachable over the assembled graph
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("intent", FORBIDDEN_INTENTS_SORTED, ids=lambda i: i.value)
def test_forbidden_intent_is_denied_at_prepare_with_zero_side_effects(
    harness: Harness, intent: RemoteIntent
) -> None:
    with _client(harness) as client:
        cookie_value = _login(client, harness.credential)
        token = _csrf(harness, cookie_value)
        response = _prepare(
            client,
            token,
            intent=intent.value,
            target="project:demo",
            label=f"prepare-forbidden-{intent.value}",
        )
    assert response.status_code == 403
    assert response.json() == {"code": "forbidden_intent"}
    # No pending row was ever inserted for this intent.
    pending_rows = _query_one(
        harness.database_path,
        "SELECT count(*) FROM remote_pending_commands WHERE intent = ?",
        (intent.value,),
    )
    assert pending_rows == (0,)
    # Exactly one denial was journaled, with the parseable intent recorded
    # and the reason fixed to the deny-by-default policy outcome.
    denied = _event_payloads(
        harness.database_path, "remote_command_denied", aggregate_id=intent.value
    )
    assert len(denied) == 1
    assert denied[0]["intent"] == intent.value
    assert denied[0]["reason"] == "intent_not_allowlisted"
    # The executor was never reached: no execution row and no executed
    # event exists anywhere for this intent.
    results_row = _query_one(
        harness.database_path, "SELECT count(*) FROM remote_command_results"
    )
    assert results_row == (0,)
    executed = _event_payloads(harness.database_path, "remote_command_executed")
    assert all(event["intent"] != intent.value for event in executed)


def test_crafted_pending_row_naming_a_forbidden_intent_is_denied_at_confirm(
    harness: Harness,
) -> None:
    # Even bypassing prepare with a hand-inserted pending row -- proving a
    # forged or once-live confirmation -- confirm re-parses and
    # re-authorizes the stored intent and must fail closed rather than
    # ever reaching the executor.
    with _client(harness) as client:
        cookie_value = _login(client, harness.credential)
        claims = harness.dependencies.sessions.verify(
            cookie_value, f"127.0.0.1|{USER_AGENT}"
        )
        token = _csrf(harness, cookie_value)
        now = datetime.now(UTC)
        phrase = "SHELL DEMO"
        database = Database.open(harness.database_path)
        try:
            with database.transaction() as connection:
                connection.execute(
                    "INSERT INTO remote_pending_commands("
                    "confirmation_id, session_id, intent, target, "
                    "confirmation_phrase, impact_summary, prepared_at, "
                    "expires_at, state, parameters_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                    (
                        "crafted-shell",
                        claims.session_id,
                        "shell",
                        "project:demo",
                        phrase,
                        "crafted row",
                        now.isoformat(),
                        (now + timedelta(seconds=120)).isoformat(),
                        "{}",
                    ),
                )
        finally:
            database.close()
        confirmed = _confirm(
            client,
            token,
            {"confirmation_id": "crafted-shell", "confirmation_phrase": phrase},
            "acceptance-crafted-shell-key",
            label="confirm-crafted-shell",
        )
    assert confirmed.status_code == 403
    assert confirmed.json() == {"code": "forbidden_intent"}
    # Nothing durable moved: the row was never claimed or executed.
    row = _query_one(
        harness.database_path,
        "SELECT state FROM remote_pending_commands WHERE confirmation_id = ?",
        ("crafted-shell",),
    )
    assert row == ("pending",)


@pytest.mark.parametrize("intent", FORBIDDEN_INTENTS_SORTED, ids=lambda i: i.value)
def test_no_console_action_route_exists_for_a_forbidden_intent(
    harness: Harness, intent: RemoteIntent
) -> None:
    # The console's action table is a closed set naming only the
    # allowlisted mutating intents; a forbidden intent has no slug under
    # either naming convention the console uses elsewhere (underscore, as
    # the intent itself; hyphenated, as the retired approve-handoff slug
    # was).
    candidates = {intent.value, intent.value.replace("_", "-")}
    with _client(harness) as client:
        _login(client, harness.credential)
        for slug in candidates:
            response = _get(
                client,
                f"/console/actions/{slug}",
                label=f"console-action-form-{slug}",
            )
            assert response.status_code == 404
            assert "unknown_action" in response.text


# ---------------------------------------------------------------------------
# 2. Exactly-once execution and replay rejection
# ---------------------------------------------------------------------------


def test_confirmed_pause_executes_exactly_once_and_replay_is_denied(
    harness: Harness,
) -> None:
    with _client(harness) as client:
        cookie_value = _login(client, harness.credential)
        token = _csrf(harness, cookie_value)
        prepared = _prepare(
            client,
            token,
            intent="pause",
            target="project:demo",
            label="prepare-pause",
        )
        assert prepared.status_code == 200
        pending = prepared.json()
        assert pending["confirmation_phrase"] == "PAUSE DEMO"

        first = _confirm(
            client, token, pending, "acceptance-pause-key-1", label="confirm-pause-1"
        )
        assert first.status_code == 200
        first_body = first.json()
        assert first_body["code"] == "accepted"
        assert first_body["state"]["project_key"] == "demo"

        # The SAME idempotency key against the same confirmation returns
        # the stored result verbatim -- no second execution.
        replay_same_key = _confirm(
            client,
            token,
            pending,
            "acceptance-pause-key-1",
            label="confirm-pause-replay-same-key",
        )
        assert replay_same_key.status_code == 200
        assert replay_same_key.json() == first_body

        # A NEW idempotency key against an already-executed confirmation is
        # a replay, not a fresh execution.
        replay_new_key = _confirm(
            client,
            token,
            pending,
            "acceptance-pause-key-2",
            label="confirm-pause-replay-new-key",
        )
    assert replay_new_key.status_code == 409
    assert replay_new_key.json() == {"code": "confirmation_replayed"}

    pause_rows = _query_one(
        harness.database_path,
        "SELECT count(*) FROM project_pauses WHERE project_key = 'demo'",
    )
    assert pause_rows == (1,)
    paused_events = _query_one(
        harness.database_path,
        "SELECT count(*) FROM events WHERE event_type = 'project.paused' "
        "AND aggregate_id = 'demo'",
    )
    assert paused_events == (1,)
    executed_events = _query_one(
        harness.database_path,
        "SELECT count(*) FROM events WHERE event_type = 'remote_command_executed'",
    )
    assert executed_events == (1,)
    results_rows = _query_one(
        harness.database_path,
        "SELECT count(*) FROM remote_command_results WHERE confirmation_id = ?",
        (pending["confirmation_id"],),
    )
    assert results_rows == (1,)


# ---------------------------------------------------------------------------
# 3. Session controls over the real graph
# ---------------------------------------------------------------------------


def test_expired_session_cookie_is_unauthorized_for_reads_and_mutations(
    harness: Harness,
) -> None:
    fingerprint = f"127.0.0.1|{USER_AGENT}"
    # A second SessionService bound to the SAME fake keychain (so the
    # signing key matches) but a FakeClock parked well before the 900s
    # session lifetime: the cookie it mints is structurally genuine and
    # already expired by the time the real graph's SessionService (using
    # the real clock) verifies it.
    stale_clock = FakeClock()
    stale_clock.current = datetime.now(UTC) - timedelta(seconds=1000)
    stale_sessions = SessionService(keychain=harness.store, now=stale_clock.now)
    expired_cookie = stale_sessions.create(fingerprint).value

    with _client(harness) as client:
        client.cookies.set(SESSION_COOKIE_NAME, expired_cookie)
        status_response = _get(client, "/api/status", label="status-expired")
        prepare_response = _prepare(
            client,
            "irrelevant-token",
            intent="pause",
            target="project:demo",
            label="prepare-expired",
        )
    assert status_response.status_code == 401
    assert status_response.json() == {"code": "unauthorized"}
    # Authentication is checked before CSRF, so an expired session is
    # refused on a mutation too, regardless of the (bogus) CSRF token.
    assert prepare_response.status_code == 401
    assert prepare_response.json() == {"code": "unauthorized"}


def test_missing_csrf_token_is_rejected_on_a_mutation(harness: Harness) -> None:
    with _client(harness) as client:
        _login(client, harness.credential)
        response = _prepare(
            client,
            None,
            intent="resume",
            target="project:demo",
            label="prepare-missing-csrf",
        )
    assert response.status_code == 403
    assert response.json() == {"code": "csrf_rejected"}


def test_csrf_token_minted_for_another_session_is_rejected(harness: Harness) -> None:
    with _client(harness) as client_a, _client(harness) as client_b:
        cookie_a = _login(client_a, harness.credential, label="login-session-a")
        _login(client_b, harness.credential, label="login-session-b")
        token_for_a = _csrf(harness, cookie_a)
        response = _prepare(
            client_b,
            token_for_a,
            intent="resume",
            target="project:demo",
            label="prepare-cross-session-csrf",
        )
    assert response.status_code == 403
    assert response.json() == {"code": "csrf_rejected"}


def test_five_failed_logins_lock_out_the_client_scoped_by_address_and_fingerprint(
    harness: Harness,
) -> None:
    # A dedicated user-agent (hence a dedicated fingerprint) isolates this
    # lockout from every other login the rest of the suite performs.
    with _client(harness, user_agent=LOCKOUT_USER_AGENT) as locked_client:
        for attempt in range(5):
            response = _post(
                locked_client,
                "/login",
                label=f"login-fail-{attempt}",
                data={"passcode": "wrong-passcode"},
            )
            assert response.status_code == 401
        sixth = _post(
            locked_client,
            "/login",
            label="login-locked-out",
            data={"passcode": "wrong-passcode"},
        )
    assert sixth.status_code == 429
    assert "rate_limited" in sixth.text

    # The lockout refuses a GENUINE credential identically: it is not
    # merely rejecting bad passcodes.
    with _client(harness, user_agent=LOCKOUT_USER_AGENT) as still_locked_client:
        still_locked = _post(
            still_locked_client,
            "/login",
            label="login-locked-out-genuine",
            data={"passcode": harness.credential},
        )
    assert still_locked.status_code == 429

    # A DIFFERENT fingerprint (distinct user-agent, same loopback address)
    # is wholly unaffected: the lockout is scoped per (address,
    # fingerprint), not per address alone.
    with _client(harness) as unlocked_client:
        cookie_value = _login(
            unlocked_client, harness.credential, label="login-unlocked"
        )
    assert cookie_value


# ---------------------------------------------------------------------------
# 4. Redaction sweep over every response body the suite collected
# ---------------------------------------------------------------------------


def _sanitize_known_ui_markup(text: str) -> str:
    """Strip the sign-in form's literal password-input HTML markup.

    ``type="password"`` and ``autocomplete="current-password"`` are fixed
    attribute literals the login page always renders (the standard
    browser-autofill idiom for the access-code field) -- UI markup, never
    a caller- or state-supplied VALUE. Stripping exactly these two literal
    substrings before sweeping cannot mask any OTHER occurrence of
    "password" (or any other forbidden term) appearing anywhere in a body.
    """

    return text.replace('type="password"', "").replace(
        'autocomplete="current-password"', ""
    )


def test_no_response_body_collected_in_the_suite_leaks_a_forbidden_value_term() -> (
    None
):
    assert len(_RESPONSE_BODIES) > 20, "expected many collected response bodies"
    offenders: list[tuple[str, str]] = []
    for label, body in _RESPONSE_BODIES:
        lowered = _sanitize_known_ui_markup(body).lower()
        for term in FORBIDDEN_VALUE_TERMS:
            if term in lowered:
                offenders.append((label, term))
    assert offenders == []


# ---------------------------------------------------------------------------
# 5. Serve boundary: pure functions, no I/O, no harness
# ---------------------------------------------------------------------------

_CONSOLE_PORT = 8787
_HOST_ENTRY = "host.tailnet.ts.net:443"
_SECOND_HOST_ENTRY = "second-node.tailnet.ts.net:443"

_BINARY = PurePosixPath("/opt/hermes/bin/hermes-orchestrator")
_CONFIG_REPO = PurePosixPath("/opt/hermes/config")
_STATE_DIR = PurePosixPath("/opt/hermes/state")
_LOG_DIR = PurePosixPath("/opt/hermes/logs")
_RENDERED_DIR = PurePosixPath("/opt/hermes/rendered")
_AGENTS_DIR = PurePosixPath("/opt/hermes/launch-agents")
_UID = 501


def _console_proxy_state(*, second_web_entry: dict[str, object] | None) -> str:
    web: dict[str, object] = {
        _HOST_ENTRY: {
            "Handlers": {"/": {"Proxy": f"http://127.0.0.1:{_CONSOLE_PORT}"}}
        }
    }
    if second_web_entry is not None:
        web.update(second_web_entry)
    return json.dumps({"TCP": {}, "Web": web, "AllowFunnel": {_HOST_ENTRY: False}})


def test_verify_serve_status_refuses_a_second_proxy_to_the_console_port() -> None:
    # A second Web host entry duplicating the exact orchestrator console
    # proxy is still an extra exposed surface, not a safe shape.
    raw = _console_proxy_state(
        second_web_entry={
            _SECOND_HOST_ENTRY: {
                "Handlers": {"/": {"Proxy": f"http://127.0.0.1:{_CONSOLE_PORT}"}}
            }
        }
    )
    with pytest.raises(UnsafeTailscaleState) as excinfo:
        verify_serve_status(raw, console_port=_CONSOLE_PORT, allow_absent=False)
    assert excinfo.value.code == "foreign_exposure"


def test_verify_serve_status_refuses_a_second_proxy_naming_another_port() -> None:
    # A second Web host entry proxying an unrelated port (18788, never
    # named anywhere else in this codebase) is refused the same way: the
    # structural violation (more than one Web entry) is what fails
    # closed, independent of which port the extra entry names.
    raw = _console_proxy_state(
        second_web_entry={
            _SECOND_HOST_ENTRY: {
                "Handlers": {"/": {"Proxy": "http://127.0.0.1:18788"}}
            }
        }
    )
    with pytest.raises(UnsafeTailscaleState) as excinfo:
        verify_serve_status(raw, console_port=_CONSOLE_PORT, allow_absent=False)
    assert excinfo.value.code == "foreign_exposure"


def test_serve_enable_argv_names_only_the_loopback_console_backend() -> None:
    assert serve_enable_argv(_CONSOLE_PORT) == (
        "tailscale",
        "serve",
        "--bg",
        "--yes",
        f"http://127.0.0.1:{_CONSOLE_PORT}",
    )


def _standard_inventory():
    return standard_inventory(
        binary=_BINARY,
        config_repo=_CONFIG_REPO,
        state_dir=_STATE_DIR,
        log_dir=_LOG_DIR,
        console_port=_CONSOLE_PORT,
    )


def test_install_plan_never_mutates_or_enables_serve_exposure() -> None:
    steps = plan_install(
        _standard_inventory(),
        rendered_dir=_RENDERED_DIR,
        launch_agents_dir=_AGENTS_DIR,
        uid=_UID,
        console_port=_CONSOLE_PORT,
    )
    codes = {step.code for step in steps}
    # Verified fact (tests/deploy/test_install_lifecycle.py::
    # test_install_plan_has_no_serve_mutation): install never enables
    # exposure; only plan_serve_enable ever does. Every tailscale argv
    # install DOES emit is a read-only status probe (serve/funnel status);
    # none is a "mutate" step and none carries the "--bg" flag that is
    # unique to serve_enable_argv.
    assert "mutate_serve_enable" not in codes
    tailscale_steps = [step for step in steps if step.argv[0] == "tailscale"]
    assert tailscale_steps, "expected the pre-install serve/funnel probes"
    assert all(step.kind == "probe" for step in tailscale_steps)
    assert not any("--bg" in step.argv for step in steps)


def test_standard_inventory_daemon_has_no_listener_only_operations_does() -> None:
    orchestrator, operations = _standard_inventory()
    assert orchestrator.listener is None
    assert "--port" not in orchestrator.program_arguments
    assert operations.listener is not None
    assert operations.listener.port == _CONSOLE_PORT
    assert operations.program_arguments.count("--port") == 1


# ---------------------------------------------------------------------------
# 6. Placeholders for later legs
# ---------------------------------------------------------------------------


@pytest.mark.skip(
    reason="blocked on INFRA-178 / INFRA-237 / INFRA-235+INFRA-236 merge"
)
def test_photon_allowlisting_holds_end_to_end() -> None:
    """Photon's device-side allowlisting (INFRA-178) is not on this branch."""


@pytest.mark.skip(
    reason="blocked on INFRA-178 / INFRA-237 / INFRA-235+INFRA-236 merge"
)
def test_watch_interactions_hold_end_to_end() -> None:
    """Watch companion interactions (INFRA-237) are not on this branch."""


@pytest.mark.skip(
    reason="blocked on INFRA-178 / INFRA-237 / INFRA-235+INFRA-236 merge"
)
def test_remote_disablement_leaves_no_residue() -> None:
    """Remote disablement (INFRA-235/INFRA-236) is not on this branch."""
