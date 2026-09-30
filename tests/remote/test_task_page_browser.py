"""INFRA-354: the task evidence page in a real headless browser under the
production CSP -- phone-width layout, and the alert-once-per-change
behaviour of ``task-evidence.js``.

Like ``test_console_browser.py`` the server runs on an ephemeral loopback
port with the sqlite database opened, written and closed entirely inside
the serving thread. A browser on 127.0.0.1 is the local session, so no
login is needed.
"""

from __future__ import annotations

import threading
import time

import pytest
import uvicorn
from playwright.sync_api import sync_playwright

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.publication_narrative import read_issue_base_url
from hermes_orchestrator.remote.api import RemoteDependencies, create_operations_app
from hermes_orchestrator.remote.auth import (
    REMOTE_SERVICE,
    TOKEN_ACCOUNT,
    CsrfService,
    LoginRateLimiter,
    RemoteCredentialService,
    SessionService,
)
from hermes_orchestrator.remote.commands import ConfirmationService
from hermes_orchestrator.remote.policy import RemotePolicy
from hermes_orchestrator.remote.task_page import DatabaseTaskEvidenceProvider
from tests import task_evidence_fixtures as fx
from tests.remote.test_auth import FakeKeychain
from tests.remote.test_console import FakeExecutor, FakeStatus, FakeTargets

STALLED_ISSUE = "INFRA-7201"
TRACE_ISSUE = "INFRA-7202"

CSP_VIOLATION_LISTENER = """
window.__cspViolations = [];
document.addEventListener('securitypolicyviolation', (event) => {
    window.__cspViolations.push(event.violatedDirective + ' ' + event.blockedURI);
});
"""


@pytest.fixture(scope="module")
def server_url(tmp_path_factory: pytest.TempPathFactory):
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    keychain.create(REMOTE_SERVICE, TOKEN_ACCOUNT, "application-value-for-tests")
    database_path = tmp_path_factory.mktemp("task-browser") / "state.db"
    holder: dict[str, object] = {}
    configured = threading.Event()

    def serve() -> None:
        database = Database.open(database_path)
        try:
            fx.package(database)
            fx.cell(database)
            fx.full_trace(database, TRACE_ISSUE, activation="intended", receipt=False)
            fx.admit(database, STALLED_ISSUE, state="review")
            fx.candidate(database, STALLED_ISSUE, "7" * 40, "ev-7201", minute=20)
            fx.wake(
                database,
                STALLED_ISSUE,
                "7" * 40,
                "ev-7201",
                state="stalled",
                minute=21,
            )
            dependencies = RemoteDependencies(
                sessions=SessionService(keychain=keychain),
                csrf=CsrfService(keychain=keychain),
                policy=RemotePolicy(),
                status=FakeStatus(),
                confirmations=ConfirmationService(
                    database=database,
                    events=EventStore(database),
                    policy=RemotePolicy(),
                    targets=FakeTargets(),
                    executor=FakeExecutor(),
                ),
                credentials=RemoteCredentialService(keychain=keychain),
                login_limiter=LoginRateLimiter(),
                task_evidence=DatabaseTaskEvidenceProvider(
                    database,
                    github_repos={fx.PROJECT: fx.REPO},
                    linear_base_url=read_issue_base_url,
                ),
            )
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
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=15)


def _chromium_or_skip(playwright):
    try:
        return playwright.chromium.launch()
    except Exception as error:  # pragma: no cover - depends on the host
        pytest.skip(f"headless Chromium is not available: {error}")


@pytest.mark.parametrize("width", [390, 1280])
def test_task_page_fits_the_viewport_under_the_production_csp(
    server_url: str, width: int
) -> None:
    with sync_playwright() as playwright:
        browser = _chromium_or_skip(playwright)
        try:
            page = browser.new_page(viewport={"width": width, "height": 900})
            page.add_init_script(CSP_VIOLATION_LISTENER)
            response = page.goto(
                f"{server_url}/dashboard/tasks/{fx.PROJECT}/{TRACE_ISSUE}"
            )
            assert response is not None and response.ok
            assert page.evaluate("() => window.__cspViolations") == []
            assert page.evaluate("() => document.documentElement.scrollWidth") <= width
            assert page.is_visible("text=Activation pending (intended)")
            # The latest candidate is disclosed; older history is collapsed.
            assert page.evaluate(
                "() => document.querySelector('details.te-candidate').open"
            )
            assert not page.evaluate(
                "() => document.querySelector('details.te-routine:last-of-type').open"
            )
        finally:
            browser.close()


def test_attention_alerts_once_per_meaningful_change(server_url: str) -> None:
    url = f"{server_url}/dashboard/tasks/{fx.PROJECT}/{STALLED_ISSUE}"
    with sync_playwright() as playwright:
        browser = _chromium_or_skip(playwright)
        try:
            page = browser.new_page()
            page.goto(url)
            item = page.locator(".te-attention__item")
            assert item.count() == 1
            assert "attention--new" in (item.get_attribute("class") or "")
            announced = page.inner_text("#te-attention-announcer")
            assert "1 new attention item(s): actionable_wait" in announced

            # Unchanged owner state: reload does not alert again.
            page.reload()
            assert "attention--new" not in (
                page.locator(".te-attention__item").get_attribute("class") or ""
            )
            assert page.inner_text("#te-attention-announcer") == ""
        finally:
            browser.close()
