"""INFRA-615: the sidebar's per-project archive action (with its
confirmation) and a long project name that stays inside the sidebar.

Served by ``test_console_browser``'s real app; the snapshot and the
project JSON routes are fixtures routed in the browser, so no durable
state is involved (the API side is proven in
``test_project_archive_remote.py``)."""

from __future__ import annotations

import json

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright

from tests.remote import test_console_browser as _console
from tests.remote.dashboard_fixtures import DASHBOARD_FIXTURES

CSP_VIOLATION_LISTENER = _console.CSP_VIOLATION_LISTENER
_launch_chromium_or_skip = _console._launch_chromium_or_skip
#: The same served app the console browser suite uses.
server_url = _console.server_url

LONG = "harness-runtime-environments"
OTHER = "beta-demo"

BOXES = """
(key) => {
  const box = (el) => { if (!el) return null; const r = el.getBoundingClientRect();
    return {left: r.left, right: r.right, top: r.top, bottom: r.bottom,
            width: r.width, height: r.height}; };
  const button = document.querySelector('#projectNav [data-project="' + key + '"]');
  const name = button && button.querySelector('.project-nav-name');
  const style = name && getComputedStyle(name);
  return {
    sidebar: box(document.querySelector('.sidebar')),
    button: box(button),
    name: box(name),
    title: button && button.getAttribute('title'),
    textOverflow: style && style.textOverflow,
    overflowX: style && style.overflowX,
    whiteSpace: style && style.whiteSpace,
    truncated: !!name && name.scrollWidth > name.clientWidth,
    notice: box(document.querySelector('#page .notice')),
    workspace: box(document.querySelector('#page .workspace')),
    visible: !!button && button.offsetParent !== null,
  };
}
"""


def _snapshot(*, archived: bool = False) -> str:
    body = json.dumps(DASHBOARD_FIXTURES["multi"]()).replace("alpha-demo", LONG)
    snapshot = json.loads(body)
    for project in snapshot["projects"]:
        if project["project_key"] == LONG:
            project["graph_wait_reason"] = (
                "graph projection paused pending refresh: the warning banner"
            )
    if archived:
        snapshot["projects"] = [
            project
            for project in snapshot["projects"]
            if project["project_key"] != LONG
        ]
    return json.dumps(snapshot)


def _open(browser, server_url: str, width: int, height: int, state: dict):
    context = browser.new_context(viewport={"width": width, "height": height})
    page = context.new_page()
    page.add_init_script(CSP_VIOLATION_LISTENER)
    problems: list[str] = []
    page.on("pageerror", lambda error: problems.append(f"pageerror {error}"))
    page.on(
        "console",
        lambda message: (
            problems.append(f"console {message.text}")
            if message.type == "error"
            and not message.text.startswith("Failed to load resource")
            else None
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
    page.route(
        "**/dashboard/snapshot.json*",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=_snapshot(archived=state.get("archived", False)),
        ),
    )
    page.route(
        "**/dashboard/api/csrf",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body='{"csrf": "t"}'
        ),
    )
    page.route(
        f"**/dashboard/api/projects/{LONG}/archive-preview",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(state["preview"]),
        ),
    )

    def archive(route) -> None:
        state["posts"].append(route.request.post_data_json)
        state["archived"] = True
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {"operation_id": "op-1", "revision": 1, "project": {"key": LONG}}
            ),
        )

    page.route(f"**/dashboard/api/projects/{LONG}/archive", archive)
    response = page.goto(f"{server_url}/dashboard")
    assert response is not None and response.ok
    page.wait_for_selector("#page .graph-node, #page .empty")
    return context, page, problems


def _preview(active_work: list[dict] | None = None) -> dict:
    return {
        "project_key": LONG,
        "revision": 0,
        "digest": "digest-1",
        "effects": ["It leaves the active project list."],
        "active_work": active_work or [],
        "open_pull_requests": [],
        "live_cells": [],
        "blockers": [],
        "next_command": f"hermes-orchestrator project archive {LONG}",
    }


def _intersects(a: dict, b: dict) -> bool:
    return not (
        a["right"] <= b["left"]
        or b["right"] <= a["left"]
        or a["bottom"] <= b["top"]
        or b["bottom"] <= a["top"]
    )


@pytest.mark.parametrize(("width", "height"), ((1440, 900), (390, 844)))
def test_a_long_project_name_ellipsizes_inside_the_sidebar(
    server_url: str, width: int, height: int
) -> None:
    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            state = {"preview": _preview(), "posts": []}
            _context, page, problems = _open(browser, server_url, width, height, state)
            nav = page.locator(f'#projectNav [data-project="{LONG}"]')
            if nav.is_visible():
                nav.click()
            # The long-named project is the first, so it is selected even
            # where the phone layout hides the project list.
            page.wait_for_selector("#page .notice")
            facts = page.evaluate(BOXES, LONG)
            assert facts["title"] == LONG
            assert facts["textOverflow"] == "ellipsis"
            assert facts["whiteSpace"] == "nowrap"
            assert facts["overflowX"] == "hidden"
            if facts["visible"]:
                assert facts["name"]["width"] > 0
                assert facts["truncated"], facts
                sidebar = facts["sidebar"]
                assert facts["name"]["right"] <= sidebar["right"] + 0.5, facts
                assert facts["button"]["right"] <= sidebar["right"] + 0.5, facts
                for panel in ("notice", "workspace"):
                    assert facts[panel] is not None, facts
                    assert not _intersects(facts["name"], facts[panel]), (panel, facts)
                    assert not _intersects(facts["button"], facts[panel]), (
                        panel,
                        facts,
                    )
            # No horizontal page scroll at either width.
            assert page.evaluate(
                "document.documentElement.scrollWidth <= window.innerWidth"
            )
            assert problems == []
        finally:
            browser.close()


def test_the_sidebar_archive_action_confirms_then_removes_the_project(
    server_url: str,
) -> None:
    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            state = {"preview": _preview(), "posts": []}
            _context, page, problems = _open(browser, server_url, 1440, 900, state)
            archive = page.locator(f'#projectNav [data-project-archive="{LONG}"]')
            assert archive.get_attribute("aria-label") == f"Archive {LONG}"
            archive.click()
            page.wait_for_selector("#modal[open] #confirmArchive")
            assert "Remove" in page.locator("#modal").inner_text()
            # Nothing is posted until the confirmation.
            assert state["posts"] == []
            page.click("#confirmArchive")
            page.wait_for_function(
                "(key) => !document.querySelector("
                "'#projectNav [data-project=\"' + key + '\"]')",
                arg=LONG,
            )
            assert state["posts"] == [
                {
                    "expected_revision": 0,
                    "preview_digest": "digest-1",
                    "idempotency_key": state["posts"][0]["idempotency_key"],
                }
            ]
            assert page.locator(f'#projectNav [data-project="{OTHER}"]').count() == 1
            assert problems == []
        finally:
            browser.close()


def test_the_confirmation_is_disabled_while_the_project_has_active_work(
    server_url: str,
) -> None:
    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            state = {
                "preview": _preview(
                    [{"kind": "claim", "identity": "claim-1", "detail": "claim"}]
                ),
                "posts": [],
            }
            _context, page, problems = _open(browser, server_url, 1440, 900, state)
            page.click(f'#projectNav [data-project-archive="{LONG}"]')
            page.wait_for_selector("#modal[open] #confirmArchive")
            assert page.locator("#confirmArchive").is_disabled()
            assert "claim claim-1" in page.locator("#modal").inner_text()
            assert state["posts"] == []
            assert problems == []
        finally:
            browser.close()
