"""INFRA-560 correction 9df2574e packet 3: the issue walkthrough, one
browser test per flow, against production-shaped ``/dashboard/api/*``
bodies.

Every JSON body the page reads here comes from the REAL app: one uvicorn
server serving ``create_operations_app(build_console_dependencies(...))``
over a migrated sqlite file (``Database.open`` runs every migration) and a
real ``Settings`` -- the composition ``serve-console`` builds. So
``/dashboard/api/board``, ``explain``, ``projects``, ``jobs``, ``status``,
``tasks/.../evidence`` and ``profile-rollout`` are answered by ``BoardApi``,
``ProjectRegistry``, ``StatusViewService``, ``DatabaseTaskEvidenceProvider``
and ``ProfileRolloutService`` themselves; no body is hand-shaped. (The
fixture-snapshot tests in test_console_browser.py still answer these reads
503 on purpose: they pin the graph layout, not the facts.)

The fixture database is seeded only through real owners or the
schema-shaped ``tests/task_evidence_fixtures`` rows the daemon would
write, with DISTINCT linked ids: a delivered issue ``FXD-1`` whose roadmap
node is ``roadmap:fxd-1`` and whose graph task is ``issue:FXD-1``, plus
local roadmap tasks with no issue. The substituted boundaries are the
Keychain store, the worker-start effect (``ScriptedStarter``) and -- for
the Linear sync flow only -- the Linear GraphQL transport (``FakeLinear``
behind the production ``TaskLinearSync`` drain). Real Linear is never
called.
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, expect, sync_playwright

from hermes_orchestrator.config import load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.instance_profiles import InstanceProfiles
from hermes_orchestrator.project_registry import (
    ProjectRegistry,
    RegistrationRequest,
    StartOutcome,
)
from hermes_orchestrator.remote.api import RemoteDependencies
from hermes_orchestrator.role_topology import topology_from_legacy_defaults
from hermes_orchestrator.task_edits import TaskEditService
from hermes_orchestrator.task_linear_sync import TaskLinearSync
from tests import task_evidence_fixtures as fx
from tests.remote.test_dashboard_journey_browser import (
    CSP_VIOLATION_LISTENER,
    Served,
)
from tests.test_project_registry import make_repo, write_live_config
from tests.test_task_edits import TEAM_ID, FakeLinear

PROJECT = fx.PROJECT
OTHER = "fixture-other"
DELIVERED = "FXD-1"
DELIVERED_TASK = f"issue:{DELIVERED}"
DELIVERED_NODE = f"roadmap:{DELIVERED.lower()}"
BUILDING = "FXD-2"
QUEUED = "FXD-3"
STUCK = "FXD-4"


class Walkthrough(Served):
    """``Served`` (the journey harness) with a second configured project,
    the Linear transport seam, and a seeded fixture database."""

    def __init__(self, tmp: Path) -> None:
        super().__init__(tmp)
        self.other_repo = make_repo(tmp / "repos" / OTHER)
        write_live_config(
            tmp, {PROJECT: (self.repo, "main"), OTHER: (self.other_repo, "main")}
        )
        # The legacy-default role topology, so the rollout view has
        # templates (a real ``roles.yaml`` v2 file resolves to the same).
        self.settings = load_settings(tmp, tmp / "state").model_copy(
            update={"topology": topology_from_legacy_defaults([PROJECT, OTHER])}
        )
        self.linear = FakeLinear()

    def dependencies(self, database: Database) -> RemoteDependencies:
        # The ONE substituted boundary beyond the journey's: the Linear
        # GraphQL transport under the production drain.
        return dataclasses.replace(
            super().dependencies(database),
            linear_sync=TaskLinearSync(
                database,
                transport=self.linear,
                team_id_for_project=lambda key: TEAM_ID,
                events=EventStore(database),
            ),
        )

    def registry(self, database: Database) -> ProjectRegistry:
        return ProjectRegistry(
            database,
            events=EventStore(database),
            configured=lambda: load_settings(self.tmp, self.tmp / "state").projects,
        )

    def tasks(self, database: Database) -> TaskEditService:
        return TaskEditService(
            database, events=EventStore(database), project_keys=lambda: (PROJECT,)
        )


def _seed(served: Walkthrough) -> dict[str, str]:
    """The fixture state, through the real owners. Returns the local
    tasks' node ids by name."""

    ids: dict[str, str] = {}

    def write(database: Database) -> None:
        served.registry(database).register(
            RegistrationRequest(
                project_key=PROJECT,
                repo_path=str(served.repo),
                integration_branch="main",
            ),
            idempotency_key="seed-register-" + "r" * 12,
            actor="seed",
        )
        # Delivery and seat evidence, as the daemon writes it: one issue
        # merged (inside the board's 24 h window), one claimed, one
        # queued, one in review with no open wake (blocked).
        fx.package(database)
        fx.cell(database)
        fx.full_trace(database, DELIVERED)
        fx.admit(database, BUILDING)
        fx.attempt(
            database,
            BUILDING,
            assignment_id="asg-fxd2",
            claim_id="clm-fxd2",
            lease_id="lse-fxd2",
        )
        fx.admit(database, QUEUED, state="queued")
        fx.admit(database, STUCK, state="review")
        InstanceProfiles(
            database, roles=served.settings.roles, known_projects=(PROJECT, OTHER)
        ).apply(
            scope="future_workers",
            document={"implementer": {"model": "sonnet"}},
            expected_revision=None,
            idempotency_key="seed-profile-1",
            requested_by="seed",
        )
        tasks = served.tasks(database)

        def create(name: str, title: str, **extra: Any) -> str:
            result = tasks.create_task(
                request_id=f"seed-{name}-" + "c" * 16,
                project_key=PROJECT,
                title=title,
                **extra,
            )
            ids[name] = result.node_id
            return result.node_id

        create("alpha", "Alpha foundation", scope="Lay the base", priority=2)
        beta = create("beta", "Beta feature")
        create("gamma", "Gamma subtask", parent=ids["alpha"])
        revision = int(
            database.scalar(
                "SELECT plan_revision FROM work_nodes WHERE node_id = ?", (beta,)
            )
        )
        tasks.set_dependency(
            request_id="seed-dep-" + "d" * 16,
            node_id=beta,
            expected_revision=revision,
            prerequisite=ids["alpha"],
            present=True,
        )

    served.write(write)
    served.seed_jobs(configured=("census",), rows=("census",))
    return ids


