"""Real-browser rendering tests under the production CSP (INFRA-176 rework).

Correction packet 3 mandates verifying the actual rendered layout in a
browser, so this module — alone in the remote suite — starts uvicorn on an
ephemeral loopback port and drives headless Chromium against it. The
loopback-only boundary is preserved, everything here is test-only, and no
flow in this module touches the sqlite database, so the same-thread ASGI
harness rules stay intact for every other test module.
"""

import json
import threading
import time

import httpx
import pytest
import uvicorn
from playwright.sync_api import sync_playwright

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.remote.api import (
    RemoteDependencies,
    create_operations_app,
)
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
from tests.remote.dashboard_fixtures import (
    DASHBOARD_FIXTURES,
    DASHBOARD_TASK_STATES,
    expected_display_state,
)
from tests.remote.test_auth import FakeKeychain
from tests.remote.test_console import (
    CANONICAL_PR_URL,
    MARKER_PR_URL,
    FakeExecutor,
    FakeStatus,
    FakeTargets,
    two_project_summary,
)

APP_TOKEN = "application-value-for-browser-tests"
VIEWPORTS = ((390, 844), (430, 932))
CSP_VALUE = "default-src 'self'; frame-ancestors 'none'; form-action 'self'"

TOUCH_TARGET_SIZES = """
() => Array.from(
    document.querySelectorAll('nav a, button, input:not([type="hidden"])')
).map((element) => {
    const box = element.getBoundingClientRect();
    return [element.tagName, box.width, box.height];
})
"""

CSP_VIOLATION_LISTENER = """
window.__cspViolations = [];
document.addEventListener('securitypolicyviolation', (event) => {
    window.__cspViolations.push(
        event.violatedDirective + ' ' + event.blockedURI
    );
});
"""


@pytest.fixture(scope="module")
def server_url(tmp_path_factory: pytest.TempPathFactory):
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    keychain.create(REMOTE_SERVICE, TOKEN_ACCOUNT, APP_TOKEN)
    database_path = tmp_path_factory.mktemp("browser") / "state.db"
    holder: dict[str, uvicorn.Server] = {}
    configured = threading.Event()

    def serve() -> None:
        # The sqlite connection is single-thread (check_same_thread), and
        # the confirm flow now writes from the serving thread — so the
        # database is opened, used, and closed entirely inside it.
        database = Database.open(database_path)
        try:
            # Two projects with reviews in DIFFERENT configured repositories,
            # so the rendered pages must bind each link to its own project.
            status = FakeStatus()
            status.summary_value = two_project_summary()
            dependencies = RemoteDependencies(
                sessions=SessionService(keychain=keychain),
                csrf=CsrfService(keychain=keychain),
                policy=RemotePolicy(),
                status=status,
                confirmations=ConfirmationService(
                    database=database,
                    events=EventStore(database),
                    policy=RemotePolicy(),
                    targets=FakeTargets(),
                    executor=FakeExecutor(),
                ),
                credentials=RemoteCredentialService(keychain=keychain),
                login_limiter=LoginRateLimiter(),
            )
            config = uvicorn.Config(
                create_operations_app(dependencies),
                host="127.0.0.1",
                port=0,
                log_level="warning",
            )
            holder["server"] = uvicorn.Server(config)
            configured.set()
            holder["server"].run()
        finally:
            database.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    assert configured.wait(timeout=15), "server thread never configured"
    server = holder["server"]
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("uvicorn did not start inside the deadline")
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=15)


def browser_login(page, server_url: str) -> None:
    response = page.goto(f"{server_url}/login")
    assert response is not None and response.ok
    page.fill("#passcode", APP_TOKEN)
    page.click("button[type=submit]")
    page.wait_for_url(f"{server_url}/dashboard")
    page.goto(f"{server_url}/console")


def assert_rendered_cleanly(page, origin: str, width: int) -> None:
    """The page must be styled, single-column, touchable, and inline-free."""

    assert page.evaluate("() => window.__cspViolations") == []
    assert page.evaluate("() => document.styleSheets.length") == 1
    assert page.eval_on_selector(
        "button", "(element) => getComputedStyle(element).minHeight"
    ) == "44px"
    assert page.evaluate("() => document.documentElement.scrollWidth") <= width
    assert page.evaluate("() => document.body.scrollWidth") <= width
    for tag, box_width, box_height in page.evaluate(TOUCH_TARGET_SIZES):
        assert box_width >= 44, (tag, box_width)
        assert box_height >= 44, (tag, box_height)
    content = page.content()
    assert "<style" not in content
    assert " style=" not in content
    assert "<script" not in content


