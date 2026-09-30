"""The console's work graph at scale, in a real browser (INFRA-565).

Drives the served ``/dashboard`` app (the uvicorn harness from
test_console_browser.py) on the ``scale`` fixture: 401 tasks with distinct
ids, 360 of them done at recorded completion times (89 with no edge), a
frontier of 22 unfinished tasks and 16 not-started tasks with no
unfinished prerequisite.
"""

import re
from datetime import datetime, timedelta

from playwright.sync_api import sync_playwright

from tests.remote.dashboard_fixtures import (
    DASHBOARD_FIXTURES,
    scale_completed_at,
    scale_done_id,
)
from tests.remote.test_console_browser import (
    NO_RUNNING_ANIMATIONS_SCRIPT,
    _launch_chromium_or_skip,
    _open_fixture,
    server_url,  # noqa: F401 - the module-scoped uvicorn fixture
)

FRONTIER_SCRIPT = """
() => {
  const boxes = Array.from(
    document.querySelectorAll('#page .graph-node, #page .graph-chip')
  ).map((n) => {
    const r = n.getBoundingClientRect();
    return { id: n.dataset.nodeId, l: r.left, t: r.top, r: r.right, b: r.bottom };
  });
  const overlaps = [];
  boxes.forEach((a, i) => boxes.slice(i + 1).forEach((b) => {
    if (a.l < b.r - 1 && b.l < a.r - 1 && a.t < b.b - 1 && b.t < a.b - 1) {
      overlaps.push(a.id + '|' + b.id);
    }
  }));
  return {
    nodes: Array.from(document.querySelectorAll('#page .graph-node'))
      .map((n) => n.dataset.taskId),
    chips: Array.from(document.querySelectorAll('#page .graph-chip'))
      .map((n) => n.dataset.nodeId),
    pool: Array.from(document.querySelectorAll('#page [data-pool-task]'))
      .map((n) => n.dataset.poolTask),
    edges: Array.from(document.querySelectorAll('#page .graph-edge'))
      .map((p) => p.dataset.from + '>' + p.dataset.to),
    overlaps,
    scrollWidth: document.documentElement.scrollWidth,
    csp: window.__cspViolations,
  };
}
"""

HISTORY_SCRIPT = """
() => Array.from(document.querySelectorAll('#page .history-item')).map((n) => ({
  id: n.dataset.taskId, at: n.dataset.completedAt, day: n.dataset.day,
}))
"""


def _project(snapshot):
    (project,) = snapshot["projects"]
    return project


def _pool_ids(project) -> list[str]:
    """The reference Ready pool: not started with no unfinished
    prerequisite -- the projection's ``dependency_ready``."""

    return [
        t["task_id"]
        for t in project["tasks"]
        if t["state"] in ("planned", "ready") and t["dependency_ready"] is True
    ]


def _frontier_ids(project) -> list[str]:
    pool = set(_pool_ids(project))
    return [
        t["task_id"]
        for t in project["tasks"]
        if t["state"] not in ("done", "cancelled") and t["task_id"] not in pool
    ]


def _cancelled_ids(project) -> set[str]:
    return {t["task_id"] for t in project["tasks"] if t["state"] == "cancelled"}


def _cancelled_linked_ids(project) -> set[str]:
    """Cancelled tasks the fixture's own EDGES still make a prerequisite of
    an unfinished frontier task (an unresolved legacy link). Derived from
    the fixture's edges, not a copy of the client's rule."""

    frontier = set(_frontier_ids(project))
    cancelled = _cancelled_ids(project)
    return {
        edge["from_task_id"]
        for edge in project["edges"]
        if edge["from_task_id"] in cancelled and edge["to_task_id"] in frontier
    }


def _visible_node_ids(project) -> set[str]:
    """Everything the graph draws as its own node outside the pool: the
    unfinished frontier. A cancelled task is never drawn (INFRA-609)."""

    return set(_frontier_ids(project))


def _touches(edges: list[str], ids: set[str]) -> list[str]:
    return [e for e in edges if set(e.split(">")) & ids]


def _settle(page) -> None:
    page.wait_for_function(NO_RUNNING_ANIMATIONS_SCRIPT)