@pytest.fixture
def walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Walkthrough, dict[str, str]]]:
    # The owner rows are stamped relative to ``fx.BASE``; two hours ago
    # keeps the merged issue inside the board's 24 h merged window.
    monkeypatch.setattr(
        fx, "BASE", datetime.now(UTC).replace(microsecond=0) - timedelta(hours=2)
    )
    served = Walkthrough(tmp_path)
    ids = _seed(served)
    served.start()
    try:
        yield served, ids
    finally:
        if served._server is not None:
            served.stop()


@pytest.fixture
def page(walk) -> Iterator[Page]:
    served, _ids = walk
    problems: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            context.add_init_script(CSP_VIOLATION_LISTENER)
            value = context.new_page()
            value.on("pageerror", lambda error: problems.append(str(error)))
            value.goto(f"{served.url}/dashboard")
            value.wait_for_selector("#page .graph-node, #page .empty")
            yield value
            assert value.evaluate("() => window.__cspViolations") == []
        finally:
            browser.close()
    assert problems == []


def _api(page: Page, path: str) -> dict[str, Any]:
    response = page.request.get(page.url.split("/dashboard")[0] + path)
    assert response.ok, (path, response.status, response.text())
    return response.json()


def _view(page: Page, name: str) -> None:
    """Reach a view the way a viewer does: the sidebar foot for Projects
    and Settings, the project's action menu for Workers and Delivery."""

    if name in ("projects", "settings"):
        page.click(f'.sidebar-foot [data-view="{name}"]')
        return
    page.click(".more-menu summary[aria-label='Project actions']")
    page.click(f'.more-menu [data-view="{name}"]')


def _row(page: Page, key: str):
    return page.locator(f'#page .project-row[data-project-key="{key}"]')


def _row_action(page: Page, key: str, selector: str) -> None:
    row = _row(page, key)
    row.locator(".more-menu summary").click()
    row.locator(selector).click()