@pytest.mark.parametrize(("width", "height"), VIEWPORTS)
def test_console_renders_cleanly_at_phone_viewports(
    server_url: str, width: int, height: int
) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            context = browser.new_context(
                viewport={"width": width, "height": height}
            )
            page = context.new_page()
            page.add_init_script(CSP_VIOLATION_LISTENER)
            console_errors: list[str] = []
            failed_requests: list[str] = []
            request_urls: list[str] = []
            page.on(
                "console",
                lambda message: console_errors.append(message.text)
                if message.type == "error"
                else None,
            )
            page.on(
                "requestfailed",
                lambda request: failed_requests.append(request.url),
            )
            page.on("request", lambda request: request_urls.append(request.url))

            stylesheet = f"{server_url}/static/console.css"
            login = page.goto(f"{server_url}/login")
            assert login is not None and login.ok
            assert_rendered_cleanly(page, server_url, width)

            page.fill("#passcode", APP_TOKEN)
            page.click("button[type=submit]")
            page.wait_for_url(f"{server_url}/dashboard")
            # INFRA-560: /dashboard now reads its JSON endpoints, which this
            # fake-status harness does not serve (their "Unavailable" states
            # are covered below); only the /console render is audited here.
            page.wait_for_load_state("networkidle")
            console_errors.clear()
            failed_requests.clear()
            request_urls.clear()
            page.goto(f"{server_url}/console")
            # An authenticated render, not the static unauthorized page: the
            # hardened cookie survived the loopback origin.
            page.wait_for_selector("nav")
            assert "Pause project" in page.content()
            assert_rendered_cleanly(page, server_url, width)

            assert stylesheet in request_urls
            assert failed_requests == []
            assert console_errors == []
            # Only same-origin assets: no third-party requests, no remote
            # fonts, nothing outside the loopback origin.
            for url in request_urls:
                assert url.startswith(server_url), url
        finally:
            browser.close()


def test_login_field_masks_the_token_and_still_authenticates(
    server_url: str,
) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            context = browser.new_context(viewport={"width": 390, "height": 844})
            page = context.new_page()
            console_messages: list[str] = []
            request_urls: list[str] = []
            page.on("console", lambda message: console_messages.append(message.text))
            page.on("request", lambda request: request_urls.append(request.url))

            response = page.goto(f"{server_url}/login")
            assert response is not None and response.ok
            assert (
                page.eval_on_selector("#passcode", "(el) => el.type") == "password"
            )
            assert (
                page.eval_on_selector("#passcode", "(el) => el.autocomplete")
                == "current-password"
            )
            page.fill("#passcode", APP_TOKEN)
            # The typed token exists only as the control's value; it never
            # reaches the serialized document, a URL, or the console.
            assert APP_TOKEN not in page.content()
            assert (
                page.eval_on_selector("#passcode", "(el) => el.value") == APP_TOKEN
            )
            page.click("button[type=submit]")
            page.wait_for_url(f"{server_url}/dashboard")
            page.goto(f"{server_url}/console")
            page.wait_for_selector("nav")
            assert APP_TOKEN not in page.content()
            for url in request_urls:
                assert APP_TOKEN not in url, url
            for message in console_messages:
                assert APP_TOKEN not in message, message
        finally:
            browser.close()


RESOLVED_ANCHOR_HREFS = """
() => Array.from(document.querySelectorAll('a')).map((el) => el.href)
"""