def test_default_view_is_the_ready_pool_plus_a_small_frontier(
    server_url: str,  # noqa: F811
) -> None:
    """At 401 tasks the graph opens on the pool (every no-dependency
    not-started task, and none of them drawn in the graph) plus 10-40
    frontier nodes that do not overlap, with finished prerequisites folded
    into chips and no edge drawn from the pool."""

    snapshot = DASHBOARD_FIXTURES["scale"]()
    project = _project(snapshot)
    pool = _pool_ids(project)
    frontier = _frontier_ids(project)
    cancelled = _cancelled_ids(project)
    nodes = _visible_node_ids(project)
    assert len(project["tasks"]) == 401
    assert len({t["task_id"] for t in project["tasks"]}) == 401
    assert len(pool) == 16 and len(frontier) == 22
    # blk-2 still carries an unresolved link to issue:AOX-CANCELLED-1; the
    # graph draws neither cancelled task, nor that link (INFRA-609).
    assert _cancelled_linked_ids(project) == {"issue:AOX-CANCELLED-1"}
    assert cancelled == {"issue:AOX-CANCELLED-1", "issue:AOX-CANCELLED-2"}

    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            for width in (1440, 390):
                context, page, problems = _open_fixture(
                    browser,
                    server_url,
                    "scale",
                    viewport={"width": width, "height": 900},
                )
                _settle(page)
                seen = page.evaluate(FRONTIER_SCRIPT)
                assert sorted(seen["pool"]) == sorted(pool), width
                # Sorted by priority, highest first.
                priority = {t["task_id"]: t["priority"] for t in project["tasks"]}
                ranks = [priority[task_id] for task_id in seen["pool"]]
                assert ranks == sorted(ranks)
                assert sorted(seen["nodes"]) == sorted(nodes), width
                assert not set(seen["nodes"]) & set(pool)
                # Cancelled work is never a node, a chip or an edge.
                assert not cancelled & set(seen["nodes"])
                assert not any(
                    cid in chip for chip in seen["chips"] for cid in cancelled
                )
                assert _touches(seen["edges"], cancelled) == []
                shown = len(seen["nodes"]) + len(seen["chips"])
                assert 10 <= shown <= 41, (width, shown)
                assert seen["chips"], "done prerequisites fold into chips"
                assert seen["overlaps"] == [], (width, seen["overlaps"])
                # No edge from the pool: wait-13's prerequisite is pool-1.
                assert not [e for e in seen["edges"] if "POOL" in e.split(">")[0]]
                assert seen["scrollWidth"] <= width
                assert seen["csp"] == []
                caption = page.locator("#page .graph-scope").inner_text()
                assert "22 unfinished" in caption and "16 ready" in caption
                assert "cancelled" not in caption.lower()
                assert problems == [], problems
                context.close()
        finally:
            browser.close()