def _toast(page: Page, text: str) -> None:
    expect(page.locator("#toast")).to_contain_text(text, timeout=10000)


def _wait_for_operation(served: Walkthrough, key: str, state: str) -> None:
    """Wait for the project's newest operation to reach ``state`` (the
    start effect runs after the API answers)."""

    deadline = time.monotonic() + 10
    while True:
        latest = served.scalar(
            "SELECT state FROM project_operations WHERE project_key = ? "
            "ORDER BY rowid DESC LIMIT 1",
            key,
        )
        if latest == state:
            return
        assert time.monotonic() < deadline, (key, latest)
        time.sleep(0.1)


# -- 1. the project dialogs --------------------------------------------------


def test_project_dialogs_add_start_resume_archive_and_restore(walk, page: Page) -> None:
    served, _ids = walk
    _view(page, "projects")
    expect(_row(page, PROJECT)).to_contain_text("active")

    # Add: the configured-but-unregistered project, through the dialog.
    page.click('#page [data-action="add-project"]')
    dialog = page.locator("#modal")
    expect(dialog.locator("#modalTitle")).to_have_text("New project")
    page.fill("#projectKey", OTHER)
    page.fill("#projectRepo", str(served.other_repo))
    dialog.get_by_role("button", name="Add project").click()
    _toast(page, "Project added. Workers have not been started.")
    expect(dialog).not_to_be_visible()
    expect(_row(page, OTHER)).to_be_visible()
    assert (
        served.scalar(
            "SELECT state FROM project_registrations WHERE project_key = ?", OTHER
        )
        is not None
    )

    # Start: the dialog-less row action. The API drives the start effect
    # after answering, so the toast honestly says "not yet observed"; the
    # row then shows the (scripted) starter's observed outcome.
    served.starter.outcomes.append(
        StartOutcome(observed=True, code="seated", detail={"cell_id": "c9"})
    )
    _row_action(page, OTHER, f'[data-project-start="{OTHER}"]')
    _toast(page, "Start requested; not yet observed.")
    _wait_for_operation(served, OTHER, "observed")
    assert served.starter.calls == [(OTHER, None)]
    page.reload()
    _view(page, "projects")
    expect(_row(page, OTHER)).to_contain_text("Last operation: start_workers observed")

    # Resume: a start another operator requested was interrupted before
    # its effect ran (an "accepted" start_workers operation); the row
    # offers to resume exactly that operation.
    served.write(
        lambda database: served.registry(database).request_start(
            OTHER,
            issue_id=None,
            idempotency_key="outside-start-" + "o" * 10,
            actor="another-operator",
        )
    )
    page.reload()
    _view(page, "projects")
    resume = _row(page, OTHER).locator("[data-operation-resume]")
    expect(resume).to_have_count(1)
    _row_action(page, OTHER, "[data-operation-resume]")
    _toast(page, "Operation resumed.")
    _wait_for_operation(served, OTHER, "observed")
    assert served.starter.calls == [(OTHER, None), (OTHER, None)]
    expect(_row(page, OTHER).locator("[data-operation-resume]")).to_have_count(0)

    # Archive: the dialog shows the owner's preview before anything
    # changes; nothing is archived until it is confirmed.
    _row_action(page, OTHER, f'[data-project-archive="{OTHER}"]')
    expect(dialog.locator("#modalTitle")).to_have_text(
        f"Remove {OTHER} from active projects?"
    )
    expect(dialog.locator("#confirmArchive")).to_be_visible()
    expect(dialog).to_contain_text("Archive and retain its history")
    assert (
        served.scalar(
            "SELECT state FROM project_registrations WHERE project_key = ?", OTHER
        )
        != "archived"
    )
    dialog.locator("#confirmArchive").click()
    _toast(page, "Project archived; source and history retained.")
    expect(_row(page, OTHER)).to_contain_text("Archived")
    assert (
        served.scalar(
            "SELECT state FROM project_registrations WHERE project_key = ?", OTHER
        )
        == "archived"
    )
    # An archived project offers Restore, not Start or Archive.
    row = _row(page, OTHER)
    expect(row.locator("[data-project-start]")).to_have_count(0)
    expect(row.locator("[data-project-archive]")).to_have_count(0)

    # Restore.
    _row_action(page, OTHER, f'[data-project-restore="{OTHER}"]')
    _toast(page, "Project restored.")
    expect(_row(page, OTHER)).not_to_contain_text("Archived")
    assert (
        served.scalar(
            "SELECT state FROM project_registrations WHERE project_key = ?", OTHER
        )
        != "archived"
    )
    # Restoring never starts workers on its own.
    assert served.starter.calls == [(OTHER, None), (OTHER, None)]


