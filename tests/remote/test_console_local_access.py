"""Direct loopback console access without a login page (INFRA-356).

Every case here is driven at the REAL HTTP entry point: a real
``uvicorn.Server`` thread on an ephemeral loopback port (``port=0``,
never 8787) serving the app ``create_operations_app`` builds from the
real ``build_console_dependencies``, exercised by a real ``httpx.Client``
over loopback HTTP. The only substituted boundary is the macOS-Keychain
I/O object -- an isolated in-memory ``FakeKeychain`` seeded exclusively
through the real ``RemoteCredentialService.initialize()`` -- exactly the
pattern ``tests/integration/test_remote_security_acceptance.py`` uses.

The one case a real socket cannot express, a NON-loopback TCP peer
reaching this listener, is driven through ``httpx.ASGITransport`` against
the same app object with an explicit remote ``client`` address; every
other signal (the ``Host`` header, the listener's own port, the absence
of forwarding headers) is identical to the local case, so the peer
address is the only thing under test.
"""

from __future__ import annotations

import json
import re
import socket
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from starlette.requests import Request

from hermes_orchestrator.db import Database
from hermes_orchestrator.orchestrator_workspace import default_console_url
from hermes_orchestrator.remote.api import create_operations_app
from hermes_orchestrator.remote.auth import (
    SESSION_COOKIE_NAME,
    RemoteCredentialService,
    SessionService,
)
from hermes_orchestrator.remote.console import request_is_local
from hermes_orchestrator.remote.serve import build_console_dependencies
from tests.remote.test_auth import FakeKeychain

GITHUB_REPOS = {"demo": "acme/hermes-orchestrator-local-access-demo"}
USER_AGENT = "hermes-local-access-tests/1.0"
FOREIGN_ORIGIN = "https://rebind.example"


@dataclass(frozen=True)
class LocalHarness:
    """A served console plus the app object the ASGI-level case needs."""

    url: str
    port: int
    app: FastAPI
    credential: str
    keychain: FakeKeychain


@pytest.fixture(scope="module")
def harness(tmp_path_factory: pytest.TempPathFactory):
    store = FakeKeychain()
    credential = RemoteCredentialService(keychain=store).initialize()
    state_dir: Path = tmp_path_factory.mktemp("console-local-access")
    holder: dict[str, object] = {}
    configured = threading.Event()

    def serve() -> None:
        # The sqlite connection is single-thread: opened, wired and used
        # entirely inside the serving thread.
        database = Database.open(state_dir / "state.db")
        try:
            app = create_operations_app(
                build_console_dependencies(
                    database=database,
                    github_repos=GITHUB_REPOS,
                    secret_store=store,
                    playbook_path=state_dir / "playbooks.yaml",
                )
            )
            holder["app"] = app
            server = uvicorn.Server(
                uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
            )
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
    app = holder["app"]
    assert isinstance(app, FastAPI)
    yield LocalHarness(
        url=f"http://127.0.0.1:{port}",
        port=port,
        app=app,
        credential=credential,
        keychain=store,
    )
    server.should_exit = True
    thread.join(timeout=15)


def _client(harness: LocalHarness, **headers: str) -> httpx.Client:
    """A cookie-less client: a fresh browser profile, nothing stored."""

    return httpx.Client(
        base_url=harness.url,
        headers={"user-agent": USER_AGENT, **headers},
        follow_redirects=False,
    )


def hidden_field(page: str, name: str) -> str:
    match = re.search(rf'<input type="hidden" name="{name}" value="([^"]*)"', page)
    assert match is not None, f"no hidden {name!r} field in the rendered page"
    return match.group(1)


# ---------------------------------------------------------------------------
# The local path: no login page, no access code, no cookie bootstrap
# ---------------------------------------------------------------------------


def test_loopback_browser_opens_the_console_with_no_login_and_no_code(
    harness: LocalHarness,
) -> None:
    """The acceptance case: a fresh profile with no cookies opens the
    console directly. Nothing is typed, nothing is carried in the URL."""

    with _client(harness) as client:
        root = client.get("/")
        console = client.get("/console")
        status_page = client.get("/console")

    assert root.status_code == 303
    assert root.headers["location"] == "/dashboard"
    assert console.status_code == 200, console.text
    assert "Hermes operations console" in console.text
    # No credential was ever presented, and none is handed back either:
    # the local path mints no cookie for the browser to lose.
    assert SESSION_COOKIE_NAME not in console.headers.get("set-cookie", "")
    assert harness.credential not in console.text
    # A reload behaves identically -- no state was bootstrapped.
    assert status_page.status_code == 200


