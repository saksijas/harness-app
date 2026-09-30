"""INFRA-357: the complete live-dashboard journey in headless Chromium.

One real uvicorn server (a fixed loopback port, so a "daemon restart" keeps
the page's origin) serves the app the PRODUCTION ``build_console_dependencies``
builds over a real sqlite file and a real ``Settings`` -- exactly what
``serve-console`` composes. The browser is a local browser (the INFRA-356
no-login session) under the production CSP. The only substituted boundaries
are the Keychain store and the worker-start effect (``ScriptedStarter`` in
place of the ``start-lane`` subprocess); delivery evidence (worker, review,
PR, CI, activation) is written into the real owner tables by the schema-shaped
``tests/task_evidence_fixtures`` helpers, standing in for the daemon.

INFRA-560: the dashboard is now a client-rendered shell; project lifecycle
steps run through the HTML project console, and the inline delivery facts
come from the JSON reads (the "Evidence and actions" task page is asserted).

Journey: the service origin lands on the live dashboard -> link the
configured project -> start workers -> create a task, a subtask and a second
task, add a dependency, observe graph readiness -> edit -> delivery evidence
appears inline via the live refresh and on the task page -> profile view ->
pause, archive and restore with history retained. Then: reload, a daemon
restart (a new app over the same database on the same port), disconnect /
reconnect, an unsaved-edit conflict, keyboard navigation, a 390 px layout,
every theme, and ``prefers-reduced-motion``.

This proves the handlers and page in a browser. It is NOT the deployed
acceptance: the milestone exit requires the operator's cmux-browser cold
start on the live runtime (see docs/infra-357-candidate-notes.md).
"""

from __future__ import annotations

import socket
import threading
import time
from collections import deque
from pathlib import Path

import pytest
import uvicorn
from playwright.sync_api import Page, expect, sync_playwright

from hermes_orchestrator.config import load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_registry import StartOutcome
from hermes_orchestrator.project_work_graph import WorkGraphStore
from hermes_orchestrator.remote.api import RemoteDependencies, create_operations_app
from hermes_orchestrator.remote.auth import REMOTE_SERVICE, TOKEN_ACCOUNT
from hermes_orchestrator.remote.serve import build_console_dependencies
from tests import task_evidence_fixtures as fx
from tests.remote.test_auth import FakeKeychain
from tests.test_project_registry import make_repo, write_live_config

PROJECT = fx.PROJECT
DELIVERED_ISSUE = "FXD-1"

CSP_VIOLATION_LISTENER = """
window.__cspViolations = [];
document.addEventListener('securitypolicyviolation', (event) => {
    window.__cspViolations.push(event.violatedDirective + ' ' + event.blockedURI);
});
"""

NO_RUNNING_ANIMATIONS = (
    "() => window.__dagAnimating !== true && "
    "document.getAnimations().every((a) => a.playState !== 'running')"
)


def _wind_down(database: Database) -> None:
    """What the operator does before archiving: the seat retires, the
    worktree lease is reclaimed and the open pull request merges."""

    now = "2026-09-29T00:00:00+00:00"
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET state = 'retired' WHERE project_key = ?",
            (PROJECT,),
        )
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaimed' WHERE project_key = ?",
            (PROJECT,),
        )
        connection.execute(
            "INSERT INTO merge_settlements(settlement_id, project_key, issue_id, "
            "event_id, repository, branch, pr_number, base_sha, candidate_sha, "
            "thread_id, thread_generation, manifest_version, path, state, "
            "created_at, updated_at) VALUES ('s-454', ?, 'ENG-454', 'ev-454', "
            "'owner/demo', 'b', 454, 'a', 'b', 't', 1, 1, 'guarded', "
            "'settled', ?, ?)",
            (PROJECT, now, now),
        )