# -- 2. Delivery -------------------------------------------------------------


def test_delivery_view_lists_each_issue_in_its_board_stage(walk, page: Page) -> None:
    _view(page, "delivery")
    rows = page.locator("#page .delivery-row[data-stage]")
    expect(rows).to_have_count(4)
    # INFRA-567: a merged issue's board reason is the merge facts (PR,
    # short merge sha, calendar date of the merge, CI status), computed
    # the same way ``fx.full_trace``'s own review/CI rows were seeded --
    # never the bare word "done".
    merge_date = datetime.fromisoformat(fx.at(55.2)).date().isoformat()
    merge_reason = f"merged #455 as 9fxd1ccc on {merge_date} (CI resolved)"
    expected = {
        "queued_ready": (QUEUED, "Ready", "eligible; the daemon dispatches it"),
        "claimed": (BUILDING, "Building", "claimed by cell-7f3e2a1c (max-c)"),
        "merged": (DELIVERED, "Merged", merge_reason),
        "blocked": (STUCK, "Blocked", "in review with no open candidate wake"),
    }
    for stage, (issue, pill, reason) in expected.items():
        row = page.locator(f'#page .delivery-row[data-stage="{stage}"]')
        expect(row).to_have_count(1)
        expect(row.locator(".pill")).to_have_text(pill)
        expect(row.locator(".subline")).to_contain_text(f"{issue} · {reason}")
    # INFRA-567: the claimed row's subline is exactly "<issue> · <reason>"
    # -- no trailing " · <next command>" duplicating the command the
    # inspector already offers (this used to append
    # "hermes-orchestrator candidate submit ...").
    expect(
        page.locator('#page .delivery-row[data-stage="claimed"] .subline')
    ).to_have_text(f"{BUILDING} · claimed by cell-7f3e2a1c (max-c)")
    expect(
        page.locator('#page .delivery-row[data-stage="claimed"] .subline')
    ).not_to_contain_text("candidate submit")

    # A row opens its task's inspector on the graph.
    page.locator('#page .delivery-row[data-stage="merged"] button[data-task]').click()
    expect(page.locator("#task-expanded-content")).to_be_visible()
    expect(page.locator("#task-expanded-content .task-id")).to_contain_text(DELIVERED)


def test_graph_shows_the_ready_and_in_review_issues_by_their_state(
    walk, page: Page
) -> None:
    for task, state in ((f"issue:{QUEUED}", "ready"), (f"issue:{STUCK}", "review")):
        node = page.locator(f'#page .graph-node[data-task-id="{task}"]')
        expect(node).to_have_attribute("data-state", state, timeout=2000)


# -- 3. Workers: seats and System ----------------------------------------------


def test_workers_view_shows_seats_system_and_jobs(walk, page: Page) -> None:
    _view(page, "workers")
    seat = page.locator(f'#page .project-row[data-seat="{fx.CELL}"]')
    expect(seat).to_be_visible()
    expect(seat.locator("h3")).to_have_text("development")
    expect(seat).to_contain_text(f"{fx.CELL} · max-c")
    expect(seat).to_contain_text("active · busy")

    system = page.locator("#page h3:text-is('System') + .fact-list")
    expect(system).to_contain_text("System: on")
    expect(system).to_contain_text("Resources: ")
    expect(system).to_contain_text(f"{fx.CELL} · {PROJECT} · active")

    capacity = page.locator("#page details[data-section=capacity]")
    capacity.locator("summary").click()
    expect(capacity).to_contain_text(f"{QUEUED} · queued")

    expect(
        page.locator('#page [data-block="jobs"] [data-job="census"]')
    ).to_contain_text("census · scheduled · every:900s · never run")