def test_localhost_host_form_is_accepted_too(harness: LocalHarness) -> None:
    """The supported loopback hostname forms work consistently."""

    for host in (f"localhost:{harness.port}", f"127.0.0.1:{harness.port}"):
        with _client(harness, host=host) as client:
            response = client.get("/console")
        assert response.status_code == 200, (host, response.text)


def test_local_action_form_and_mutation_work_without_signing_in(
    harness: LocalHarness,
) -> None:
    """An authorized action endpoint, driven end to end with no login."""

    with _client(harness) as client:
        form = client.get("/console/actions/pause")
        assert form.status_code == 200, form.text
        token = hidden_field(form.text, "csrf")
        prepared = client.post(
            "/console/actions/pause/prepare",
            data={"csrf": token, "target": "demo"},
        )

    assert prepared.status_code == 200, prepared.text
    assert "confirmation_phrase" in prepared.text


# ---------------------------------------------------------------------------
# Everything that is not provably local keeps exactly today's behaviour
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "header",
    [
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "forwarded",
        "via",
        "cf-connecting-ip",
        "true-client-ip",
        "x-real-ip",
        "tailscale-user-login",
        # INFRA-356 correction: each of these arrives alone in some real
        # relay shape (Tailscale Funnel, a CDN), and each used to pass.
        "tailscale-funnel-request",
        "tailscale-headers-info",
        "cdn-loop",
    ],
)
def test_a_forwarding_header_still_requires_login(
    harness: LocalHarness, header: str
) -> None:
    """A relay on this host forwarding remote traffic into the SAME
    loopback listener (``tailscale serve --bg --yes
    http://127.0.0.1:8787``) is the reason the peer address is not proof.
    Any forwarding marker refuses; it is never used to grant."""

    with _client(harness, **{header: "203.0.113.9"}) as client:
        console = client.get("/console")
        root = client.get("/")

    assert console.status_code == 401
    assert "unauthorized" in console.text
    assert root.status_code == 303
    assert root.headers["location"] == "/login"


def test_a_forged_loopback_forwarded_for_still_requires_login(
    harness: LocalHarness,
) -> None:
    """Presence refuses; a forwarding header can never make a request
    MORE local than it would otherwise be."""

    with _client(harness, **{"x-forwarded-for": "127.0.0.1"}) as client:
        response = client.get("/console")

    assert response.status_code == 401
    assert "unauthorized" in response.text


def test_a_foreign_host_header_is_refused(harness: LocalHarness) -> None:
    """DNS rebinding: a remote page whose name resolves to 127.0.0.1
    reaches this listener with a loopback peer, but the browser sends the
    ATTACKER's name in Host, and Host cannot be set from script."""

    with _client(harness, host="rebind.example") as client:
        console = client.get("/console")
        root = client.get("/")

    assert console.status_code == 401
    assert "unauthorized" in console.text
    assert root.status_code == 303
    assert root.headers["location"] == "/login"


def test_a_loopback_host_with_the_wrong_port_is_refused(
    harness: LocalHarness,
) -> None:
    """The Host authority must name the port this listener is actually
    bound to; a mismatch means something forwarded the request."""

    with _client(harness, host=f"127.0.0.1:{harness.port + 1}") as client:
        response = client.get("/console")

    assert response.status_code == 401
    assert "unauthorized" in response.text


@pytest.mark.asyncio
async def test_a_non_loopback_peer_requires_login_exactly_as_today(
    harness: LocalHarness,
) -> None:
    """Every other signal is identical to the local case -- the loopback
    Host with this listener's port, no forwarding header -- so the TCP
    peer address is the only thing under test."""

    transport = httpx.ASGITransport(harness.app, client=("203.0.113.9", 54321))
    async with httpx.AsyncClient(
        transport=transport,
        base_url=f"http://127.0.0.1:{harness.port}",
        headers={"user-agent": USER_AGENT},
        follow_redirects=False,
    ) as client:
        console = await client.get("/console")
        dashboard = await client.get("/dashboard")
        root = await client.get("/")

    assert console.status_code == 401
    assert "unauthorized" in console.text
    assert dashboard.status_code == 401
    assert "unauthorized" in dashboard.text
    assert root.status_code == 303
    assert root.headers["location"] == "/login"