def test_cancelled_work_is_listed_in_a_collapsed_section_not_the_graph(
    server_url: str,  # noqa: F811
) -> None:
    """INFRA-609: cancelled tasks leave the graph in every mode -- blk-2's
    unresolved link to issue:AOX-CANCELLED-1 is never drawn, even when
    blk-2 is focused or the whole graph is shown -- and move to a
    "Cancelled (N)" section, collapsed by default, that says what each one
    was, when and why it was cancelled, and where its links went."""

    snapshot = DASHBOARD_FIXTURES["scale"]()
    project = _project(snapshot)
    cancelled = _cancelled_ids(project)
    assert len(cancelled) == 2

    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            for width in (1440, 390):
                context, page, problems = _open_fixture(
                    browser,
                    server_url,
                    "scale",
                    viewport={"width": width, "height": 900},
                )
                _settle(page)
                section = page.locator("#page details.cancelled-section")
                assert section.count() == 1
                assert section.locator("summary").text_content().strip() == (
                    "Cancelled (2)"
                )
                assert section.get_attribute("open") is None
                assert not section.locator(".cancelled-item").first.is_visible()

                section.locator("summary").click()
                assert section.get_attribute("open") is not None
                dup = section.locator(
                    '[data-cancelled-task="issue:AOX-CANCELLED-1"]'
                )
                assert dup.locator(".cancelled-title").inner_text() == (
                    "Cancelled idea 1"
                )
                link = dup.locator("a.cancelled-id")
                assert link.inner_text() == "AOX-CANCELLED-1"
                assert link.get_attribute("href") == (
                    "https://linear.app/jo-solutions/issue/AOX-CANCELLED-1"
                )
                # blk-2 still waits on it, so its links did NOT move: the
                # line says what it was, the warning below says the rest.
                assert dup.locator(".cancelled-line").inner_text() == (
                    "A duplicate of Frontier run-1."
                )
                assert "its links moved there." not in dup.inner_text()
                assert dup.locator(".cancelled-meta").inner_text() == (
                    "Duplicate · cancelled 2026-09-28"
                )
                assert dup.locator(".cancelled-note").inner_text() == (
                    "Duplicate of AOX-RUN-1"
                )
                # blk-2's unresolved link is reported here, not drawn.
                assert "prerequisite of 1 live task" in (
                    dup.locator(".cancelled-warning").inner_text()
                )

                obsolete = section.locator(
                    '[data-cancelled-task="issue:AOX-CANCELLED-2"]'
                )
                assert obsolete.locator(".cancelled-line").inner_text() == (
                    "No longer needed; its links were removed."
                )
                assert obsolete.locator(".cancelled-meta").inner_text() == (
                    "Obsolete (inferred from its note) · cancelled 2026-09-27"
                )
                assert obsolete.locator(".cancelled-replacement").count() == 0
                assert obsolete.locator(".cancelled-warning").count() == 0
                # The newest cancellation is listed first.
                order = page.evaluate(
                    "() => Array.from(document.querySelectorAll("
                    "'#page [data-cancelled-task]')).map((n) => "
                    "n.dataset.cancelledTask)"
                )
                assert order == ["issue:AOX-CANCELLED-1", "issue:AOX-CANCELLED-2"]
                assert page.evaluate(
                    "() => document.documentElement.scrollWidth"
                ) <= width

                # The replacement is a link that focuses it in the graph.
                dup.locator(
                    'button.cancelled-replacement[data-replacement="issue:AOX-RUN-1"]'
                ).click()
                page.wait_for_selector("#page [data-action=clear-focus]")
                _settle(page)
                seen = page.evaluate(FRONTIER_SCRIPT)
                assert "issue:AOX-RUN-1" in seen["nodes"]
                assert not cancelled & set(seen["nodes"])
                # The section survives the re-render, still open.
                assert (
                    page.locator("#page details.cancelled-section").get_attribute(
                        "open"
                    )
                    is not None
                )

                # Focusing blk-2 never pulls its cancelled prerequisite in.
                page.click("#page [data-action=clear-focus]")
                _settle(page)
                page.click('#page .node-toggle[data-task="issue:AOX-BLK-2"]')
                page.wait_for_selector("#task-expanded-content")
                page.click('#page .focus-node[data-focus="issue:AOX-BLK-2"]')
                page.wait_for_selector("#page [data-action=clear-focus]")
                _settle(page)
                seen = page.evaluate(FRONTIER_SCRIPT)
                assert "issue:AOX-BLK-2" in seen["nodes"]
                assert not cancelled & set(seen["nodes"])
                assert _touches(seen["edges"], cancelled) == []

                # Nor does the whole graph.
                page.click("#page [data-action=clear-focus]")
                _settle(page)
                page.click("#page [data-action=graph-all]")
                _settle(page)
                seen = page.evaluate(FRONTIER_SCRIPT)
                assert len(seen["nodes"]) == 401 - 2
                assert not cancelled & set(seen["nodes"])
                assert _touches(seen["edges"], cancelled) == []
                assert (
                    page.locator('#page .graph-node.state-cancelled').count() == 0
                )
                assert problems == [], problems
                context.close()
        finally:
            browser.close()


def test_caption_finished_count_equals_rendered_history_items(
    server_url: str,  # noqa: F811
) -> None:
    """The caption's "finished in History" count must exactly equal the
    number of rendered ``.history-item`` elements, including on a fixture
    that also carries cancelled tasks (which are never History items)."""

    snapshot = DASHBOARD_FIXTURES["scale"]()
    project = _project(snapshot)
    assert _cancelled_ids(project), "fixture must carry cancelled tasks"

    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(browser, server_url, "scale")
            _settle(page)
            caption = page.locator("#page .graph-scope").inner_text()
            match = re.search(r"(\d+) finished in", caption)
            assert match, caption
            caption_count = int(match.group(1))

            page.click('#page .tabs [data-lens="history"]')
            page.wait_for_selector("#page .history-item")
            history = page.evaluate(HISTORY_SCRIPT)
            assert caption_count == len(history)
            assert problems == []
        finally:
            browser.close()