def test_review_links_resolve_to_each_projects_configured_pull_request(
    server_url: str,
) -> None:
    """The only off-origin destinations the console offers are the exact
    configured GitHub pull request URLs, each bound to its own project: the
    dashboard carries both projects' links, each project page only its own —
    asserted on the anchors' resolved ``href`` properties without ever
    navigating off the loopback origin."""

    expectations = (
        ("/console", [CANONICAL_PR_URL, MARKER_PR_URL]),
        ("/projects/demo", [CANONICAL_PR_URL]),
        ("/projects/orbit", [MARKER_PR_URL]),
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            context = browser.new_context(viewport={"width": 390, "height": 844})
            page = context.new_page()
            request_urls: list[str] = []
            page.on("request", lambda request: request_urls.append(request.url))
            browser_login(page, server_url)
            for path, expected in expectations:
                response = page.goto(f"{server_url}{path}")
                assert response is not None and response.ok
                hrefs = page.evaluate(RESOLVED_ANCHOR_HREFS)
                external = [
                    href for href in hrefs if not href.startswith(server_url)
                ]
                assert sorted(external) == sorted(expected), (path, external)
            # The links are inspected, never followed: every request stays
            # on the loopback origin.
            for url in request_urls:
                assert url.startswith(server_url), url
        finally:
            browser.close()


STICKY_BOX = """
() => {
    const box = document
        .querySelector('form.confirm-controls')
        .getBoundingClientRect();
    return [box.top, box.bottom, box.height];
}
"""

INSERT_FILLER = """
() => {
    const filler = document.createElement('div');
    filler.style.height = '3000px';
    const form = document.querySelector('form.confirm-controls');
    form.parentNode.insertBefore(filler, form);
}
"""


@pytest.mark.parametrize(("width", "height"), VIEWPORTS)
def test_confirmation_controls_stay_visible_while_scrolling(
    server_url: str, width: int, height: int
) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            context = browser.new_context(
                viewport={"width": width, "height": height}
            )
            page = context.new_page()
            browser_login(page, server_url)
            page.click('a[href="/console/actions/pause"]')
            page.wait_for_selector("#target")
            page.fill("#target", "demo")
            page.click("button[type=submit]")
            page.wait_for_selector("form.confirm-controls")
            assert "PAUSE DEMO" in page.content()
            assert (
                page.eval_on_selector(
                    "form.confirm-controls",
                    "(el) => getComputedStyle(el).position",
                )
                == "sticky"
            )
            # Force real overflow ahead of the controls (a CSSOM height
            # assignment — no style attribute enters the markup, so the CSP
            # posture under test is unchanged), then check the sticky form
            # keeps its whole box inside the viewport at both extremes.
            page.evaluate(INSERT_FILLER)
            assert (
                page.evaluate("() => document.documentElement.scrollHeight")
                > height
            )
            for scroll in (
                "() => window.scrollTo(0, 0)",
                "() => window.scrollTo(0, document.documentElement.scrollHeight)",
            ):
                page.evaluate(scroll)
                top, bottom, box_height = page.evaluate(STICKY_BOX)
                assert box_height > 0
                assert top >= 0, (scroll, top, bottom)
                assert bottom <= height, (scroll, top, bottom)
        finally:
            browser.close()


# --- INFRA-560 dashboard: the north-star page in a real browser ------------
#
# The page is a thin shell; console.js renders every view client-side.
# These run against the real ``/dashboard`` page with its
# ``/dashboard/snapshot.json`` poll answered by one test-only sample
# snapshot (tests/remote/dashboard_fixtures.py; INFRA-560 retired the
# ``/dashboard/mockup`` route), and every other JSON read answered 503, so
# each fixture's graph is deterministic. The live page, its editor and its
# JSON reads are driven in test_task_editor_browser.py and
# test_dashboard_journey_browser.py.


def _launch_chromium_or_skip(playwright):
    """Launch headless Chromium, or skip cleanly (never error) when no
    browser binary is installed in this environment."""

    try:
        return playwright.chromium.launch()
    except Exception as error:  # pragma: no cover - depends on the host
        pytest.skip(f"headless Chromium is not available: {error}")


def _open_fixture(browser, server_url: str, fixture: str, **context_options):
    """A fresh context on ``/dashboard`` whose snapshot poll serves the
    ``fixture`` sample (every other JSON read answers 503 ``not_in_fixture``,
    which the page renders as that fact's "Unavailable"), with CSP
    violations, page errors and console errors recorded. Chromium's own
    "Failed to load resource" log for those 503s is a network note, not a
    script error, and is not recorded."""

    options = {"viewport": {"width": 1440, "height": 900}}
    options.update(context_options)
    context = browser.new_context(**options)
    page = context.new_page()
    page.add_init_script(CSP_VIOLATION_LISTENER)
    problems: list[str] = []
    page.on("pageerror", lambda error: problems.append(f"pageerror {error}"))
    page.on(
        "console",
        lambda message: problems.append(f"console {message.text}")
        if message.type == "error"
        and not message.text.startswith("Failed to load resource")
        else None,
    )
    body = json.dumps(DASHBOARD_FIXTURES[fixture]())
    page.route(
        "**/dashboard/snapshot.json*",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body=body
        ),
    )
    for pattern in ("**/dashboard/api/**", "**/api/**"):
        page.route(
            pattern,
            lambda route: route.fulfill(
                status=503,
                content_type="application/json",
                body='{"code": "not_in_fixture"}',
            ),
        )
    response = page.goto(f"{server_url}/dashboard")
    assert response is not None and response.ok
    page.wait_for_selector("#page .graph-node, #page .empty")
    return context, page, problems