# -- 4. Settings: the profile rollout ------------------------------------------


def test_settings_view_shows_templates_and_the_recorded_rollout(
    walk, page: Page
) -> None:
    served, _ids = walk
    _view(page, "settings")
    facts = page.locator("#page .worker-facts")
    expect(facts).to_contain_text("implementer")
    expect(facts).to_contain_text("claude-code · fable")
    expect(facts).to_contain_text("merger")

    rollout = page.locator("#page details[data-section=rollout]")
    # The fixture worker has a desired model but nothing running yet, so
    # the rollout is pending, never "In sync".
    expect(rollout.locator("summary")).to_have_text("Rollout · Pending")
    rollout.locator("summary").click()
    revision = served.scalar(
        "SELECT revision_id FROM profile_rollouts ORDER BY rollout_id DESC LIMIT 1"
    )
    assert isinstance(revision, str) and revision
    expect(rollout).to_contain_text(f"Configured {revision} · Latest rollout pending")
    expect(rollout.locator(".fact-list")).to_contain_text(
        f"{fx.CELL} · implementer · desired sonnet · running"
    )
    expect(
        page.get_by_role("link", name="Change the development profile")
    ).to_have_attribute("href", "/console/profiles")


# -- 5. the inspector for an issue-bound task ----------------------------------


def test_inspector_shows_production_evidence_and_next_action(walk, page: Page) -> None:
    requested: list[str] = []
    page.on("request", lambda request: requested.append(request.url))
    toggle = page.locator(f'#page .node-toggle[data-task="{DELIVERED_TASK}"]')
    toggle.click()
    region = page.locator("#task-expanded-content")
    expect(region).to_be_visible()

    # Next action: the explain read's own derivation -- merge facts, never
    # the "ask the Coordinator" fallback, and no repeat "done" badge (the
    # task-id subtitle above already reads "Done").
    next_action = region.locator(".next-action[data-facts=next]")
    merge_date = datetime.fromisoformat(fx.at(55.2)).date().isoformat()
    expect(next_action).to_contain_text(f"merged #455 as 9fxd1ccc on {merge_date}")
    expect(next_action).to_contain_text("CI resolved")
    expect(next_action).not_to_contain_text("ask the Coordinator")

    delivery = region.locator("details[data-section=delivery]")
    delivery.locator("summary").click()
    facts = delivery.locator("[data-facts=delivery]")
    expect(facts).to_contain_text("Candidate")
    expect(facts).to_contain_text("2fxd1bbbb")
    expect(facts).to_contain_text("merged · proven reviewed_tree_equivalent")
    expect(facts).to_contain_text("PR #455 · published")
    expect(facts).to_contain_text("resolved · ci_not_configured")
    # The evidence rows are the latest candidate's items from the task
    # evidence read, never the snapshot's inline evidence.
    items = facts.locator(".fact-list li")
    expect(items.filter(has_text="Pull request #455 published")).to_have_count(1)
    expect(items.filter(has_text="Review merged · merged")).to_have_count(1)
    link = items.filter(has_text="Pull request #455").get_by_role("link", name="open")
    expect(link).to_have_attribute("href", f"https://github.com/{fx.REPO}/pull/455")
    expect(facts.locator("dt", has_text="Activation")).to_have_count(1)
    activation = facts.locator("dt:text-is('Activation') + dd")
    expect(activation).not_to_have_text("Not observed")
    evidence = region.get_by_role("link", name="Evidence and actions")
    expect(evidence).to_have_attribute(
        "href", f"/dashboard/tasks/{PROJECT}/{DELIVERED}"
    )

    worker = region.locator("details[data-section=worker]")
    worker.locator("summary").click()
    expect(worker).to_contain_text("feature/fxd-1")
    expect(worker).to_contain_text("asg-fxd1 · superseded")

    assert any(
        url.endswith(f"/dashboard/api/tasks/{PROJECT}/{DELIVERED}/evidence")
        for url in requested
    ), requested
    assert any(url.endswith(f"/dashboard/api/explain/{DELIVERED}") for url in requested)


# -- 6. priority and scope edits; refused cycles -------------------------------