def test_a_shared_done_prerequisite_across_two_clusters_counts_once(
    server_url: str,  # noqa: F811
) -> None:
    """d:320 is blk-1's OWN done prerequisite, and wait-6's fixture also
    names it -- a different, disconnected cluster (rev-3/wait-6, joined by
    a frontier edge, never joined to blk-1's cluster). Shared across two
    clusters, it must be counted once in total, not once per referencing
    cluster."""

    snapshot = DASHBOARD_FIXTURES["scale"]()
    project = _project(snapshot)
    frontier = set(_frontier_ids(project))
    done_ids = {t["task_id"] for t in project["tasks"] if t["state"] == "done"}
    referenced_done = {
        edge["from_task_id"]
        for edge in project["edges"]
        if edge["from_task_id"] in done_ids and edge["to_task_id"] in frontier
    }
    shared = scale_done_id(320)
    referencing = {
        edge["to_task_id"]
        for edge in project["edges"]
        if edge["from_task_id"] == shared and edge["to_task_id"] in frontier
    }
    assert referencing == {"issue:AOX-BLK-1", "issue:AOX-WAIT-6"}

    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(browser, server_url, "scale")
            _settle(page)
            texts = page.locator("#page .graph-chip").all_inner_texts()
            total_chip_done = sum(int(re.search(r"\d+", t).group()) for t in texts)
            # Every distinct done prerequisite referenced by the frontier,
            # counted exactly once across all chips -- d:320 is not
            # counted in both blk-1's cluster and rev-3/wait-6's cluster.
            assert total_chip_done == len(referenced_done)
            assert problems == []
        finally:
            browser.close()


def test_a_done_chip_expands_its_finished_prerequisites_and_collapses(
    server_url: str,  # noqa: F811
) -> None:
    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(browser, server_url, "scale")
            _settle(page)
            # run-1's cluster (run-1, run-2, wait-1/2/3/9/10/12) waits on
            # done tasks 350, 351, 340 and 352.
            cluster_done = [scale_done_id(i) for i in (340, 350, 351, 352)]
            chip = page.locator("#page .graph-chip").filter(has_text="✓ 4 done")
            assert chip.count() == 1
            key = chip.get_attribute("data-chip")
            chip.locator("button").click()
            _settle(page)
            seen = page.evaluate(FRONTIER_SCRIPT)
            for task_id in cluster_done:
                assert task_id in seen["nodes"]
            assert f"{scale_done_id(350)}>issue:AOX-RUN-1" in seen["edges"]
            assert f"done:{key}" not in seen["chips"]
            assert seen["overlaps"] == []

            page.click(f'#page .graph-scope [data-done-cluster="{key}"]')
            _settle(page)
            seen = page.evaluate(FRONTIER_SCRIPT)
            assert not set(cluster_done) & set(seen["nodes"])
            assert f"done:{key}" in seen["chips"]
            assert problems == []
        finally:
            browser.close()


def test_a_stale_expanded_chip_key_never_renders_an_unlabeled_collapse_control(
    server_url: str,  # noqa: F811
) -> None:
    """run-1's cluster (run-1, run-2, wait-1/2/3/9/10/12) has the "✓ 4
    done" chip. Expand it, then search for "rev-3" -- every member of that
    cluster drops out of the frontier entirely, so its cluster key no
    longer names any current chip. The stale key must be pruned from
    ``expandedDone``, or the caption would render a "Collapse done" button
    for a cluster that no longer exists."""

    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(browser, server_url, "scale")
            _settle(page)
            chip = page.locator("#page .graph-chip").filter(has_text="✓ 4 done")
            assert chip.count() == 1
            key = chip.get_attribute("data-chip")
            chip.locator("button").click()
            _settle(page)
            assert (
                page.locator(
                    f'#page .graph-scope [data-done-cluster="{key}"]'
                ).count()
                == 1
            )

            page.fill("#search", "rev-3")
            _settle(page)
            seen = page.evaluate(FRONTIER_SCRIPT)
            assert "issue:AOX-RUN-1" not in seen["nodes"]
            # No orphan "Collapse done" control for the now-gone cluster.
            assert page.locator("#page .graph-scope [data-done-cluster]").count() == 0
            assert problems == []
        finally:
            browser.close()