# ``window.__dagAnimating`` (set by console.js) is the settle signal for the
# vendored anime.js tween: anime animates a plain object, never a DOM
# element, so it never shows up in ``document.getAnimations()``.
NO_RUNNING_ANIMATIONS_SCRIPT = (
    "() => window.__dagAnimating !== true && "
    "document.getAnimations().every((a) => a.playState !== 'running')"
)

RENDERED_GRAPH_SCRIPT = """
() => ({
  nodes: Object.fromEntries(
    Array.from(document.querySelectorAll('#page .graph-node'))
      .map((n) => [n.dataset.taskId, n.dataset.state])
  ),
  edges: Array.from(document.querySelectorAll('#page .graph-edge'))
    .map((p) => p.dataset.from + '>' + p.dataset.to),
  scrollWidth: document.documentElement.scrollWidth,
  csp: window.__cspViolations,
})
"""

EDGE_GEOMETRY_SCRIPT = """
(edge) => {
  const svg = document.querySelector('#page .graph-connections');
  const path = svg.querySelector(
    '.graph-edge[data-from="' + CSS.escape(edge.from) + '"]' +
    '[data-to="' + CSS.escape(edge.to) + '"]'
  );
  const ctm = path.getScreenCTM();
  const start = path.getPointAtLength(0).matrixTransform(ctm);
  const end = path.getPointAtLength(path.getTotalLength()).matrixTransform(ctm);
  const world = document.querySelector('#page .graph-world');
  const scale = world.getBoundingClientRect().width / Number(world.dataset.width);
  const box = (id) => document
    .querySelector('#page .graph-node[data-task-id="' + CSS.escape(id) + '"]')
    .getBoundingClientRect();
  const f = box(edge.from);
  const t = box(edge.to);
  const narrow = world.dataset.narrow === 'true';
  return {
    start: [start.x, start.y],
    end: [end.x, end.y],
    from: narrow ? [f.left + f.width / 2, f.bottom] : [f.right, f.top + 34 * scale],
    to: narrow ? [t.left + t.width / 2, t.top] : [t.left, t.top + 34 * scale],
  };
}
"""

BRANCHING_EDGES = (
    {"from": "task-a", "to": "task-b"},
    {"from": "task-a", "to": "task-c"},
    {"from": "task-b", "to": "task-d"},
    {"from": "task-c", "to": "task-d"},
)


def _assert_edges_aligned(page, edges) -> None:
    for edge in edges:
        geometry = page.evaluate(EDGE_GEOMETRY_SCRIPT, edge)
        for axis in (0, 1):
            assert abs(geometry["start"][axis] - geometry["from"][axis]) <= 2, (
                edge,
                geometry,
            )
            assert abs(geometry["end"][axis] - geometry["to"][axis]) <= 2, (
                edge,
                geometry,
            )


def _expand(page, task_id: str) -> None:
    page.click(f'#page .node-toggle[data-task="{task_id}"]')
    page.wait_for_selector("#task-expanded-content")
    page.wait_for_function(NO_RUNNING_ANIMATIONS_SCRIPT)


def _region_text(page) -> str:
    """The expanded task's text with every collapsed section opened."""

    closed = "#task-expanded-content details:not([open]) > summary"
    while page.locator(closed).count():
        page.locator(closed).first.click()
    page.wait_for_function(NO_RUNNING_ANIMATIONS_SCRIPT)
    return " ".join(page.locator("#task-expanded-content").inner_text().split())


def _open_project(page, key: str) -> None:
    """Switch project the way a viewer can at this width: the sidebar list,
    or (on a phone, where the mockup hides it) the Projects view."""

    button = page.locator(f'#projectNav [data-project="{key}"]')
    if button.is_visible():
        button.click()
        return
    page.click('.sidebar-foot [data-view="projects"]')
    page.click(f'#page .project-row [data-project="{key}"]')


