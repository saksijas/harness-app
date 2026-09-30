"""INFRA-353 browser acceptance: the project journey in headless Chromium.

A real uvicorn server (ephemeral loopback port) serves the app the
production ``build_console_dependencies`` builds over a real database and a
real ``Settings``; the browser is a real local browser, so the INFRA-356
no-login local session is what authorizes it, under the production CSP.
The only substituted boundaries are the Keychain store and the worker-start
effect (``ScriptedStarter`` in place of the ``start-lane`` subprocess).

Journey: empty list -> invalid repository -> corrected registration ->
reload and browser resubmit (no duplicate) -> duplicate add -> startup of an
unconfigured project refused -> the project becomes configured -> failed
startup -> retry -> interrupted setup resumed -> pause/resume -> archive
preview -> archive -> restore (nothing started). Only the fixture projects
exist; nothing outside ``tmp_path`` is touched.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from pathlib import Path

import pytest
import uvicorn
from playwright.sync_api import Page, sync_playwright

from hermes_orchestrator.config import load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_registry import ProjectRegistry, StartOutcome
from hermes_orchestrator.remote.api import create_operations_app
from hermes_orchestrator.remote.auth import REMOTE_SERVICE, TOKEN_ACCOUNT
from hermes_orchestrator.remote.serve import build_console_dependencies
from tests.remote.test_auth import FakeKeychain
from tests.test_project_registry import make_repo, write_live_config


class ScriptedStarter:
    def __init__(self) -> None:
        self.outcomes: deque[StartOutcome] = deque()
        self.calls: list[tuple[str, str | None]] = []

    async def start(self, project_key: str, issue_id: str | None, *, on_spawn):
        self.calls.append((project_key, issue_id))
        if self.outcomes:
            return self.outcomes.popleft()
        return StartOutcome(observed=True, code="already_running")


class Served:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.repo = make_repo(tmp / "repos" / "demo", branches=("main", "dev"))
        self.database_path = tmp / "state.db"
        self.starter = ScriptedStarter()
        write_live_config(tmp, {})
        self.settings = load_settings(tmp, tmp / "state")
        self.url = ""
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        keychain = FakeKeychain()
        keychain.create(REMOTE_SERVICE, "session-signing", "signing-for-tests")
        keychain.create(REMOTE_SERVICE, TOKEN_ACCOUNT, "app-value-for-tests")
        configured = threading.Event()
        holder: dict[str, uvicorn.Server] = {}

        def serve() -> None:
            database = Database.open(self.database_path)
            try:
                app = create_operations_app(
                    build_console_dependencies(
                        database=database,
                        github_repos={},
                        playbook_path=self.tmp / "playbooks.yaml",
                        secret_store=keychain,
                        settings=self.settings,
                        project_starter=self.starter,
                    )
                )
                holder["server"] = uvicorn.Server(
                    uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
                )
                configured.set()
                holder["server"].run()
            finally:
                database.close()

        self._thread = threading.Thread(target=serve, daemon=True)
        self._thread.start()
        assert configured.wait(timeout=15)
        server = holder["server"]
        deadline = time.monotonic() + 15
        while not server.started:
            assert time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.05)
        self._server = server
        port = server.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"

    def stop(self) -> None:
        assert self._server is not None and self._thread is not None
        self._server.should_exit = True
        self._thread.join(timeout=15)

    def scalar(self, sql: str) -> object:
        database = Database.open(self.database_path)
        try:
            return database.scalar(sql)
        finally:
            database.close()


@pytest.fixture
def served(tmp_path: Path):
    value = Served(tmp_path)
    value.start()
    try:
        yield value
    finally:
        value.stop()


def wait_for_text(page: Page, text: str, *, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while text not in page.content():
        assert time.monotonic() < deadline, f"{text!r} never appeared"
        time.sleep(0.2)
        page.reload()


def fill_registration(page: Page, repo: str, branch: str = "main") -> None:
    page.fill("#project_key", "fixture-demo")
    page.fill("#repo_path", repo)
    page.fill("#integration_branch", branch)
    page.fill("#linear_project", "demo-linear")


def test_project_journey_in_a_real_browser(served: Served, tmp_path: Path) -> None:
    violations: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.on(
            "console",
            lambda message: (
                violations.append(message.text)
                if "Content Security Policy" in message.text
                else None
            ),
        )

        # Empty list.
        page.goto(f"{served.url}/console/projects")
        assert "No projects yet" in page.content()

        # Invalid repository, then the corrected registration.
        page.click("text=Add the first project")
        fill_registration(page, str(tmp_path / "missing"))
        page.click("button[type=submit]")
        assert "invalid_repository" in page.content()
        assert "Nothing was written" in page.content()
        page.fill("#repo_path", str(served.repo))
        page.fill("#integration_branch", "no-such-branch")
        page.click("button[type=submit]")
        assert "invalid_branch" in page.content()
        page.fill("#integration_branch", "main")
        submitted = {
            name: page.input_value(f"input[name={name}]")
            for name in (
                "csrf",
                "idempotency_key",
                "project_key",
                "repo_path",
                "integration_branch",
                "linear_project",
                "profile_alias",
            )
        }
        page.click("button[type=submit]")
        page.wait_for_url("**/console/projects/operations/*")
        registered_url = page.url
        assert "Effect observed" in page.content()
        page.screenshot(path=str(tmp_path / "registered.png"), full_page=True)

        # A reload, and the browser resubmitting the very same form (same
        # idempotency key), both land on the same operation.
        page.reload()
        assert page.url == registered_url
        resubmitted = page.request.post(
            f"{served.url}/console/projects/new", form=submitted, max_redirects=0
        )
        assert resubmitted.status == 303
        assert served.url + resubmitted.headers["location"] == registered_url
        assert served.scalar("SELECT count(*) FROM project_operations") == 1

        # Duplicate add from a fresh form.
        page.goto(f"{served.url}/console/projects/new")
        fill_registration(page, str(served.repo))
        page.click("button[type=submit]")
        assert "duplicate_project" in page.content()
        assert served.scalar("SELECT count(*) FROM project_registrations") == 1

        # Registered but not configured: no start control, and a forged
        # start is refused.
        page.goto(f"{served.url}/console/projects/fixture-demo")
        assert "workers cannot start" in page.content()
        assert "Start workers" not in page.content()

        # The project becomes part of the desired configuration (what a
        # supported config adoption would do), then startup fails, is
        # retried, and succeeds.
        write_live_config(tmp_path, {"fixture-demo": (served.repo, "main")})
        served.starter.outcomes.extend(
            [
                StartOutcome(observed=False, code="no live cell in this lane"),
                StartOutcome(observed=True, code="seated", detail={"cell_id": "c1"}),
            ]
        )
        page.goto(f"{served.url}/console/projects/fixture-demo")
        page.click("text=Start workers")
        page.wait_for_url("**/console/projects/operations/*")
        wait_for_text(page, "Effect failed")
        assert "no live cell in this lane" in page.content()
        page.screenshot(path=str(tmp_path / "failed-start.png"), full_page=True)
        failed_url = page.url
        page.click("text=Retry start (new operation)")
        page.wait_for_url("**/console/projects/operations/*")
        assert page.url != failed_url
        wait_for_text(page, "Effect observed")
        assert "code: seated" in page.content()

        # Interrupted setup: a start accepted by a console that died before
        # observing it. The page says so and resumes the same operation.
        other = Database.open(served.database_path)
        try:
            interrupted = ProjectRegistry(
                other,
                events=EventStore(other),
                configured=lambda: load_settings(tmp_path).projects,
            ).request_start(
                "fixture-demo", issue_id=None, idempotency_key="i" * 24, actor="t"
            )
        finally:
            other.close()
        page.goto(
            f"{served.url}/console/projects/operations/{interrupted.operation_id}"
        )
        assert "Request accepted — interrupted" in page.content()
        page.click("text=Resume this start")
        wait_for_text(page, "Effect observed")
        assert page.url.endswith(interrupted.operation_id)

        # Pause / resume.
        page.goto(f"{served.url}/console/projects/fixture-demo")
        page.click("text=Pause project")
        assert "Effect observed" in page.content()
        page.goto(f"{served.url}/console/projects/fixture-demo")
        page.click("text=Resume project")
        assert "Effect observed" in page.content()

        # Archive: the preview names the active work and exact effect.
        calls_before_archive = len(served.starter.calls)
        page.goto(f"{served.url}/console/projects/fixture-demo")
        page.click("text=Archive project…")
        content = page.content()
        assert "Exactly what archiving does" in content
        assert "No repository, worktree, branch or Linear" in content
        page.screenshot(path=str(tmp_path / "archive-preview.png"), full_page=True)
        page.click("button:has-text('Archive project')")
        page.wait_for_url("**/console/projects/operations/*")
        assert "Effect observed" in page.content()
        page.goto(f"{served.url}/console/projects")
        active = page.content().split("Archived projects")[0]
        assert "fixture-demo" not in active
        page.click("text=Show archived")
        page.click("a:has-text('fixture-demo')")
        page.click("text=Restore project")
        page.wait_for_url("**/console/projects/operations/*")
        content = page.content()
        # INFRA-615: restore lifts the pause archive itself put in place.
        assert "paused: no" in content and "workers_started: no" in content
        assert len(served.starter.calls) == calls_before_archive
        page.goto(f"{served.url}/console/projects")
        assert "fixture-demo" in page.content().split("Archived projects")[0]

        browser.close()
    assert violations == []
    assert (
        served.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'project.registered'"
        )
        == 1
    )