def test_completing_a_task_moves_it_from_the_graph_to_history_at_its_merge_time(
    server_url: str,  # noqa: F811
) -> None:
    """History lays finished work out by ``completed_at``; when a running
    task completes it leaves the frontier and lands last in History, on
    its merge day, at its merge time."""

    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(browser, server_url, "scale")
            _settle(page)
            assert (
                page.locator(
                    '#page .graph-node[data-task-id="issue:AOX-RUN-2"]'
                ).count()
                == 1
            )

            page.click('#page .tabs [data-lens="history"]')
            page.wait_for_selector("#page .history-item")
            history = page.evaluate(HISTORY_SCRIPT)
            # Every dated done task (the packet has no recorded time), in
            # completion order.
            assert len(history) == 360
            assert history[0] == {
                "id": scale_done_id(0),
                "at": scale_completed_at(0),
                "day": scale_completed_at(0)[:10],
            }
            assert [h["id"] for h in history] == [scale_done_id(i) for i in range(360)]
            days = [h["day"] for h in history]
            assert page.locator("#page .history-day").count() == len(set(days))
            assert "1 finished with no recorded completion time" in (
                page.locator("#page .graph-scope").inner_text()
            )

            merged_at = (
                datetime.fromisoformat(scale_completed_at(359)) + timedelta(hours=5)
            ).isoformat()
            snapshot = DASHBOARD_FIXTURES["scale"]()
            for task in _project(snapshot)["tasks"]:
                if task["task_id"] == "issue:AOX-RUN-2":
                    task.update(state="done", completed_at=merged_at, owner_role=None)
            page.evaluate("(s) => window.hermesDashboard.applySnapshot(s)", snapshot)
            page.wait_for_function(
                "() => document.querySelectorAll('#page .history-item').length === 361"
            )
            history = page.evaluate(HISTORY_SCRIPT)
            assert history[-1] == {
                "id": "issue:AOX-RUN-2",
                "at": merged_at,
                "day": merged_at[:10],
            }
            item = page.locator('#page .history-item[data-task-id="issue:AOX-RUN-2"]')
            assert item.locator("time").inner_text() == merged_at[11:16]
            # Its finished prerequisite's edge is drawn faintly in History.
            assert (
                page.locator(
                    f'#page .history-edge[data-from="{scale_done_id(340)}"]'
                    '[data-to="issue:AOX-RUN-2"]'
                ).count()
                == 1
            )

            page.click('#page .tabs [data-lens="graph"]')
            _settle(page)
            seen = page.evaluate(FRONTIER_SCRIPT)
            assert "issue:AOX-RUN-2" not in seen["nodes"]
            # 21 unfinished frontier tasks; cancelled work is never drawn.
            assert len(seen["nodes"]) == 21
            assert problems == []
        finally:
            browser.close()


def test_focus_mode_shows_two_steps_out_and_clears(
    server_url: str,  # noqa: F811
) -> None:
    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(browser, server_url, "scale")
            _settle(page)
            page.click('#page .node-toggle[data-task="issue:AOX-WAIT-1"]')
            page.wait_for_selector("#task-expanded-content")
            page.click('#page .focus-node[data-focus="issue:AOX-WAIT-1"]')
            page.wait_for_selector("#page [data-action=clear-focus]")
            _settle(page)
            seen = page.evaluate(FRONTIER_SCRIPT)
            # wait-1 <- run-1 <- done 350, 351; wait-1 -> wait-9; and
            # run-1 -> wait-2 (a sibling two steps out through run-1).
            assert sorted(seen["nodes"]) == sorted(
                [
                    "issue:AOX-WAIT-1",
                    "issue:AOX-RUN-1",
                    "issue:AOX-WAIT-9",
                    "issue:AOX-WAIT-2",
                    scale_done_id(350),
                    scale_done_id(351),
                ]
            )
            assert seen["pool"] == [] and seen["chips"] == []
            assert seen["overlaps"] == []

            # A pool task focuses too, and its dependent wait-13 shows.
            page.click("#page [data-action=clear-focus]")
            _settle(page)
            assert page.locator("#page [data-pool-task]").count() == 16
            page.click('#page [data-pool-task="issue:AOX-POOL-1"]')
            page.wait_for_selector("#page [data-action=clear-focus]")
            seen = page.evaluate(FRONTIER_SCRIPT)
            assert sorted(seen["nodes"]) == ["issue:AOX-POOL-1", "issue:AOX-WAIT-13"]
            assert seen["edges"] == ["issue:AOX-POOL-1>issue:AOX-WAIT-13"]

            page.click("#page [data-action=clear-focus]")
            _settle(page)
            seen = page.evaluate(FRONTIER_SCRIPT)
            # The 22 frontier tasks; cancelled work is never drawn.
            assert len(seen["nodes"]) == 22 and len(seen["pool"]) == 16
            assert problems == []
        finally:
            browser.close()