@pytest.mark.parametrize("width", (390, 1440))
def test_every_fixture_renders_its_tasks_states_and_edges(
    server_url: str, width: int
) -> None:
    """Every design fixture, every project: each task renders as a graph
    node carrying the server's display state, each edge as a connector,
    with no horizontal scroll, no CSP violation and no script error."""

    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            for fixture_name, build in DASHBOARD_FIXTURES.items():
                context, page, problems = _open_fixture(
                    browser,
                    server_url,
                    fixture_name,
                    viewport={"width": width, "height": 900},
                )
                snapshot = build()
                if not snapshot["projects"]:
                    assert page.locator("#page .graph-node").count() == 0
                for project in snapshot["projects"]:
                    if len(snapshot["projects"]) > 1:
                        _open_project(page, project["project_key"])
                    if len(project["tasks"]) > 40:
                        # At scale the graph opens on its frontier
                        # (INFRA-565, test_dashboard_scale_browser.py);
                        # "Show all" is the whole graph this test checks.
                        show_all = page.locator('#page [data-action="graph-all"]')
                        if show_all.count():
                            show_all.click()
                    # INFRA-609: a cancelled task is never a graph node or
                    # edge; it is listed in the Cancelled section instead.
                    cancelled = {
                        t["task_id"]
                        for t in project["tasks"]
                        if t["state"] == "cancelled"
                    }
                    live = [
                        t for t in project["tasks"] if t["task_id"] not in cancelled
                    ]
                    if live:
                        first_id = live[0]["task_id"]
                        page.wait_for_selector(
                            f'#page .graph-node[data-task-id="{first_id}"]'
                        )
                    rendered = page.evaluate(RENDERED_GRAPH_SCRIPT)
                    for task in project["tasks"]:
                        expected = expected_display_state(task)
                        assert expected in DASHBOARD_TASK_STATES
                        drawn = rendered["nodes"].get(task["task_id"])
                        if task["task_id"] in cancelled:
                            assert drawn is None, (fixture_name, task["task_id"])
                            listed = page.locator(
                                "#page .cancelled-section [data-cancelled-task="
                                f'"{task["task_id"]}"]'
                            )
                            assert listed.count() == 1, (fixture_name, task)
                            continue
                        assert drawn == expected, (fixture_name, task["task_id"])
                    for edge in project["edges"]:
                        link = f'{edge["from_task_id"]}>{edge["to_task_id"]}'
                        if {edge["from_task_id"], edge["to_task_id"]} & cancelled:
                            assert link not in rendered["edges"], (fixture_name, edge)
                            continue
                        assert link in rendered["edges"], (fixture_name, edge)
                    assert rendered["scrollWidth"] <= width, fixture_name
                    assert rendered["csp"] == [], fixture_name
                assert problems == [], (fixture_name, problems)
                context.close()
        finally:
            browser.close()


def test_client_display_state_matches_the_reference_mapping(server_url: str) -> None:
    """console.js's ``displayState`` is the reference mapping
    (``dashboard_fixtures.expected_display_state``) for every combination
    in the states fixture, including the defensive ``unknown`` fallback."""

    snapshot = DASHBOARD_FIXTURES["states"]()
    tasks = [task for project in snapshot["projects"] for task in project["tasks"]]
    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(browser, server_url, "states")
            client = page.evaluate(
                "(tasks) => tasks.map((t) => window.hermesDashboard.displayState(t))",
                tasks,
            )
            assert client == [expected_display_state(task) for task in tasks]
            assert problems == []
        finally:
            browser.close()


def test_project_operations_read_newest_first_and_resume_only_a_start(
    server_url: str,
) -> None:
    """``GET /dashboard/api/projects`` lists each project's operations
    NEWEST FIRST (``ProjectRegistry.operations_for`` orders by created_at
    DESC; test_board_api pins that order). console.js's ``operationFacts``
    takes the first entry as the latest and offers Resume only for the
    newest accepted ``start_workers`` -- never an older accepted archive or
    the list's oldest entry."""

    def op(operation_id: str, kind: str, state: str) -> dict:
        return {"operation_id": operation_id, "kind": kind, "state": state}

    cases = [
        # newest first: a later observed archive, then an accepted start
        (
            [
                op("op-3", "archive", "observed"),
                op("op-2", "start_workers", "accepted"),
                op("op-1", "register", "observed"),
            ],
            {"latest": "op-3", "resumable": "op-2"},
        ),
        # an accepted non-start is never resumable
        (
            [
                op("op-5", "restore", "accepted"),
                op("op-4", "start_workers", "observed"),
            ],
            {"latest": "op-5", "resumable": None},
        ),
        # two accepted starts: the newest one
        (
            [
                op("op-7", "start_workers", "accepted"),
                op("op-6", "start_workers", "accepted"),
            ],
            {"latest": "op-7", "resumable": "op-7"},
        ),
        ([], {"latest": None, "resumable": None}),
    ]
    script = """(ops) => {
      const f = window.hermesDashboard.operationFacts(ops);
      return {
        latest: f.latest ? f.latest.operation_id : null,
        resumable: f.resumable ? f.resumable.operation_id : null,
      };
    }"""
    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(browser, server_url, "single")
            for operations, expected in cases:
                assert page.evaluate(script, operations) == expected, operations
            assert page.evaluate(
                "() => window.hermesDashboard.operationFacts(undefined).latest"
            ) is None
            assert problems == []
        finally:
            browser.close()