@pytest.mark.asyncio
async def test_a_loopback_peer_over_the_same_transport_is_local(
    harness: LocalHarness,
) -> None:
    """The control for the case above: same transport, same headers, a
    loopback peer -- so the refusal there is the peer address and nothing
    incidental to the transport.

    Both routes here are deliberately database-free (``/`` routes on
    session state alone, ``/dashboard`` renders a code-generated
    fixture), because this transport runs the app in the test's thread
    while the served harness owns its sqlite connection in its own.
    """

    transport = httpx.ASGITransport(harness.app, client=("127.0.0.1", 54321))
    async with httpx.AsyncClient(
        transport=transport,
        base_url=f"http://127.0.0.1:{harness.port}",
        headers={"user-agent": USER_AGENT},
        follow_redirects=False,
    ) as client:
        root = await client.get("/")
        dashboard = await client.get("/dashboard")

    assert root.status_code == 303
    assert root.headers["location"] == "/dashboard"
    assert dashboard.status_code == 200, dashboard.text


def test_a_cross_origin_state_changing_request_is_refused(
    harness: LocalHarness,
) -> None:
    """A remote page driving the operator's local browser reaches this
    listener with every locality signal intact, so the mutation gate is
    the pre-existing CSRF proof: the token is HMAC'd with the Keychain
    signing secret and bound to session, method and path, and no
    cross-origin caller can read a page this server rendered (no CORS
    headers are emitted; the CSP is ``default-src 'self'``)."""

    headers = {"origin": FOREIGN_ORIGIN, "referer": f"{FOREIGN_ORIGIN}/"}
    with _client(harness, **headers) as client:
        without_token = client.post(
            "/console/actions/pause/prepare", data={"target": "demo"}
        )
        forged_token = client.post(
            "/console/actions/pause/prepare",
            data={"csrf": "forged.token", "target": "demo"},
        )

    for response in (without_token, forged_token):
        assert response.status_code == 403, response.text
        assert "csrf_rejected" in response.text


# ---------------------------------------------------------------------------
# The remote policy is untouched
# ---------------------------------------------------------------------------


def test_the_json_api_still_refuses_an_unauthenticated_local_read(
    harness: LocalHarness,
) -> None:
    """The local rule is confined to the browser console. The JSON
    surface -- the phone/tailnet path, which the server-rendered console
    never calls -- keeps today's policy byte for byte, including the
    runbook's ``curl -i http://127.0.0.1:8787/api/status`` -> 401."""

    with _client(harness) as client:
        response = client.get("/api/status")

    assert response.status_code == 401
    assert response.json() == {"code": "unauthorized"}


def test_the_login_flow_still_works_for_the_remote_path(
    harness: LocalHarness,
) -> None:
    """A foreign Host (a stand-in for the tailnet FQDN) still renders the
    login page and still accepts the application credential."""

    with _client(harness, host="console.tailnet.example") as client:
        form = client.get("/login")
        submitted = client.post("/login", data={"passcode": harness.credential})

    assert form.status_code == 200
    assert 'name="passcode"' in form.text
    assert submitted.status_code == 303
    assert submitted.headers["location"] == "/dashboard"
    assert SESSION_COOKIE_NAME in submitted.headers["set-cookie"]


def _dashboard_config(page: str) -> dict:
    match = re.search(
        r'<script type="application/json" id="dashboard-config">(.*?)</script>',
        page,
        re.S,
    )
    assert match is not None, "no dashboard-config island in the rendered page"
    return json.loads(match.group(1))