def _open_editor(page: Page, node_id: str):
    toggle = page.locator(f'#page .node-toggle[data-task="{node_id}"]')
    if toggle.get_attribute("aria-expanded") != "true":
        toggle.click()
    region = page.locator("#task-expanded-content")
    plan = region.locator("details[data-section=plan]")
    if plan.get_attribute("open") is None:
        plan.locator("summary").click()
    expect(region.locator(".task-plan")).to_be_visible()
    return region


def test_priority_and_scope_edits_save_and_cycles_are_refused(walk, page: Page) -> None:
    served, ids = walk
    alpha, beta, gamma = ids["alpha"], ids["beta"], ids["gamma"]
    editor = _open_editor(page, alpha)

    priority = editor.locator('[data-field="priority"]')
    expect(priority).to_have_value("2")
    priority.select_option("0")
    expect(editor.locator(".task-field--priority .task-field__status")).to_have_text(
        "Saved"
    )
    assert (
        served.scalar("SELECT plan_priority FROM work_nodes WHERE node_id = ?", alpha)
        == 0
    )

    scope = editor.locator('[data-field="scope"]')
    expect(scope).to_have_value("Lay the base")
    scope.fill("Lay the base and the walls")
    scope.press("Enter")
    expect(editor.locator(".task-field--scope .task-field__status")).to_have_text(
        "Saved"
    )
    assert (
        served.scalar("SELECT deliverable FROM work_nodes WHERE node_id = ?", alpha)
        == "Lay the base and the walls"
    )
    scope.blur()

    edges = "SELECT count(*) FROM work_edges"
    revision = "SELECT plan_revision FROM work_nodes WHERE node_id = ?"
    before = (served.scalar(edges), served.scalar(revision, alpha))

    # Beta already depends on alpha: alpha depending on beta is a cycle.
    # The picker offers it; the owner refuses it and the refusal is shown.
    editor = _open_editor(page, alpha)
    editor.locator(".task-deps__add").select_option(beta)
    expect(editor.locator(".task-plan__notice")).to_have_text(
        "Not saved: dependency_cycle", timeout=10000
    )

    # Gamma is alpha's subtask: making gamma alpha's parent is a cycle.
    parent = editor.locator('[data-field="parent"]')
    parent.select_option(gamma)
    status = editor.locator(".task-field--parent .task-field__status")
    expect(status).to_contain_text("Not saved: parent_cycle", timeout=10000)
    expect(status.get_by_role("button", name="Retry")).to_be_visible()

    # Both refusals wrote nothing.
    assert (served.scalar(edges), served.scalar(revision, alpha)) == before
    assert (
        served.scalar(
            "SELECT count(*) FROM work_edges WHERE from_node = ? AND to_node = ? "
            "AND kind = 'prerequisite'",
            beta,
            alpha,
        )
        == 0
    )


# -- 7. Linear sync, through the transport seam only ---------------------------


def test_linear_link_and_edit_sync_through_the_transport_seam(walk, page: Page) -> None:
    served, ids = walk
    beta = ids["beta"]
    editor = _open_editor(page, beta)
    state = editor.locator(".task-linear__state")
    expect(state).to_contain_text("Local only")

    editor.locator(".task-linear__link").fill("infra-1")
    editor.get_by_role("button", name="Link", exact=True).click()
    # Committed locally, then the page drains the pending validation
    # through POST /dashboard/api/tasks/linear-sync.
    expect(state).to_contain_text("Linked to INFRA-1 (validated)", timeout=10000)
    assert ("Issue", {"id": "INFRA-1"}) in [
        (operation, {"id": variables.get("id")})
        for operation, variables in served.linear.calls
    ]

    title = editor.locator('[data-field="title"]')
    title.fill("Beta feature, synced")
    title.press("Enter")
    expect(editor.locator(".task-field--title .task-field__status")).to_have_text(
        "Saved"
    )
    title.blur()
    expect(state).to_contain_text("Linear sync r", timeout=10000)
    expect(state).not_to_contain_text("pending", timeout=10000)
    updates = [v for op, v in served.linear.calls if op == "IssueUpdate"]
    assert updates, served.linear.calls
    assert served.linear.issues["INFRA-1"]["title"] == "Beta feature, synced"