@pytest.mark.parametrize("width", (390, 1440))
def test_keyboard_expand_keeps_focus_and_connectors_aligned(
    server_url: str, width: int
) -> None:
    """Enter on a node expands it in place, focus stays on that task's
    toggle, and every connector still lands on its nodes (within 2px)
    once the measured re-layout settles -- wide and phone layouts."""

    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(
                browser,
                server_url,
                "branching",
                viewport={"width": width, "height": 900},
            )
            page.wait_for_function(NO_RUNNING_ANIMATIONS_SCRIPT)
            _assert_edges_aligned(page, BRANCHING_EDGES)

            toggle = page.locator('#page .node-toggle[data-task="task-b"]')
            toggle.focus()
            assert toggle.get_attribute("aria-expanded") == "false"
            page.keyboard.press("Enter")
            page.wait_for_selector("#task-expanded-content")
            page.wait_for_function(NO_RUNNING_ANIMATIONS_SCRIPT)
            assert page.evaluate(
                "() => [document.activeElement.dataset.task,"
                " document.activeElement.getAttribute('aria-expanded')]"
            ) == ["task-b", "true"]
            assert page.locator("#task-expanded-content").is_visible()
            _assert_edges_aligned(page, BRANCHING_EDGES)

            # Escape collapses it again.
            page.locator("#page .graph-frame").focus()
            page.keyboard.press("Escape")
            page.wait_for_function(
                "() => !document.querySelector('#task-expanded-content')"
            )
            assert problems == []
        finally:
            browser.close()


def test_reduced_motion_expands_without_animating(server_url: str) -> None:
    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(
                browser, server_url, "branching", reduced_motion="reduce"
            )
            page.click('#page .node-toggle[data-task="task-b"]')
            page.wait_for_selector("#task-expanded-content")
            # The layout applied its final geometry directly: no tween was
            # ever started, not merely finished.
            assert page.evaluate("() => window.__dagAnimating") is not True
            assert page.evaluate(
                "() => document.getAnimations()"
                ".filter((a) => a.playState === 'running').length"
            ) == 0
            _assert_edges_aligned(page, BRANCHING_EDGES)
            assert problems == []
        finally:
            browser.close()


def test_page_loads_the_vendored_font_theme_and_animation_library(
    server_url: str,
) -> None:
    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(browser, server_url, "branching")
            font_family = page.eval_on_selector(
                ".shell", "(el) => getComputedStyle(el).fontFamily"
            )
            assert "Inter" in font_family, font_family
            assert page.evaluate("() => typeof window.anime.animate") == "function"
            assert page.evaluate(
                "() => document.fonts.check('14px InterVariable') ||"
                " document.fonts.check('14px Inter')"
            )
            assert problems == []
        finally:
            browser.close()


def test_inspector_shows_claims_dependencies_owner_evidence_and_history(
    server_url: str,
) -> None:
    """task-b's own claims, prerequisite (by title), owner, evidence and
    history render in its inspector, and none of its evidence or history
    leaks into another task's inspector."""

    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(browser, server_url, "branching")
            _expand(page, "task-b")
            region = _region_text(page)
            for value in (
                "source, tests",
                "Design schema",
                "builder",
                "session-b",
                "abc123f",
                "Initial API commit",
                "#42",
                "Build API pull request",
                "dispatch-1",
                "Dispatched to session-b",
                "Claimed source, tests",
            ):
                assert value in region, value

            _expand(page, "task-a")
            region = _region_text(page)
            for value in (
                "abc123f",
                "Build API pull request",
                "dispatch-1",
                "Claimed source, tests",
            ):
                assert value not in region, value
            assert problems == []
        finally:
            browser.close()