def test_a_remote_session_renders_the_dashboard_read_only(
    harness: LocalHarness,
) -> None:
    """M7: a remote (non-local, tailnet) session that loads ``/dashboard``
    renders with ``editable`` false and no CSRF token -- no edit controls
    -- exactly like every local-only read already refuses it 403. A
    loopback browser, by contrast, renders editable."""

    with _client(harness, host="console.tailnet.example") as client:
        submitted = client.post("/login", data={"passcode": harness.credential})
        assert submitted.status_code == 303
        remote_page = client.get("/dashboard")

    assert remote_page.status_code == 200, remote_page.text
    remote_config = _dashboard_config(remote_page.text)
    assert remote_config["editable"] is False
    assert remote_config["csrf"] is None

    with _client(harness) as client:
        local_page = client.get("/dashboard")

    assert local_page.status_code == 200, local_page.text
    local_config = _dashboard_config(local_page.text)
    assert local_config["editable"] is True
    assert local_config["csrf"]


# ---------------------------------------------------------------------------
# The harness-managed launch
# ---------------------------------------------------------------------------


def test_the_managed_launch_url_carries_no_code_or_token() -> None:
    """The URL the cmux-managed console surface is pointed at is the
    plain loopback origin: no query string, no fragment, no userinfo --
    ``validate_console_url``'s grammar makes those unrepresentable."""

    url = default_console_url()

    assert url == "http://127.0.0.1:8787/"
    for forbidden in ("?", "#", "@", "token", "code", "passcode", "session"):
        assert forbidden not in url, forbidden


# ---------------------------------------------------------------------------
# Host: exactly two strings are local (INFRA-356 correction, MINOR-1/MINOR-2)
#
# These cases are driven over a raw socket against the SAME running uvicorn
# server, because an httpx client cannot express a non-ASCII Host, a repeated
# Host or a request with no Host at all -- and those are precisely the shapes
# the parser has to refuse without raising.
# ---------------------------------------------------------------------------


def raw_request(
    harness: LocalHarness,
    *,
    host_lines: tuple[bytes, ...],
    path: bytes = b"/console",
    version: bytes = b"HTTP/1.1",
) -> int:
    """Send one literal request and return its status code."""

    lines = [b"GET " + path + b" " + version]
    lines.extend(host_lines)
    lines.append(b"user-agent: " + USER_AGENT.encode())
    lines.append(b"connection: close")
    payload = b"\r\n".join(lines) + b"\r\n\r\n"
    with socket.create_connection(("127.0.0.1", harness.port), timeout=15) as sock:
        sock.sendall(payload)
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    raw = b"".join(chunks)
    assert raw.startswith(b"HTTP/1.1 "), raw[:120]
    return int(raw.split(b" ", 2)[1])


@pytest.mark.parametrize(
    "template",
    [
        b"127.0.0.2:%d",  # another 127.0.0.0/8 address the listener never binds
        b"127.1:%d",
        b"[::1]:%d",  # unreachable: the listener binds IPv4 loopback only
        b"[::ffff:127.0.0.1]:%d",
        b"[::1%%25lo0]:%d",  # scope id
        b"user@127.0.0.1:%d",  # userinfo
        b"127.0.0.1.:%d",  # trailing dot
        b"127.0.0.1 :%d",  # internal whitespace
        b"localhost.localdomain:%d",
        b"127.0.0.1:0%d",  # leading-zero port
        b"127.0.0.1:+%d",
    ],
)
def test_only_the_two_exact_loopback_host_strings_are_local(
    harness: LocalHarness, template: bytes
) -> None:
    """The Host authority is compared against the two strings a browser on
    this host can actually produce. Everything else -- every form that is
    only reachable through a relay -- keeps today's login."""

    host = template % harness.port
    assert raw_request(harness, host_lines=(b"host: " + host,)) == 401, host


@pytest.mark.parametrize("port_bytes", [b"\xb2", b"\xef\xbc\x98\xef\xbc\x97"])
def test_a_non_ascii_port_refuses_instead_of_raising(
    harness: LocalHarness, port_bytes: bytes
) -> None:
    """``str.isdigit()`` is true for superscript and full-width digits that
    ``int()`` then rejects, so the old parser raised on the pre-auth path.
    A cookie-less client must never be able to reach a 500."""

    status = raw_request(
        harness, host_lines=(b"host: 127.0.0.1:" + port_bytes,)
    )
    assert status == 401, status