class ScriptedStarter:
    def __init__(self) -> None:
        self.outcomes: deque[StartOutcome] = deque()
        self.calls: list[tuple[str, str | None]] = []

    async def start(self, project_key: str, issue_id: str | None, *, on_spawn):
        self.calls.append((project_key, issue_id))
        if self.outcomes:
            return self.outcomes.popleft()
        return StartOutcome(observed=True, code="already_running")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class Served:
    """The console process. ``restart`` is a daemon restart: the old app
    and its per-process local session are gone; a new app is composed over
    the same database on the same origin."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.repo = make_repo(tmp / "repos" / PROJECT)
        write_live_config(tmp, {PROJECT: (self.repo, "main")})
        self.settings = load_settings(tmp, tmp / "state")
        self.database_path = tmp / "state.db"
        self.starter = ScriptedStarter()
        self.keychain = FakeKeychain()
        self.keychain.create(REMOTE_SERVICE, "session-signing", "signing-for-tests")
        self.keychain.create(REMOTE_SERVICE, TOKEN_ACCOUNT, "app-value-for-tests")
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.generation = 0
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    def dependencies(self, database: Database) -> RemoteDependencies:
        """The production composition ``serve-console`` builds; a subclass
        may substitute one more test boundary (never a read model)."""

        return build_console_dependencies(
            database=database,
            github_repos={PROJECT: fx.REPO},
            playbook_path=self.tmp / "playbooks.yaml",
            secret_store=self.keychain,
            settings=self.settings,
            project_starter=self.starter,
        )

    def start(self) -> None:
        configured = threading.Event()
        holder: dict[str, uvicorn.Server] = {}

        def serve() -> None:
            database = Database.open(self.database_path)
            try:
                app = create_operations_app(self.dependencies(database))
                holder["server"] = uvicorn.Server(
                    uvicorn.Config(
                        app, host="127.0.0.1", port=self.port, log_level="warning"
                    )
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
        self.generation += 1

    def stop(self) -> None:
        assert self._server is not None and self._thread is not None
        self._server.should_exit = True
        self._thread.join(timeout=15)
        self._server = None

    def restart(self) -> None:
        self.stop()
        self.start()

    def write(self, action) -> None:
        """Write through the real owners from outside the console (what
        the daemon, a worker or another operator does)."""

        database = Database.open(self.database_path)
        try:
            action(database)
        finally:
            database.close()

    def seed_jobs(self, *, configured: tuple[str, ...], rows: tuple[str, ...]) -> None:
        """Write ``config/jobs.yaml`` naming ``configured`` and one
        ``background_jobs`` row per name in ``rows``, as the daemon would."""

        (self.tmp / "config" / "jobs.yaml").write_text(
            "jobs:\n"
            + "".join(
                f"  - name: {name}\n    command: [/bin/true]\n"
                "    interval_seconds: 900\n    timeout_seconds: 60\n"
                for name in configured
            )
        )
        database = Database.open(self.database_path)
        try:
            with database.transaction() as connection:
                for name in rows:
                    connection.execute(
                        "INSERT INTO background_jobs "
                        "(name, kind, schedule, run_count, updated_at) "
                        "VALUES (?, 'scheduled', 'every:900s', 0, "
                        "'2026-09-25T00:00:00+00:00')",
                        (name,),
                    )
        finally:
            database.close()

    def scalar(self, sql: str, *params: object) -> object:
        database = Database.open(self.database_path)
        try:
            return database.scalar(sql, params)
        finally:
            database.close()


@pytest.fixture
def served(tmp_path: Path):
    value = Served(tmp_path)
    value.start()
    try:
        yield value
    finally:
        if value._server is not None:
            value.stop()


# INFRA-560: the page renders the graph client-side. A task is a
# ``.graph-node``; expanding one moves its inspector into
# ``#task-expanded-content``, whose "Scope & acceptance" section holds the
# editor.
_TITLE_NODE = """
(t) => [...document.querySelectorAll('#page .graph-node')].find((node) => {
  const label = node.querySelector('.node-copy > span, .editable-line');
  return label && label.textContent === t;
})
"""


def _toggle(page: Page, node_id: str):
    return page.locator(f'#page .node-toggle[data-task="{node_id}"]')


def _by_id(page: Page, node_id: str):
    """Expand the task and open its plan section; return the inspector."""

    toggle = _toggle(page, node_id)
    if toggle.get_attribute("aria-expanded") != "true":
        toggle.click()
    region = page.locator("#task-expanded-content")
    expect(region).to_be_visible()
    plan = region.locator("details[data-section=plan]")
    if plan.get_attribute("open") is None:
        plan.locator("summary").click()
    expect(region.locator(".task-plan")).to_be_visible()
    return region


def _wait_for_title(page: Page, title: str) -> None:
    page.wait_for_function(f"(t) => !!({_TITLE_NODE.strip()})(t)", arg=title,
                           timeout=10000)


def _create_task(page: Page, holder, title: str) -> None:
    box = holder.locator(".task-create textarea")
    box.fill(title)
    box.press("Enter")
    _wait_for_title(page, title)


def _node_id(served: Served, title: str) -> str:
    value = served.scalar("SELECT node_id FROM work_nodes WHERE title = ?", title)
    assert isinstance(value, str), title
    return value


def _refresh(page: Page) -> None:
    page.evaluate(
        "() => fetch('/dashboard/snapshot.json').then((r) => r.json())"
        ".then((s) => window.hermesDashboard.applySnapshot(s))"
    )


def test_live_dashboard_journey(served: Served, tmp_path: Path) -> None:
    page_errors: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        context.add_init_script(CSP_VIOLATION_LISTENER)
        page = context.new_page()
        page.on("pageerror", lambda error: page_errors.append(str(error)))

        # -- the pane harness opens beside the coordinator ------------------
        # The cmux console surface points at the service origin
        # (orchestrator_workspace.default_console_url); it lands on the
        # live dashboard; the retired design mockup route is gone.
        page.goto(f"{served.url}/")
        page.wait_for_url(f"{served.url}/dashboard")
        content = page.content()
        assert "Design mockup" not in content
        assert "data-mockup" not in content
        assert 'id="dashboard-snapshot"' not in content
        expect(page.locator(f'#projectNav [data-project="{PROJECT}"]')).to_be_visible()
        expect(page.locator("#crumb")).to_have_text(PROJECT)
        expect(page.get_by_role("navigation", name="Projects")).to_be_visible()
        assert page.request.get(f"{served.url}/dashboard/mockup").status == 404

        # -- register / link the configured project -------------------------
        page.goto(f"{served.url}/console/projects/{PROJECT}")
        page.click("text=Connect this configured project")
        assert page.input_value("#repo_path") == str(served.repo)
        page.click("button[type=submit]")
        page.wait_for_url("**/console/projects/operations/*")
        assert "Effect observed" in page.content()

        # -- start workers (faked starter) ----------------------------------
        served.starter.outcomes.append(
            StartOutcome(observed=True, code="seated", detail={"cell_id": "c1"})
        )
        page.goto(f"{served.url}/console/projects/{PROJECT}")
        page.click("text=Start workers")
        page.wait_for_url("**/console/projects/operations/*")
        deadline = time.monotonic() + 10
        while "Effect observed" not in page.content():
            assert time.monotonic() < deadline, "start never observed"
            time.sleep(0.2)
            page.reload()
        assert "code: seated" in page.content()
        assert served.starter.calls == [(PROJECT, None)]

        # -- create task, subtask and a dependent task ------------------------
        page.goto(f"{served.url}/dashboard")
        creator = page.locator("#taskCreate")
        page.locator('.work-toolbar [data-action="add-task"]').click()
        _create_task(page, creator, "Build parser")
        page.locator('.work-toolbar [data-action="add-task"]').click()
        _create_task(page, creator, "Ship parser")
        build_id = _node_id(served, "Build parser")
        ship_id = _node_id(served, "Ship parser")
        build = _by_id(page, build_id)
        build.get_by_role("button", name="Add subtask").click()
        _create_task(page, build, "Parser tests")
        child_id = _node_id(served, "Parser tests")
        assert (
            served.scalar(
                "SELECT to_node FROM work_edges "
                "WHERE from_node = ? AND kind = 'parent'",
                child_id,
            )
            == build_id
        )

        ship = _by_id(page, ship_id)
        ship.locator(".task-deps__add").select_option(build_id)
        page.wait_for_function(
            "(id) => { const a = document.querySelector("
            "'#page .graph-node[data-task-id=\"' + id + '\"]'); "
            "return a && a.dataset.state === 'blocked'; }",
            arg=ship_id,
            timeout=10000,
        )
        assert (
            served.scalar(
                "SELECT count(*) FROM work_edges WHERE from_node = ? "
                "AND to_node = ? AND kind = 'prerequisite'",
                build_id,
                ship_id,
            )
            == 1
        )
        # Graph readiness: the dependent task is blocked on its unmet
        # prerequisite, the connector is drawn, and the prerequisite is not.
        edge = f'#page .graph-edge[data-from="{build_id}"][data-to="{ship_id}"]'
        expect(page.locator(edge)).to_have_count(1)
        build_node = page.locator(f'#page .graph-node[data-task-id="{build_id}"]')
        assert build_node.get_attribute("data-state") != "blocked"

        # -- edit ------------------------------------------------------------
        build = _by_id(page, build_id)
        title = build.locator('[data-field="title"]')
        title.fill("Build the parser")
        title.press("Enter")
        expect(build.locator(".task-field--title .task-field__status")).to_have_text(
            "Saved"
        )
        assert (
            served.scalar("SELECT title FROM work_nodes WHERE node_id = ?", build_id)
            == "Build the parser"
        )
        # The page defers a live re-render while a field has focus (a draft
        # being typed survives it); leaving the field lets it land.
        title.blur()

        # -- delivery evidence arrives (the daemon writes the owners) --------
        def deliver(database: Database) -> None:
            fx.package(database)
            fx.cell(database)
            fx.full_trace(database, DELIVERED_ISSUE)

        served.write(deliver)
        delivered_id = f"issue:{DELIVERED_ISSUE}"
        page.wait_for_selector(
            f'#page .graph-node[data-task-id="{delivered_id}"]', timeout=10000
        )
        _toggle(page, delivered_id).click()
        region = page.locator("#task-expanded-content")
        region.locator("details[data-section=delivery] summary").click()
        # The inline delivery facts come from the JSON reads; the evidence
        # link carries the task's real issue id, and the task page shows
        # the owners' records.
        link = region.get_by_role("link", name="Evidence and actions")
        assert link.get_attribute("href") == (
            f"/dashboard/tasks/{PROJECT}/{DELIVERED_ISSUE}"
        )
        link.click()
        page.wait_for_url(f"**/dashboard/tasks/{PROJECT}/{DELIVERED_ISSUE}")
        task_page = page.content()
        assert "Pull request #455 published" in task_page
        assert "Activation intent verified" in task_page
        page.get_by_role("link", name=f"Dashboard: {PROJECT}").click()
        page.wait_for_url(f"**/dashboard#project-{PROJECT}")

        # -- jobs (INFRA-560 slice D) ----------------------------------------
        # The Workers page's Jobs block reads GET /dashboard/api/jobs over
        # the daemon's background_jobs rows; a row config/jobs.yaml no
        # longer names is marked, never hidden.
        served.seed_jobs(configured=("census",), rows=("census", "retired-job"))
        page.click(".more-menu summary[aria-label='Project actions']")
        page.click('.more-menu [data-view="workers"]')
        page.wait_for_selector('[data-block="jobs"] [data-job="census"]')
        census = page.locator('[data-job="census"]')
        expect(census).not_to_have_attribute("data-unconfigured", "true")
        retired = page.locator('[data-job="retired-job"]')
        expect(retired).to_have_attribute("data-unconfigured", "true")
        expect(retired).to_contain_text("No longer configured")
        page.click('button[data-view="work"]')

        # -- profile view ----------------------------------------------------
        page.click('.sidebar-foot [data-view="settings"]')
        page.get_by_role("link", name="Change the development profile").click()
        page.wait_for_url("**/console/profiles")
        assert "Instance development profile" in page.content()
        page.goto(f"{served.url}/dashboard")

        # -- pause, archive, restore; history retained -----------------------
        page.goto(f"{served.url}/console/projects/{PROJECT}")
        page.click("text=Pause project")
        assert "Effect observed" in page.content()
        page.goto(f"{served.url}/console/projects/{PROJECT}")
        page.click("text=Archive project…")
        # INFRA-615: the live seat, open pull request and unreclaimed lease
        # refuse archive; the confirm button is disabled and names them.
        expect(page.locator("button:has-text('Archive project')")).to_be_disabled()
        preview = page.content()
        assert fx.CELL in preview and "#454" in preview
        served.write(_wind_down)
        page.goto(f"{served.url}/console/projects/{PROJECT}")
        page.click("text=Archive project…")
        page.click("button:has-text('Archive project')")
        page.wait_for_url("**/console/projects/operations/*")
        assert "Effect observed" in page.content()
        page.goto(f"{served.url}/console/projects?archived=1")
        page.click(f"a:has-text('{PROJECT}')")
        page.click("text=Restore project")
        page.wait_for_url("**/console/projects/operations/*")
        assert "workers_started: no" in page.content()
        page.goto(f"{served.url}/console/projects/{PROJECT}")
        history = page.content()
        for kind in ("register", "start_workers", "pause", "archive", "restore"):
            assert f">{kind}</a>" in history, kind
        # Nothing the project owned was deleted: tasks and evidence remain.
        page.goto(f"{served.url}/dashboard")
        for name in ("Build the parser", "Ship parser", "Parser tests"):
            _wait_for_title(page, name)
        assert (
            served.scalar("SELECT count(*) FROM work_nodes WHERE node_id = ?", ship_id)
            == 1
        )

        # -- reload ----------------------------------------------------------
        page.reload()
        build = _by_id(page, build_id)
        expect(build.locator('[data-field="title"]')).to_have_value("Build the parser")

        # -- daemon restart: new app, same database, same origin -------------
        served.restart()
        assert served.generation == 2
        _refresh(page)  # the open page keeps working against the new process
        acceptance = build.locator('[data-field="acceptance"]')
        acceptance.fill("Parses every fixture")
        acceptance.press("Enter")
        # The old process's CSRF token lapsed with its local session; the
        # editor fetches a fresh one and the save lands.
        expect(
            build.locator(".task-field--acceptance .task-field__status")
        ).to_have_text("Saved", timeout=10000)
        assert (
            served.scalar(
                "SELECT acceptance FROM work_nodes WHERE node_id = ?", build_id
            )
            == "Parses every fixture"
        )

        # -- disconnect / reconnect ------------------------------------------
        context.set_offline(True)
        milestone = build.locator('[data-field="milestone"]')
        milestone.fill("M1")
        milestone.blur()
        expect(
            build.locator(".task-field--milestone .task-field__status")
        ).to_contain_text("Not saved")
        expect(page.locator("#liveStatus")).to_contain_text("Offline", timeout=10000)
        assert (
            served.scalar(
                "SELECT milestone FROM work_nodes WHERE node_id = ?", build_id
            )
            is None
        )
        context.set_offline(False)
        page.evaluate("() => window.dispatchEvent(new Event('online'))")
        expect(
            build.locator(".task-field--milestone .task-field__status")
        ).to_have_text("Saved", timeout=10000)
        expect(page.locator("#liveStatus")).not_to_contain_text(
            "Offline", timeout=10000
        )

        # -- an unsaved edit meets a competing edit --------------------------
        title = build.locator('[data-field="title"]')
        title.fill("Build the parser (mine)")

        def competing(database: Database) -> None:
            revision = int(
                database.scalar(
                    "SELECT plan_revision FROM work_nodes WHERE node_id = ?",
                    (build_id,),
                )
            )
            with database.transaction() as connection:
                WorkGraphStore(database, events=EventStore(database)).update_plan_in(
                    connection,
                    node_id=build_id,
                    expected_revision=revision,
                    fields={"title": "Build the parser (theirs)"},
                )

        served.write(competing)
        _refresh(page)
        expect(title).to_have_value("Build the parser (mine)")  # draft kept
        title.press("Enter")
        status = build.locator(".task-field--title .task-field__status")
        expect(status).to_contain_text("Changed elsewhere")
        status.get_by_role("button", name="Keep mine").click()
        expect(status).to_have_text("Saved")
        assert (
            served.scalar("SELECT title FROM work_nodes WHERE node_id = ?", build_id)
            == "Build the parser (mine)"
        )

        # -- keyboard navigation ---------------------------------------------
        page.reload()
        ship_toggle = _toggle(page, ship_id)
        ship_toggle.focus()
        page.keyboard.press("Enter")
        expect(ship_toggle).to_have_attribute("aria-expanded", "true")
        expect(ship_toggle).to_be_focused()
        page.keyboard.press("Space")
        expect(ship_toggle).to_have_attribute("aria-expanded", "false")
        page.locator("#search").focus()
        page.keyboard.type("no-such-task")
        expect(page.locator("#page .graph-node")).to_have_count(0)
        expect(page.locator("#page")).to_contain_text("No tasks match the search.")
        for _ in "no-such-task":
            page.keyboard.press("Backspace")
        expect(_toggle(page, ship_id)).to_be_visible()

        # -- every theme ------------------------------------------------------
        dark = "() => document.documentElement.classList.contains('dark')"
        page.select_option("#themePreference", "dark")
        assert page.evaluate(dark) is True
        page.select_option("#themePreference", "light")
        assert page.evaluate(dark) is False
        page.select_option("#themePreference", "system")
        for scheme, expected in (("dark", "true"), ("light", "false")):
            page.emulate_media(color_scheme=scheme)
            page.wait_for_function(f"() => ({dark})() === {expected}")

        # -- 390 px layout ---------------------------------------------------
        page.set_viewport_size({"width": 390, "height": 844})
        page.reload()
        page.wait_for_function(NO_RUNNING_ANIMATIONS)
        assert page.evaluate("() => document.documentElement.scrollWidth") <= 390
        # A phone reaches every project through the Projects view.
        expect(page.locator('.sidebar-foot [data-view="projects"]')).to_be_visible()
        _by_id(page, ship_id)
        page.wait_for_function(NO_RUNNING_ANIMATIONS)
        assert page.evaluate("() => document.documentElement.scrollWidth") <= 390
        page.screenshot(path=str(tmp_path / "dashboard-390.png"), full_page=True)

        assert page.evaluate("() => window.__cspViolations") == []
        context.close()

        # -- prefers-reduced-motion -----------------------------------------
        reduced = browser.new_context(
            viewport={"width": 1280, "height": 900}, reduced_motion="reduce"
        )
        motion_page = reduced.new_page()
        motion_page.goto(f"{served.url}/dashboard")
        _toggle(motion_page, build_id).click()
        expect(motion_page.locator("#task-expanded-content")).to_be_visible()
        assert motion_page.evaluate(NO_RUNNING_ANIMATIONS) is True
        assert motion_page.evaluate("() => document.getAnimations().length") == 0
        reduced.close()
        browser.close()
    assert page_errors == []