def test_inspector_never_shows_an_unavailable_source_as_empty(
    server_url: str,
) -> None:
    """An unavailable evidence/history source says so; a confirmed-empty
    one says "No ... recorded"; an unavailable claims source is not the
    same as confirmed-empty claims ("None") -- also after a live update."""

    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(browser, server_url, "branching")
            _expand(page, "task-c")
            region = _region_text(page)
            assert "Evidence unavailable." in region
            assert "History unavailable." in region
            assert "No evidence recorded." not in region
            assert "No history recorded." not in region

            _expand(page, "task-d")
            region = _region_text(page)
            assert "No evidence recorded." in region
            assert "No history recorded." in region
            assert "Claims None" in region
            assert "unavailable" not in region.lower()

            snapshot = DASHBOARD_FIXTURES["branching"]()
            for task in snapshot["projects"][0]["tasks"]:
                if task["task_id"] == "task-d":
                    task["claims_available"] = False
            page.evaluate("(s) => window.hermesDashboard.applySnapshot(s)", snapshot)
            page.wait_for_function(
                "() => document.querySelector('#task-expanded-content')"
                ".textContent.includes('claims source')"
            )
            region = _region_text(page)
            assert "Claims Unavailable (claims source)" in region
            assert "Claims None" not in region
            assert problems == []
        finally:
            browser.close()


def test_worker_count_is_labelled_observed_and_limit_configured(
    server_url: str,
) -> None:
    project = DASHBOARD_FIXTURES["branching"]()["projects"][0]
    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(browser, server_url, "branching")
            label = page.locator("#page .project-pulse [title^='Observed occupancy']")
            assert label.get_attribute("title") == (
                f"Observed occupancy: {project['worker_count']}; "
                f"configured capacity: {project['worker_limit']}"
            )
            assert "Requested" not in page.content()
            assert problems == []
        finally:
            browser.close()


def test_apply_snapshot_adds_and_removes_tasks_and_keeps_the_open_inspector(
    server_url: str,
) -> None:
    """A new snapshot inserts and removes nodes and connectors, keeps the
    expanded task expanded with its opened sections, and stays aligned."""

    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(browser, server_url, "branching")
            _expand(page, "task-b")
            # The page records an opened section from the (asynchronous)
            # toggle event: let it land before the next snapshot arrives.
            page.evaluate(
                "() => { window.__toggled = new Promise((resolve) =>"
                " document.addEventListener('toggle', resolve,"
                " { capture: true, once: true })); }"
            )
            page.click("#task-expanded-content details[data-section=history] summary")
            page.evaluate("() => window.__toggled.then(() => true)")
            page.wait_for_function(NO_RUNNING_ANIMATIONS_SCRIPT)
            assert page.locator(
                "#task-expanded-content details[data-section=history]"
            ).get_attribute("open") is not None

            snapshot = DASHBOARD_FIXTURES["branching"]()
            project = snapshot["projects"][0]
            project["tasks"] = [
                task for task in project["tasks"] if task["task_id"] != "task-c"
            ]
            for task in project["tasks"]:
                task["prerequisites"] = [
                    p for p in task["prerequisites"] if p != "task-c"
                ]
            template = dict(project["tasks"][-1])
            template.update(
                task_id="task-e",
                title="Ship it",
                state="planned",
                prerequisites=["task-d"],
                aliases=[],
            )
            project["tasks"].append(template)
            project["edges"] = [
                edge
                for edge in project["edges"]
                if "task-c" not in (edge["from_task_id"], edge["to_task_id"])
            ] + [
                {
                    "from_task_id": "task-d",
                    "to_task_id": "task-e",
                    "kind": "prerequisite",
                }
            ]
            page.evaluate("(s) => window.hermesDashboard.applySnapshot(s)", snapshot)
            page.wait_for_selector('#page .graph-node[data-task-id="task-e"]')
            page.wait_for_function(NO_RUNNING_ANIMATIONS_SCRIPT)

            rendered = page.evaluate(RENDERED_GRAPH_SCRIPT)
            assert "task-c" not in rendered["nodes"]
            assert sorted(rendered["edges"]) == sorted(
                ["task-a>task-b", "task-b>task-d", "task-d>task-e"]
            )
            assert page.locator(
                '#page .graph-node.expanded[data-task-id="task-b"]'
            ).count() == 1
            assert page.locator(
                "#task-expanded-content details[data-section=history]"
            ).get_attribute("open") is not None
            _assert_edges_aligned(
                page,
                (
                    {"from": "task-a", "to": "task-b"},
                    {"from": "task-b", "to": "task-d"},
                    {"from": "task-d", "to": "task-e"},
                ),
            )
            assert problems == []
        finally:
            browser.close()


def test_multi_project_navigation_shows_one_project_graph_at_a_time(
    server_url: str,
) -> None:
    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(browser, server_url, "multi")
            nav = page.locator("#projectNav [data-project]")
            assert [nav.nth(i).get_attribute("data-project") for i in range(2)] == [
                "alpha-demo",
                "beta-demo",
            ]
            assert set(page.evaluate(RENDERED_GRAPH_SCRIPT)["nodes"]) == {
                "alpha-a",
                "alpha-b",
            }
            page.click('#projectNav [data-project="beta-demo"]')
            page.wait_for_selector('#page .graph-node[data-task-id="beta-a"]')
            assert set(page.evaluate(RENDERED_GRAPH_SCRIPT)["nodes"]) == {
                "beta-a",
                "beta-b",
            }
            assert page.locator("#crumb").text_content() == "beta-demo"
            assert problems == []
        finally:
            browser.close()