def test_the_two_accepted_host_forms_open_the_console(
    harness: LocalHarness,
) -> None:
    """The only two authorities a local browser produces, including the
    case-insensitive name form."""

    for host in (
        b"host: 127.0.0.1:%d" % harness.port,
        b"host: localhost:%d" % harness.port,
        b"Host: LOCALHOST:%d" % harness.port,
    ):
        assert raw_request(harness, host_lines=(host,)) == 200, host


def test_a_missing_or_repeated_host_fails_closed(harness: LocalHarness) -> None:
    """No Host (an HTTP/1.0 request) is not local; two Host headers are
    rejected by the HTTP layer itself. Neither reaches the console."""

    absent = raw_request(harness, host_lines=(), version=b"HTTP/1.0")
    repeated = raw_request(
        harness,
        host_lines=(
            b"host: 127.0.0.1:%d" % harness.port,
            b"host: 127.0.0.1:%d" % harness.port,
        ),
    )
    assert absent == 401, absent
    assert repeated == 400, repeated


# ---------------------------------------------------------------------------
# Cookie state never strands a local browser (MINOR-5), and the two sessions
# are never interchangeable (the critique's Verified-6, kept true).
# ---------------------------------------------------------------------------


def _sessions(harness: LocalHarness, *, now=None) -> SessionService:
    if now is None:
        return SessionService(keychain=harness.keychain)
    return SessionService(keychain=harness.keychain, now=now)


def _lapsed_cookie(harness: LocalHarness) -> str:
    """A correctly signed cookie for this client that expired long ago."""

    stale = datetime.now(UTC) - timedelta(days=1)
    service = _sessions(harness, now=lambda: stale)
    return service.create(f"127.0.0.1|{USER_AGENT}").value


@pytest.mark.parametrize("kind", ["lapsed", "garbage"])
def test_an_unusable_cookie_falls_through_to_the_local_path(
    harness: LocalHarness, kind: str
) -> None:
    """The defect this issue is about: a cookie that has lapsed, or a
    cookie left over from anything at all, must not send a local browser
    to a login page."""

    value = _lapsed_cookie(harness) if kind == "lapsed" else "not.a-cookie"
    with _client(harness) as client:
        client.cookies.set(SESSION_COOKIE_NAME, value)
        console = client.get("/console")

    assert console.status_code == 200, console.text


def test_an_unusable_cookie_on_a_relayed_request_still_refuses(
    harness: LocalHarness,
) -> None:
    """The control: falling through is locality, not cookie leniency."""

    with _client(harness, **{"x-forwarded-for": "203.0.113.9"}) as client:
        client.cookies.set(SESSION_COOKIE_NAME, "not.a-cookie")
        console = client.get("/console")

    assert console.status_code == 401
    assert "unauthorized" in console.text


def test_a_lapsing_cookie_does_not_strand_the_next_local_post(
    harness: LocalHarness,
) -> None:
    """A local browser that once signed in renders its pages under the
    local session, so a POST made after the cookie lapses still carries a
    token this server accepts. Before the fix the page's token was bound
    to the cookie session and the next POST was refused once."""

    with _client(harness) as client:
        login = client.post("/login", data={"passcode": harness.credential})
        assert login.status_code == 303, login.text
        form = client.get("/console/actions/pause")
        assert form.status_code == 200, form.text
        token = hidden_field(form.text, "csrf")

    # The same local browser, one moment later, with the cookie gone.
    with _client(harness) as client:
        prepared = client.post(
            "/console/actions/pause/prepare",
            data={"csrf": token, "target": "demo"},
        )

    assert prepared.status_code == 200, prepared.text


def test_a_remote_session_token_is_refused_on_the_local_session(
    harness: LocalHarness,
) -> None:
    """A token minted for a cookie session carried by the tailnet path is
    not a local capability."""

    remote_headers = {"host": "console.tailnet.example"}
    with _client(harness, **remote_headers) as client:
        login = client.post("/login", data={"passcode": harness.credential})
        assert login.status_code == 303, login.text
        form = client.get("/console/actions/pause")
        assert form.status_code == 200, form.text
        remote_token = hidden_field(form.text, "csrf")

    with _client(harness) as client:
        prepared = client.post(
            "/console/actions/pause/prepare",
            data={"csrf": remote_token, "target": "demo"},
        )

    assert prepared.status_code == 403, prepared.text
    assert "csrf_rejected" in prepared.text


