"""INFRA-560 correction 9df2574e (packets 1, 2, M1, M2, M3) in a real browser.

* The live refresh: a poll whose snapshot differs only in volatile fields
  (``generated_at``, ``graph_as_of``, ``cursor``) does not re-render, a
  focused inline control keeps its focus, value and selection across
  polls, and a real change re-renders with focus restored. Driven on the
  real served app (``build_console_dependencies`` over a sqlite file, the
  ``served`` harness of ``test_task_editor_browser``), with each real
  ``snapshot.json`` answer passed through and only its volatile fields
  moved.
* Polls never overlap, so an older snapshot is never applied, and an
  unparseable snapshot is reported, never thrown.
* ``ready``/``review`` display states, and the pulse counts (unknown is
  not attention; cancelled is not done).
* A late archive preview never reopens a closed dialog.

The last three use the fixture harness of ``test_console_browser``.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import Any

import pytest
from playwright.sync_api import Page, expect, sync_playwright

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_work_graph import WorkGraphStore
from tests.remote.dashboard_fixtures import DASHBOARD_FIXTURES, WORK_NODE_STATES
from tests.remote.test_console_browser import (
    CSP_VIOLATION_LISTENER,
    _launch_chromium_or_skip,
    server_url,  # noqa: F401 - the fixture harness, reused
)
from tests.remote.test_task_editor_browser import (  # noqa: F401 - fixtures
    PROJECT,
    Served,
    _open_task,
    served,
)

# -- the real served app -------------------------------------------------------


class SnapshotPolls:
    """Passes every real ``snapshot.json`` answer through, moving only its
    volatile fields, and counts the polls."""

    def __init__(self) -> None:
        self.count = 0

    def handle(self, route) -> None:
        response = route.fetch()
        body = response.json()
        self.count += 1
        stamp = f"2026-09-25T00:00:{self.count % 60:02d}.{self.count:06d}+00:00"
        body["generated_at"] = stamp
        body["cursor"] = f"v2:{self.count}"
        for project in body.get("projects", []):
            project["graph_as_of"] = stamp
            project["cursor"] = f"p:{self.count}"
        route.fulfill(response=response, body=json.dumps(body))

    def wait(self, page: Page, polls: int) -> None:
        target = self.count + polls
        deadline = time.monotonic() + 20
        while self.count < target:
            assert time.monotonic() < deadline, "the page stopped polling"
            page.wait_for_timeout(250)


@pytest.fixture
def live(served: Served) -> Iterator[tuple[Page, SnapshotPolls]]:  # noqa: F811
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            polls = SnapshotPolls()
            page.route("**/dashboard/snapshot.json*", polls.handle)
            yield page, polls
            assert errors == []
        finally:
            browser.close()


MARK_GRAPH = "() => { document.querySelector('#page .graph-node').__mark = 1; }"
GRAPH_MARKED = "() => document.querySelector('#page .graph-node').__mark === 1"
ACTIVE = (
    "() => { const a = document.activeElement; return {"
    " task: a.dataset.task || null, action: a.dataset.action || null,"
    " field: a.dataset.field || null, value: a.value === undefined ? null : a.value,"
    " start: a.selectionStart === undefined ? null : a.selectionStart,"
    " end: a.selectionEnd === undefined ? null : a.selectionEnd }; }"
)


def test_focused_inline_controls_survive_polls_that_change_only_volatile_fields(
    live: tuple[Page, SnapshotPolls],
    served: Served,  # noqa: F811
) -> None:
    page, polls = live
    article = _open_task(page, served, "roadmap:alpha")
    polls.wait(page, 1)
    page.evaluate(MARK_GRAPH)

    # An inline editor field with a draft and a selection.
    title = article.locator('[data-field="title"]')
    title.click()
    title.press("End")
    title.type(" draft")
    title.evaluate("(el) => el.setSelectionRange(2, 7)")
    polls.wait(page, 2)
    assert page.evaluate(ACTIVE) == {
        "task": None,
        "action": None,
        "field": "title",
        "value": "Alpha task draft",
        "start": 2,
        "end": 7,
    }
    # Only generated_at/graph_as_of/cursor moved: the graph was never
    # re-rendered.
    assert page.evaluate(GRAPH_MARKED)

    # A focused button (the expanded node's own toggle) is not an input,
    # so nothing defers a re-render for it: only the change key does.
    toggle = page.locator('#page .node-toggle[data-task="roadmap:alpha"]')
    toggle.focus()
    # Leaving the field runs the render it deferred (focus comes back to
    # the toggle); mark the graph again after it.
    page.wait_for_timeout(300)
    assert page.evaluate(ACTIVE)["task"] == "roadmap:alpha"
    page.evaluate(MARK_GRAPH)
    polls.wait(page, 2)
    assert page.evaluate(ACTIVE)["task"] == "roadmap:alpha"
    assert page.evaluate(GRAPH_MARKED)
    expect(title).to_have_value("Alpha task draft")


def test_a_real_change_re_renders_and_restores_focus(
    live: tuple[Page, SnapshotPolls],
    served: Served,  # noqa: F811
) -> None:
    page, polls = live
    _open_task(page, served, "roadmap:alpha")
    polls.wait(page, 1)

    def rename_beta(title: str) -> None:
        database = Database.open(served.database_path)
        try:
            WorkGraphStore(database, events=EventStore(database)).upsert_node(
                node_id="roadmap:beta", project_key=PROJECT, title=title
            )
        finally:
            database.close()

    for selector, expected in (
        ('#page .node-toggle[data-task="roadmap:alpha"]', ("task", "roadmap:alpha")),
        ('#page [data-action="zoom-in"]', ("action", "zoom-in")),
    ):
        page.evaluate(MARK_GRAPH)
        page.locator(selector).focus()
        new_title = f"Beta renamed for {expected[1]}"
        rename_beta(new_title)
        page.wait_for_function(
            "(t) => [...document.querySelectorAll('#page .graph-node')]"
            ".some((el) => el.textContent.includes(t))",
            arg=new_title,
            timeout=15000,
        )
        # It re-rendered (the marked node is gone) and focus came back to
        # the same control.
        assert not page.evaluate(GRAPH_MARKED)
        assert page.evaluate(ACTIVE)[expected[0]] == expected[1]


# -- the fixture harness ---------------------------------------------------------

HOLD_FETCH = """
window.__hold = [];
window.__held = [];
const realFetch = window.fetch.bind(window);
window.fetch = (input, init) => {
  const url = String((input && input.url) || input);
  if (!window.__hold.some((part) => url.includes(part))) return realFetch(input, init);
  return new Promise((resolve) => window.__held.push({
    url,
    answer: (status, body) => resolve(new Response(body, {
      status, headers: { "Content-Type": "application/json" } })),
  }));
};
"""

REGISTRY = {
    "projects": [
        {
            "key": "branching-demo",
            "name": "branching-demo",
            "repo_path": "/tmp/branching-demo",
            "integration_branch": "main",
            "state": "active",
            "configured": True,
            "revision": 3,
            "drift": [],
            "operations": [],
        }
    ]
}


def _open(browser, server_url: str, fixture: str):  # noqa: F811
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    page.add_init_script(CSP_VIOLATION_LISTENER)
    page.add_init_script(HOLD_FETCH)
    problems: list[str] = []
    page.on("pageerror", lambda error: problems.append(f"pageerror {error}"))
    body = json.dumps(DASHBOARD_FIXTURES[fixture]())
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
        "**/dashboard/api/projects",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(REGISTRY)
        ),
    )
    page.route(
        "**/dashboard/snapshot.json*",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body=body
        ),
    )
    response = page.goto(f"{server_url}/dashboard")
    assert response is not None and response.ok
    page.wait_for_selector("#page .graph-node, #page .empty")
    return context, page, problems


def _renamed(title: str) -> str:
    snapshot = DASHBOARD_FIXTURES["branching"]()
    snapshot["projects"][0]["tasks"][0]["title"] = title
    return json.dumps(snapshot)


def test_change_key_ignores_volatile_fields_at_any_depth(
    server_url: str,  # noqa: F811
) -> None:
    base = DASHBOARD_FIXTURES["branching"]()
    moved = DASHBOARD_FIXTURES["branching"]()
    moved["generated_at"] = "2030-01-01T00:00:00+00:00"
    moved["cursor"] = "v2:99"
    moved["projects"][0]["graph_as_of"] = "2030-01-01T00:00:00+00:00"
    moved["projects"][0]["cursor"] = "p:99"
    moved["projects"][0]["tasks"][0]["cursor"] = "t:99"
    changed = DASHBOARD_FIXTURES["branching"]()
    changed["projects"][0]["tasks"][0]["title"] = "Something else"
    script = "(s) => s.map((x) => window.hermesDashboard.changeKey(x))"
    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open(browser, server_url, "branching")
            key_base, key_moved, key_changed = page.evaluate(
                script, [base, moved, changed]
            )
            assert key_base == key_moved
            assert key_base != key_changed
            assert problems == []
        finally:
            browser.close()


def test_polls_never_overlap_and_a_bad_snapshot_is_reported(
    server_url: str,  # noqa: F811
) -> None:
    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open(browser, server_url, "branching")
            page.evaluate("() => { window.__hold = ['snapshot.json']; }")
            page.evaluate("() => { window.hermesDashboard.poll(); }")
            page.wait_for_function("() => window.__held.length === 1")
            # More polls asked for (and the 2.5 s interval firing) while one
            # is in flight never start a second read.
            page.evaluate(
                "() => { const d = window.hermesDashboard; d.poll(); d.poll(); }"
            )
            page.wait_for_timeout(3000)
            assert page.evaluate("() => window.__held.length") == 1

            # The first answer lands, then exactly one queued read follows;
            # the page ends on the later answer.
            page.evaluate(
                "(b) => window.__held[0].answer(200, b)", _renamed("First answer")
            )
            page.wait_for_function("() => window.__held.length === 2")
            expect(
                page.locator('#page .graph-node[data-task-id="task-a"]')
            ).to_contain_text("First answer")
            page.evaluate(
                "(b) => window.__held[1].answer(200, b)", _renamed("Second answer")
            )
            expect(
                page.locator('#page .graph-node[data-task-id="task-a"]')
            ).to_contain_text("Second answer")

            # An unparseable body is a named refresh failure, not a throw;
            # the last snapshot stays on screen.
            page.wait_for_function("() => window.__held.length === 3", timeout=8000)
            page.evaluate("() => window.__held[2].answer(200, '{not json')")
            expect(page.locator("#liveStatus")).to_contain_text("invalid_snapshot")
            expect(
                page.locator('#page .graph-node[data-task-id="task-a"]')
            ).to_contain_text("Second answer")
            # The next good poll clears it.
            page.evaluate("() => { window.__hold = []; }")
            expect(page.locator("#liveStatus")).not_to_contain_text(
                "invalid_snapshot", timeout=8000
            )
            assert problems == []
        finally:
            browser.close()


def test_ready_and_review_render_with_their_labels_and_the_pulse_counts(
    server_url: str,  # noqa: F811
) -> None:
    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open(browser, server_url, "states")
            assert page.evaluate(
                "() => window.hermesDashboard.WORK_NODE_STATES"
            ) == list(WORK_NODE_STATES)
            nodes: dict[str, Any] = page.evaluate(
                "() => Object.fromEntries([...document.querySelectorAll("
                "'#page .graph-node')].map((n) => [n.dataset.taskId, {"
                " cls: [...n.classList].find((c) => c.startsWith('state-')),"
                " label: n.querySelector('.node-toggle').title }]))"
            )
            assert nodes["state-ready"] == {"cls": "state-planned", "label": "Ready"}
            assert nodes["state-waiting"] == {
                "cls": "state-waiting",
                "label": "Waiting",
            }
            assert nodes["state-review"] == {
                "cls": "state-review",
                "label": "In review",
            }
            assert nodes["state-unknown"] == {
                "cls": "state-unknown",
                "label": "Unknown state",
            }
            assert nodes["state-blocked"]["cls"] == "state-attention"

            pulse = " ".join(page.locator("#page .project-pulse").inner_text().split())
            # 9 tasks: the cancelled one is neither done nor counted; the
            # unknown one is not attention -- only the explicitly blocked
            # task is.
            assert "1 building · 1 reviewing · 2 waiting · 1/8 done" in pulse, pulse
            assert "1 needs attention" in pulse, pulse
            assert problems == []
        finally:
            browser.close()


def test_a_late_archive_preview_never_reopens_a_closed_dialog(
    server_url: str,  # noqa: F811
) -> None:
    preview = json.dumps(
        {
            "preview": {
                "revision": 3,
                "digest": "digest-1",
                "effects": ["Stops its workers"],
                "live_cells": [],
                "blockers": [],
            }
        }
    )
    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open(browser, server_url, "branching")
            page.evaluate("() => { window.__hold = ['archive-preview']; }")
            page.click('.sidebar-foot [data-view="projects"]')

            def ask_for_preview() -> None:
                row = page.locator(
                    '#page .project-row[data-project-key="branching-demo"]'
                )
                if row.locator("details.more-menu").get_attribute("open") is None:
                    row.locator("summary").click()
                row.locator('[data-project-archive="branching-demo"]').click()
                expect(page.locator("#modal")).to_contain_text(
                    "Loading the archive preview"
                )

            # Closed before the preview answers: it stays closed.
            ask_for_preview()
            page.click('#modal [data-action="close-modal"] >> nth=0')
            assert page.evaluate("() => document.querySelector('#modal').open") is False
            page.evaluate("(b) => window.__held[0].answer(200, b)", preview)
            page.wait_for_timeout(300)
            assert page.evaluate("() => document.querySelector('#modal').open") is False

            # Replaced by another dialog: the late preview does not overwrite it.
            ask_for_preview()
            page.click('#modal [data-action="close-modal"] >> nth=0')
            page.click('#page [data-project-settings="branching-demo"]')
            expect(page.locator("#modalTitle")).to_have_text("Project settings")
            page.evaluate("(b) => window.__held[1].answer(200, b)", preview)
            page.wait_for_timeout(300)
            expect(page.locator("#modalTitle")).to_have_text("Project settings")
            assert page.locator("#confirmArchive").count() == 0
            page.click('#modal [data-action="close-modal"] >> nth=0')

            # Still open when it answers: the preview fills the dialog.
            ask_for_preview()
            page.evaluate("(b) => window.__held[2].answer(200, b)", preview)
            expect(page.locator("#confirmArchive")).to_be_visible()
            expect(page.locator("#modal")).to_contain_text("Stops its workers")
            assert problems == []
        finally:
            browser.close()