def test_state_and_priority_filters_narrow_the_pool_and_graph(
    server_url: str,  # noqa: F811
) -> None:
    snapshot = DASHBOARD_FIXTURES["scale"]()
    project = _project(snapshot)
    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(browser, server_url, "scale")
            _settle(page)
            page.select_option('#page select[data-filter="state"]', "working")
            _settle(page)
            seen = page.evaluate(FRONTIER_SCRIPT)
            assert sorted(seen["nodes"]) == [f"issue:AOX-RUN-{i}" for i in range(1, 5)]
            assert seen["pool"] == []

            page.select_option('#page select[data-filter="state"]', "")
            page.select_option('#page select[data-filter="priority"]', "1")
            _settle(page)
            seen = page.evaluate(FRONTIER_SCRIPT)
            p1 = {t["task_id"] for t in project["tasks"] if t["priority"] == 1}
            assert seen["pool"] and set(seen["pool"]) <= p1
            assert sorted(seen["pool"]) == sorted(
                task_id for task_id in _pool_ids(project) if task_id in p1
            )
            assert set(seen["nodes"]) <= p1
            assert (
                page.locator('#page select[data-filter="priority"]').input_value()
                == "1"
            )
            assert problems == []
        finally:
            browser.close()


def test_a_cross_project_prerequisite_never_appears_in_pool_or_history(
    server_url: str,  # noqa: F811
) -> None:
    """cross-b's own not-started task and own done task are prerequisites
    of cross-a's frontier work: they may be drawn as graph context, but
    must never appear in cross-a's OWN Ready pool or History."""

    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(
                browser, server_url, "cross-scale"
            )
            _settle(page)
            seen = page.evaluate(FRONTIER_SCRIPT)
            assert "issue:CROSSB-NOT-STARTED" not in seen["pool"]
            assert "issue:CROSSA-POOL-1" in seen["pool"]

            page.click('#page .tabs [data-lens="history"]')
            page.wait_for_selector("#page .history-item")
            history = page.evaluate(HISTORY_SCRIPT)
            history_ids = {h["id"] for h in history}
            assert "issue:CROSSB-DONE" not in history_ids
            assert len(history) == 44
            assert problems == []
        finally:
            browser.close()


def test_switching_project_clears_the_filters(
    server_url: str,  # noqa: F811
) -> None:
    """A filter chosen in one project never carries into another, where it
    could hide every task behind a select that no longer shows it."""

    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            _context, page, problems = _open_fixture(browser, server_url, "multi")
            page.locator('[data-project="alpha-demo"]').first.click()
            _settle(page)
            page.select_option('#page select[data-filter="state"]', "done")
            _settle(page)
            assert page.evaluate(FRONTIER_SCRIPT)["nodes"] == ["alpha-a"]

            page.locator('[data-project="beta-demo"]').first.click()
            _settle(page)
            seen = page.evaluate(FRONTIER_SCRIPT)
            assert sorted(seen["nodes"]) == ["beta-a", "beta-b"]
            assert (
                page.locator('#page select[data-filter="state"]').input_value() == ""
            )
            assert problems == []
        finally:
            browser.close()


def test_a_packet_derived_cancellation_says_why(
    server_url: str,  # noqa: F811
) -> None:
    """INFRA-609 correction c6ba8c7a packet 3: a packet the graph projects
    as cancelled with no roadmap record carries the projection's fallback
    cancellation, so its entry names it obsolete with its parked reason --
    never "Cancelled with no reason recorded." -- and claims no date."""

    with sync_playwright() as playwright:
        browser = _launch_chromium_or_skip(playwright)
        try:
            context, page, problems = _open_fixture(browser, server_url, "states")
            section = page.locator("#page details.cancelled-section")
            assert section.count() == 1
            section.locator("summary").click()
            item = section.locator('[data-cancelled-task="state-cancelled"]')
            assert "Cancelled with no reason recorded." not in item.inner_text()
            assert item.locator(".cancelled-line").inner_text() == (
                "No longer needed; its links were removed."
            )
            assert item.locator(".cancelled-meta").inner_text() == (
                "Obsolete (inferred from its note)"
            )
            assert item.locator(".cancelled-note").inner_text() == (
                "obsolete: issue STATES-9 is done"
            )
            assert problems == [], problems
            context.close()
        finally:
            browser.close()