def test_a_local_token_is_refused_on_a_remote_cookie_session(
    harness: LocalHarness,
) -> None:
    """And the reverse: a token read off a local page cannot drive the
    tailnet session."""

    with _client(harness) as client:
        form = client.get("/console/actions/pause")
        assert form.status_code == 200, form.text
        local_token = hidden_field(form.text, "csrf")

    remote_headers = {"host": "console.tailnet.example"}
    with _client(harness, **remote_headers) as client:
        login = client.post("/login", data={"passcode": harness.credential})
        assert login.status_code == 303, login.text
        prepared = client.post(
            "/console/actions/pause/prepare",
            data={"csrf": local_token, "target": "demo"},
        )

    assert prepared.status_code == 403, prepared.text
    assert "csrf_rejected" in prepared.text


def test_local_logout_lands_the_browser_back_on_the_open_console(
    harness: LocalHarness,
) -> None:
    """Logging out clears the cookie and redirects to the service origin,
    never to a passcode form: the browser follows / and locality is
    re-proven there, so a local operator who clicks Log out is put back on
    the console with no credential step. A remote logout keeps today's
    behaviour, because / sends a cookie-less caller to /login.

    Note what is NOT changed: /login itself is still reachable, and still
    renders the passcode form for a local caller. That is deliberate --
    it is how an operator checks the access code before going remote --
    and nothing now sends a local browser there."""

    with _client(harness) as client:
        console = client.get("/console")
        token = hidden_field(console.text, "csrf")
        logout = client.post("/logout", data={"csrf": token})
        landed = client.get(logout.headers["location"])
        reopened = client.get("/console")
        login_page = client.get("/login")

    assert logout.status_code == 303
    assert logout.headers["location"] == "/"
    assert landed.status_code == 303
    assert landed.headers["location"] == "/dashboard"
    assert reopened.status_code == 200, reopened.text
    # Deliberately still available, and deliberately no longer on the path
    # the browser takes after a local logout.
    assert login_page.status_code == 200, login_page.text
    assert 'name="passcode"' in login_page.text


def test_local_logout_also_revokes_the_cookie_session_the_browser_carried(
    harness: LocalHarness,
) -> None:
    """A browser can hold a cookie session minted over the relayed path
    and still be authenticated as the local session on loopback. Logging
    out revokes both, so a copy of that cookie cannot outlive the logout
    on the relayed path."""

    remote_headers = {"host": "console.tailnet.example"}
    with _client(harness, **remote_headers) as remote:
        login = remote.post("/login", data={"passcode": harness.credential})
        assert login.status_code == 303, login.text
        cookie = remote.cookies[SESSION_COOKIE_NAME]
        remote_page = remote.get("/console")
        assert remote_page.status_code == 200, remote_page.text
        remote_token = hidden_field(remote_page.text, "csrf")

    with _client(harness) as local:
        local.cookies.set(SESSION_COOKIE_NAME, cookie)
        console = local.get("/console")
        assert console.status_code == 200, console.text
        local_token = hidden_field(console.text, "csrf")
        logout = local.post("/logout", data={"csrf": local_token})

    with _client(harness, **remote_headers) as remote:
        remote.cookies.set(SESSION_COOKIE_NAME, cookie)
        after = remote.get("/console")

    # The page the local request rendered belonged to the local session,
    # not to the cookie it carried.
    assert local_token != remote_token
    assert logout.status_code == 303
    assert after.status_code == 401, after.text
    assert "unauthorized" in after.text


# ---------------------------------------------------------------------------
# The bind-host clause (TOO-DEFENSIVE-1): required, and it refuses.
# ---------------------------------------------------------------------------


def _local_scope(port: int) -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "path": "/console",
            "scheme": "http",
            "client": ("127.0.0.1", 54321),
            "server": ("127.0.0.1", port),
            "headers": [(b"host", f"127.0.0.1:{port}".encode())],
        }
    )


def test_a_non_loopback_bind_host_is_never_local() -> None:
    """``create_operations_app`` refuses to build the app for any other
    bind host, but the parameter is required precisely so a second
    construction site cannot inherit the permissive value by omission."""

    request = _local_scope(8787)

    assert request_is_local(request, bind_host="127.0.0.1") is True
    assert request_is_local(request, bind_host="0.0.0.0") is False