def _relative_luminance(rgb: tuple[float, float, float]) -> float:
    def channel(value: float) -> float:
        value /= 255
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4

    red, green, blue = (channel(value) for value in rgb)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast_ratio(
    fg: tuple[float, float, float], bg: tuple[float, float, float]
) -> float:
    lighter, darker = sorted(
        (_relative_luminance(fg), _relative_luminance(bg)), reverse=True
    )
    return (lighter + 0.05) / (darker + 0.05)


# Computed colours may be oklch()/color() values: a 1x1 canvas resolves
# each to sRGB bytes, and the backgrounds (the label's own and every
# ancestor's) are composited over white, outermost first.
NODE_COLORS_SCRIPT = """
() => {
  const ctx = document.createElement('canvas').getContext('2d', {
    willReadFrequently: true,
  });
  const rgba = (value) => {
    ctx.clearRect(0, 0, 1, 1);
    ctx.fillStyle = '#000';
    ctx.fillStyle = value;
    ctx.fillRect(0, 0, 1, 1);
    const d = ctx.getImageData(0, 0, 1, 1).data;
    return [d[0], d[1], d[2], d[3] / 255];
  };
  const over = ([r, g, b, a], base) =>
    [r * a + base[0] * (1 - a), g * a + base[1] * (1 - a), b * a + base[2] * (1 - a)];
  return Array.from(
    document.querySelectorAll('#page .graph-node .node-toggle')
  ).map((el) => {
    const label = el.querySelector('.node-copy span') || el;
    const layers = [];
    for (let node = label; node; node = node.parentElement) {
      layers.push(rgba(getComputedStyle(node).backgroundColor));
    }
    let bg = [255, 255, 255];
    for (const layer of layers.reverse()) bg = over(layer, bg);
    const fg = over(rgba(getComputedStyle(label).color), bg);
    return {
      id: el.dataset.task,
      state: el.closest('.graph-node').dataset.state,
      fg,
      bg,
    };
  });
}
"""


def _assert_node_contrast(page, label: str) -> None:
    rows = page.evaluate(NODE_COLORS_SCRIPT)
    assert rows, label
    for row in rows:
        ratio = _contrast_ratio(tuple(row["fg"]), tuple(row["bg"]))
        assert ratio >= 4.5, (label, row, ratio)


def test_task_states_meet_aa_contrast_and_the_theme_preference_persists(
    server_url: str,
) -> None:
    """Every state's node label clears WCAG AA in light, OS dark and an
    explicit Dark preference; the preference survives a reload."""

    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            context, page, problems = _open_fixture(
                browser, server_url, "states", color_scheme="light"
            )
            mode_script = "() => document.documentElement.dataset.mode"
            assert page.evaluate(mode_script) == "light"
            _assert_node_contrast(page, "light")

            page.select_option("#themePreference", "dark")
            page.wait_for_function(
                "() => document.documentElement.classList.contains('dark')"
            )
            _assert_node_contrast(page, "dark (explicit)")
            page.reload()
            page.wait_for_selector("#page .graph-node")
            assert page.evaluate(mode_script) == "dark"
            assert page.locator("#themePreference").input_value() == "dark"
            assert problems == []
            context.close()

            context, page, problems = _open_fixture(
                browser, server_url, "states", color_scheme="dark"
            )
            assert page.evaluate(
                "() => [document.documentElement.dataset.mode,"
                " document.documentElement.dataset.themePreference]"
            ) == ["dark", "system"]
            _assert_node_contrast(page, "system dark")
            assert problems == []
            context.close()
        finally:
            browser.close()


def test_html_and_stylesheets_keep_the_security_headers(server_url: str) -> None:
    with httpx.Client(base_url=server_url) as client:
        for path, content_type in (
            ("/login", "text/html"),
            ("/dashboard", "text/html"),
            ("/static/console.css", "text/css"),
            ("/static/theme.css", "text/css"),
        ):
            response = client.get(path)
            assert response.status_code == 200, path
            assert response.headers["content-type"].startswith(content_type)
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["content-security-policy"] == CSP_VALUE
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["referrer-policy"] == "no-referrer"
