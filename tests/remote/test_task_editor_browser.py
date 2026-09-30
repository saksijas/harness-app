"""INFRA-352: the dashboard's inline task editor in a real browser.

Two layers, both in headless Chromium under the production CSP:

* ``EditCore`` (``static/task_editor.js``), the DOM-free save/draft/
  revision logic, driven with an in-page scripted transport and manual
  timers so rapid edits, out-of-order and lost responses, offline saves
  and conflicts are deterministic;
* the live dashboard (``/dashboard``) served by a real
  uvicorn over the real ``build_console_dependencies`` wiring and a real
  sqlite file, reached as a local browser: typing, idle/Enter/blur saves,
  Shift+Enter, Escape, a live refresh while typing, a stale-revision
  conflict resolved in place, offline, reload, and create/subtask.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import uvicorn
from playwright.sync_api import Page, expect, sync_playwright

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_work_graph import WorkGraphStore
from hermes_orchestrator.remote.api import create_operations_app
from hermes_orchestrator.remote.auth import RemoteCredentialService
from hermes_orchestrator.remote.serve import build_console_dependencies
from tests.remote.test_auth import FakeKeychain

PROJECT = "demo"
GITHUB_REPOS = {PROJECT: "acme/hermes-task-editor-browser"}


@dataclass(frozen=True)
class Served:
    url: str
    database_path: Path


def _seed(database_path: Path) -> None:
    database = Database.open(database_path)
    try:
        store = WorkGraphStore(database, events=EventStore(database))
        store.upsert_node(
            node_id="roadmap:alpha",
            project_key=PROJECT,
            title="Alpha task",
            deliverable="Alpha scope",
        )
        store.upsert_node(
            node_id="roadmap:beta", project_key=PROJECT, title="Beta task"
        )
    finally:
        database.close()


@pytest.fixture(scope="module")
def served(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Served]:
    state_dir = tmp_path_factory.mktemp("task-editor")
    database_path = state_dir / "state.db"
    _seed(database_path)
    store = FakeKeychain()
    RemoteCredentialService(keychain=store).initialize()
    holder: dict[str, uvicorn.Server] = {}
    configured = threading.Event()

    def serve() -> None:
        database = Database.open(database_path)
        try:
            app = create_operations_app(
                build_console_dependencies(
                    database=database,
                    github_repos=GITHUB_REPOS,
                    secret_store=store,
                    playbook_path=state_dir / "playbooks.yaml",
                )
            )
            holder["server"] = uvicorn.Server(
                uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
            )
            configured.set()
            holder["server"].run()
        finally:
            database.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    assert configured.wait(timeout=15)
    server = holder["server"]
    deadline = time.monotonic() + 15
    while not server.started:
        assert time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield Served(url=f"http://127.0.0.1:{port}", database_path=database_path)
    server.should_exit = True
    thread.join(timeout=15)


def _db_value(served: Served, sql: str, *params: object) -> object:
    connection = sqlite3.connect(f"file:{served.database_path}?mode=ro", uri=True)
    try:
        row = connection.execute(sql, params).fetchone()
        return None if row is None else row[0]
    finally:
        connection.close()


@pytest.fixture
def page(served: Served) -> Iterator[Page]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            yield page
            assert errors == []
        finally:
            browser.close()


# -- EditCore, deterministic ---------------------------------------------------

_CORE_HARNESS = """
() => {
  const { EditCore } = window.HermesTaskEditor;
  const sent = [];
  const pending = [];
  const timers = new Map();
  let timerId = 0;
  const transport = {
    send(operation, payload) {
      sent.push({ operation, payload: JSON.parse(JSON.stringify(payload)) });
      return new Promise(
        (resolve, reject) => pending.push({ resolve, reject, payload })
      );
    },
  };
  let online = true;
  const core = new EditCore({
    transport,
    setTimer: (fn) => { timerId += 1; timers.set(timerId, fn); return timerId; },
    clearTimer: (id) => timers.delete(id),
    isOnline: () => online,
  });
  const plan = (revision, title) => ({
    node_id: "roadmap:t", revision, title, scope: null, acceptance: null,
    milestone: null, priority: null, parent: null, prerequisites: [],
  });
  window.__core = {
    core, sent, pending, timers, plan,
    setOnline(value) { online = value; },
    fireTimers() {
      const fns = [...timers.values()];
      timers.clear();
      fns.forEach((f) => f());
    },
    field(name) {
      const f = core.field("roadmap:t", name);
      return {
        status: f.status, draft: f.draft, base: f.base,
        error: f.error, remote: f.remote,
      };
    },
    settle() { return new Promise((r) => setTimeout(r, 0)); },
  };
  core.observe(plan(3, "Base"));
  core.field("roadmap:t", "title");
}
"""


def _core(page: Page, served: Served) -> None:
    page.goto(f"{served.url}/dashboard")
    page.wait_for_function("() => window.HermesTaskEditor !== undefined")
    page.evaluate(_CORE_HARNESS)


def test_idle_save_rapid_typing_never_replaces_newer_text(
    page: Page, served: Served
) -> None:
    _core(page, served)
    result = page.evaluate(
        """async () => {
          const h = window.__core;
          h.core.input("roadmap:t", "title", "Ne");
          const afterFirstInput = h.sent.length;
          h.fireTimers();                         // 3 s idle elapsed
          await h.settle();
          h.core.input("roadmap:t", "title", "New");   // typing continues
          h.core.input("roadmap:t", "title", "Newer");
          const whileSaving = h.field("title");
          // The (slow) first response arrives only now.
          h.pending.shift().resolve({ status: 200, body: {
            revision: 4, node_id: "roadmap:t", plan: h.plan(4, "Ne") } });
          await h.settle(); await h.settle();
          const afterFirst = h.field("title");
          h.pending.shift().resolve({ status: 200, body: {
            revision: 5, node_id: "roadmap:t", plan: h.plan(5, "Newer") } });
          await h.settle(); await h.settle();
          return { afterFirstInput, whileSaving, afterFirst, final: h.field("title"),
                   sent: h.sent.map((s) => s.payload) };
        }"""
    )
    assert result["afterFirstInput"] == 0  # nothing sent before idle/Enter/blur
    assert result["whileSaving"]["status"] == "saving"
    assert result["whileSaving"]["draft"] == "Newer"
    # The first response never replaced the newer draft...
    assert result["afterFirst"]["draft"] == "Newer"
    assert result["afterFirst"]["status"] == "saving"
    # ...and the newer text went out next, against the revision the first
    # save produced -- one request at a time, in order.
    assert [s["changes"] for s in result["sent"]] == [
        {"title": "Ne"},
        {"title": "Newer"},
    ]
    assert [s["expected_revision"] for s in result["sent"]] == [3, 4]
    assert result["final"]["status"] == "saved"
    assert result["final"]["draft"] == "Newer"


def test_lost_response_retries_with_the_same_request_id(
    page: Page, served: Served
) -> None:
    _core(page, served)
    result = page.evaluate(
        """async () => {
          const h = window.__core;
          h.core.input("roadmap:t", "title", "Lost");
          h.core.commit("roadmap:t", "title");
          await h.settle();
          h.pending.shift().reject(new DOMException("aborted", "AbortError"));
          await h.settle(); await h.settle();
          const afterLoss = h.field("title");
          h.core.retry("roadmap:t", "title");
          await h.settle();
          h.pending.shift().resolve({ status: 200, body: {
            revision: 4, node_id: "roadmap:t", replayed: true,
            plan: h.plan(4, "Lost") } });
          await h.settle(); await h.settle();
          return { afterLoss, final: h.field("title"),
                   ids: h.sent.map((s) => s.payload.request_id) };
        }"""
    )
    assert result["afterLoss"]["status"] == "failed"  # never "saved"
    assert result["afterLoss"]["draft"] == "Lost"
    assert len(result["ids"]) == 2 and result["ids"][0] == result["ids"][1]
    assert result["final"]["status"] == "saved"


def test_offline_never_shows_saved_and_keeps_the_draft(
    page: Page, served: Served
) -> None:
    _core(page, served)
    result = page.evaluate(
        """async () => {
          const h = window.__core;
          h.setOnline(false);
          h.core.input("roadmap:t", "title", "Offline text");
          h.core.commit("roadmap:t", "title");
          await h.settle();
          h.pending.shift().reject(new TypeError("Failed to fetch"));
          await h.settle(); await h.settle();
          const offline = h.field("title");
          // A live refresh with the unchanged committed plan arrives.
          h.core.observe(h.plan(3, "Base"));
          const afterRefresh = h.field("title");
          h.setOnline(true);
          h.core.retryAll();
          await h.settle();
          h.pending.shift().resolve({ status: 200, body: {
            revision: 4, node_id: "roadmap:t", plan: h.plan(4, "Offline text") } });
          await h.settle(); await h.settle();
          return { offline, afterRefresh, final: h.field("title") };
        }"""
    )
    assert result["offline"]["status"] == "offline"
    assert result["afterRefresh"]["draft"] == "Offline text"
    assert result["afterRefresh"]["status"] == "offline"
    assert result["final"]["status"] == "saved"


def test_conflict_keeps_draft_and_resolves_in_place(page: Page, served: Served) -> None:
    _core(page, served)
    result = page.evaluate(
        """async () => {
          const h = window.__core;
          h.core.input("roadmap:t", "title", "Mine");
          // Someone else committed r4 while we typed: the refresh flags it.
          h.core.observe(h.plan(4, "Theirs"));
          const flagged = h.field("title");
          h.core.commit("roadmap:t", "title");        // no save from a conflict
          const sentWhileConflict = h.sent.length;
          h.core.resolve("roadmap:t", "title", "mine");
          await h.settle();
          const request = h.sent[h.sent.length - 1].payload;
          h.pending.shift().resolve({ status: 200, body: {
            revision: 5, node_id: "roadmap:t", plan: h.plan(5, "Mine") } });
          await h.settle(); await h.settle();
          // A server-side stale refusal also becomes an in-place conflict.
          h.core.input("roadmap:t", "title", "Again");
          h.core.commit("roadmap:t", "title");
          await h.settle();
          h.pending.shift().resolve({ status: 409, body: {
            code: "stale_revision", current: h.plan(7, "Elsewhere") } });
          await h.settle(); await h.settle();
          const refused = h.field("title");
          h.core.resolve("roadmap:t", "title", "theirs");
          return { flagged, sentWhileConflict, request, refused,
                   final: h.field("title") };
        }"""
    )
    assert result["flagged"]["status"] == "conflict"
    assert result["flagged"]["draft"] == "Mine"
    assert result["flagged"]["remote"] == "Theirs"
    assert result["sentWhileConflict"] == 0
    assert result["request"]["expected_revision"] == 4
    assert result["request"]["changes"] == {"title": "Mine"}
    assert result["refused"]["status"] == "conflict"
    assert result["refused"]["draft"] == "Again"
    assert result["refused"]["remote"] == "Elsewhere"
    assert result["final"]["status"] == "clean"
    assert result["final"]["draft"] == "Elsewhere"
    assert result["final"]["base"] == "Elsewhere"


def test_escape_reverts_and_a_create_keeps_one_request_id(
    page: Page, served: Served
) -> None:
    _core(page, served)
    result = page.evaluate(
        """async () => {
          const h = window.__core;
          h.core.input("roadmap:t", "title", "Draft");
          h.core.escape("roadmap:t", "title");
          const reverted = h.field("title");
          const timersLeft = h.timers.size;
          const draft = h.core.newCreate("demo", null);
          draft.title = "New task";
          const first = h.core.submitCreate(draft);
          h.core.submitCreate(draft);           // rapid second Enter: ignored
          await h.settle();
          h.pending.shift().reject(new TypeError("Failed to fetch"));
          await first;
          const retried = h.core.submitCreate(draft);
          await h.settle();
          h.pending.shift().resolve({ status: 200, body: {
            node_id: "roadmap:task-x", revision: 1, plan: null } });
          await retried;
          const creates = h.sent.filter((s) => s.operation === "create");
          return { reverted, timersLeft, ids: creates.map((s) => s.payload.request_id),
                   status: draft.status };
        }"""
    )
    assert result["reverted"]["status"] == "clean"
    assert result["reverted"]["draft"] == "Base"
    assert result["timersLeft"] == 0
    assert len(result["ids"]) == 2 and result["ids"][0] == result["ids"][1]
    assert result["status"] == "saved"


# -- the live dashboard, end to end ------------------------------------------


def _open_task(page: Page, served: Served, node_id: str):
    """Load the live page, expand the task's graph node, and open its
    "Scope & acceptance" section, where the editor mounts (INFRA-560)."""

    page.goto(f"{served.url}/dashboard")
    toggle = page.locator(f'#page .graph-node .node-toggle[data-task="{node_id}"]')
    if toggle.get_attribute("aria-expanded") != "true":
        toggle.click()
    region = page.locator("#task-expanded-content")
    plan = region.locator("details[data-section=plan]")
    if plan.get_attribute("open") is None:
        plan.locator("summary").click()
    expect(region.locator("[data-editor-slot] .task-plan")).to_be_visible()
    return region


_GRAPH_HAS_TITLE = (
    "(t) => [...document.querySelectorAll('#page .graph-node')]"
    ".some((el) => el.textContent.includes(t))"
)


def test_live_editor_saves_on_idle_enter_and_keeps_typing_through_refresh(
    page: Page, served: Served
) -> None:
    article = _open_task(page, served, "roadmap:alpha")
    title = article.locator('[data-field="title"]')
    status = article.locator(".task-field--title .task-field__status")
    expect(title).to_have_value("Alpha task")
    # Not bound to running work: no binding hint.
    expect(article.locator(".task-plan__bound")).to_be_hidden()
    # Subtle editable background in the viewing geometry: no border, a tint.
    styles = title.evaluate(
        "(el) => [getComputedStyle(el).borderTopWidth,"
        " getComputedStyle(el).backgroundColor]"
    )
    assert styles[0] == "0px"
    assert styles[1] not in ("rgba(0, 0, 0, 0)", "transparent")

    title.fill("Alpha renamed")
    expect(status).to_have_text("Unsaved")
    # Saved only after 3 s idle, and only once Harness acknowledged it.
    expect(status).to_have_text("Saved", timeout=8000)
    assert (
        _db_value(
            served, "SELECT title FROM work_nodes WHERE node_id = 'roadmap:alpha'"
        )
        == "Alpha renamed"
    )

    scope = article.locator('[data-field="scope"]')
    scope.click()
    scope.press("End")
    scope.press("Shift+Enter")
    scope.type("second line")
    # A live refresh arrives mid-typing: the draft is untouched.
    page.evaluate(
        "() => fetch('/dashboard/snapshot.json').then((r) => r.json())"
        ".then((s) => window.hermesDashboard.applySnapshot(s))"
    )
    expect(scope).to_have_value("Alpha scope\nsecond line")
    assert page.evaluate("() => document.activeElement.dataset.field") == "scope"
    scope.press("Enter")
    scope_status = article.locator(".task-field--scope .task-field__status")
    expect(scope_status).to_have_text("Saved")
    assert (
        _db_value(
            served, "SELECT deliverable FROM work_nodes WHERE node_id = 'roadmap:alpha'"
        )
        == "Alpha scope\nsecond line"
    )

    # Escape reverts an unsaved draft.
    acceptance = article.locator('[data-field="acceptance"]')
    acceptance.fill("never saved")
    acceptance.press("Escape")
    expect(acceptance).to_have_value("")
    assert (
        _db_value(
            served, "SELECT acceptance FROM work_nodes WHERE node_id = 'roadmap:alpha'"
        )
        is None
    )

    # Reload retains the acknowledged edit.
    article = _open_task(page, served, "roadmap:alpha")
    expect(article.locator('[data-field="title"]')).to_have_value("Alpha renamed")


def test_live_editor_conflict_offline_and_blur(page: Page, served: Served) -> None:
    article = _open_task(page, served, "roadmap:beta")
    title = article.locator('[data-field="title"]')
    status = article.locator(".task-field--title .task-field__status")

    # Someone else edits the task while this page holds revision N.
    other = Database.open(served.database_path)
    try:
        revision = int(
            other.scalar(
                "SELECT plan_revision FROM work_nodes WHERE node_id = 'roadmap:beta'"
            )
        )
        with other.transaction() as connection:
            WorkGraphStore(other, events=EventStore(other)).update_plan_in(
                connection,
                node_id="roadmap:beta",
                expected_revision=revision,
                fields={"title": "Beta by someone else"},
            )
    finally:
        other.close()
    title.fill("Beta mine")
    title.press("Enter")
    expect(status).to_contain_text("Changed elsewhere")
    expect(status).to_contain_text("Beta by someone else")
    expect(title).to_have_value("Beta mine")  # draft retained
    status.get_by_role("button", name="Keep mine").click()
    expect(status).to_have_text("Saved")
    assert (
        _db_value(served, "SELECT title FROM work_nodes WHERE node_id = 'roadmap:beta'")
        == "Beta mine"
    )

    # Offline: never "Saved"; back online, the same edit is retried.
    page.context.set_offline(True)
    milestone = article.locator('[data-field="milestone"]')
    milestone.fill("M-offline")
    milestone.blur()  # blur commits
    expect(
        article.locator(".task-field--milestone .task-field__status")
    ).to_contain_text("Not saved")
    assert (
        _db_value(
            served, "SELECT milestone FROM work_nodes WHERE node_id = 'roadmap:beta'"
        )
        is None
    )
    page.context.set_offline(False)
    page.evaluate("() => window.dispatchEvent(new Event('online'))")
    expect(article.locator(".task-field--milestone .task-field__status")).to_have_text(
        "Saved"
    )
    assert (
        _db_value(
            served, "SELECT milestone FROM work_nodes WHERE node_id = 'roadmap:beta'"
        )
        == "M-offline"
    )


def test_live_editor_creates_a_subtask_once_and_shows_it_local_only(
    page: Page, served: Served
) -> None:
    article = _open_task(page, served, "roadmap:alpha")
    article.get_by_role("button", name="Add subtask").click()
    box = article.locator(".task-create textarea")
    box.fill("Child from the browser")
    # Two Enter presses in the same instant: one create request only.
    box.evaluate(
        "(el) => { for (let i = 0; i < 2; i += 1) el.dispatchEvent("
        "new KeyboardEvent('keydown', {key: 'Enter', bubbles: true})); }"
    )
    page.wait_for_function(
        _GRAPH_HAS_TITLE, arg="Child from the browser", timeout=8000
    )
    assert (
        _db_value(
            served,
            "SELECT count(*) FROM work_nodes WHERE title = 'Child from the browser'",
        )
        == 1
    )
    child = _db_value(
        served,
        "SELECT node_id FROM work_nodes WHERE title = 'Child from the browser'",
    )
    assert (
        _db_value(
            served,
            "SELECT to_node FROM work_edges WHERE from_node = ? AND kind = 'parent'",
            child,
        )
        == "roadmap:alpha"
    )
    child_article = _open_task(page, served, child)
    expect(child_article.locator(".task-linear__state")).to_contain_text("Local only")


def test_live_editor_link_field_survives_refresh_and_shows_pending_validation(
    page: Page, served: Served
) -> None:
    article = _open_task(page, served, "roadmap:beta")
    state = article.locator(".task-linear__state")
    expect(state).to_contain_text("Local only")
    link = article.locator(".task-linear__link")
    link.fill("infra-1")
    page.evaluate(
        "() => fetch('/dashboard/snapshot.json').then((r) => r.json())"
        ".then((s) => window.hermesDashboard.applySnapshot(s))"
    )
    expect(link).to_have_value("infra-1")
    article.get_by_role("button", name="Link", exact=True).click()
    # Committed locally; Linear validation is shown separately as pending
    # (this runtime has no Linear routing, so it stays pending).
    expect(state).to_contain_text("Linked to INFRA-1 -- validation pending")
    assert (
        _db_value(
            served, "SELECT issue_id FROM work_nodes WHERE node_id = 'roadmap:beta'"
        )
        == "INFRA-1"
    )
    assert (
        _db_value(
            served,
            "SELECT state FROM external_effects WHERE operation = 'task_link' "
            "AND target = 'roadmap:beta'",
        )
        == "pending"
    )
