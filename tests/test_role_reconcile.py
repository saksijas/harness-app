"""Desired-vs-observed role reconciliation (INFRA-254).

These tests build plain dataclasses that structurally satisfy
``role_reconcile``'s ``DesiredAssignment``/``DesiredTemplateLike``/
``DesiredTopologyLike`` protocols -- the real declarative topology module
(``role_topology``) is a parallel packet and is deliberately never
imported here. Observed state is seeded directly via SQL against the
exact production schemas (``project_cells``, ``worker_bindings``,
``cmux_surface_bindings``, ``seat_package_bindings``,
``role_package_snapshots``, ``reviewer_channels``) so every scenario is
production-shaped: real cell/generation/thread identities, real state
vocabularies, real foreign keys (``PRAGMA foreign_keys = ON`` is set by
``Database.open``, so a seat binding must reference an existing
snapshot).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.role_reconcile import (
    ObservedRole,
    ReconciliationView,
    RoleDrift,
    observe_roles,
    reconcile_roles,
)

NOW = datetime(2026, 9, 7, 12, tzinfo=UTC)
NOW_ISO = NOW.isoformat()


# --- Desired-topology test doubles (structural, not role_topology) -------


@dataclass(frozen=True, slots=True)
class Template:
    name: str
    kind: str
    runtime: str
    model: str
    provider: str | None
    role_package: str
    visible_panel: bool
    max_children: int | None = None
    wake_route: str = "default"
    profile: str | None = None
    unattended: bool = False
    # The role inputs ``role_topology.to_role_bindings`` carries into the
    # one resolver (INFRA-513: desired resolves through it).
    max_slices: int | None = None
    prompt_file: str | None = None
    required_skills: tuple[str, ...] | None = None
    optional_skills: tuple[str, ...] | None = None
    goal: str | None = None


@dataclass(frozen=True, slots=True)
class Assignment:
    project_key: str | None
    role: str
    kind: str
    lane_role: str
    required: bool = True
    # INFRA-393 "Coordinator on the claude-code runtime".
    managed: bool = True


@dataclass(frozen=True, slots=True)
class Topology:
    templates: dict[str, Template] = field(default_factory=dict)
    assignments: tuple[Assignment, ...] = ()


IMPLEMENTER_TEMPLATE = Template(
    name="fable-implementer",
    kind="implementer",
    runtime="claude-code",
    model="claude-fable",
    provider=None,
    role_package="pkg-implementer-v1",
    visible_panel=True,
)
MERGER_TEMPLATE = Template(
    name="sol-merger",
    kind="merger",
    runtime="codex",
    model="gpt-5.6-sol",
    provider=None,
    role_package="pkg-merger-v1",
    visible_panel=False,
)
ORCHESTRATOR_TEMPLATE = Template(
    name="hermes-orchestrator",
    kind="orchestrator",
    runtime="claude-code",
    model="claude-orchestrator",
    provider="anthropic",
    role_package="pkg-orchestrator-v1",
    visible_panel=True,
)


# --- Database + seeding helpers -------------------------------------------


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def seed_cell(
    database: Database,
    *,
    cell_id: str,
    project_key: str,
    lane_role: str = "development",
    state: str = "active",
    profile_alias: str = "max-a",
    session_id: str = "sess-cell-1",
) -> None:
    database.execute(
        "INSERT INTO project_cells("
        "cell_id, project_key, lane_role, state, profile_alias, session_id, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            cell_id,
            project_key,
            lane_role,
            state,
            profile_alias,
            session_id,
            NOW_ISO,
            NOW_ISO,
        ),
    )


def seed_worker_binding(
    database: Database,
    *,
    binding_id: str,
    cell_id: str,
    generation: int,
    session_id: str = "sess-cell-1",
    profile_alias: str = "max-a",
    state: str = "active",
) -> None:
    database.execute(
        "INSERT INTO worker_bindings("
        "binding_id, cell_id, generation, session_id, profile_alias, state, "
        "bound_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (binding_id, cell_id, generation, session_id, profile_alias, state, NOW_ISO),
    )


def seed_surface(
    database: Database,
    *,
    binding_id: str,
    role: str,
    generation: int,
    lane_role: str = "development",
    project_key: str | None = None,
    cell_id: str | None = None,
    session_id: str | None = None,
    profile_alias: str | None = None,
    state: str = "active",
) -> None:
    database.execute(
        "INSERT INTO cmux_surface_bindings("
        "binding_id, role, project_key, cell_id, session_id, profile_alias, "
        "workspace_uuid, surface_uuid, generation, state, created_at, "
        "updated_at, lane_role) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            binding_id,
            role,
            project_key,
            cell_id,
            session_id,
            profile_alias,
            f"ws-{binding_id}",
            f"sf-{binding_id}",
            generation,
            state,
            NOW_ISO,
            NOW_ISO,
            lane_role,
        ),
    )


def seed_package(
    database: Database,
    *,
    content_hash: str,
    package_id: str,
    role: str,
    runtime: str,
    model: str,
    provider: str | None,
    launch_pins: dict[str, object] | None = None,
) -> None:
    canonical = json.dumps(
        {
            "schema": 1,
            "package_id": package_id,
            "role": role,
            "binding": {
                "runtime": runtime,
                "model": model,
                "provider": provider,
                **(launch_pins or {}),
            },
        },
        sort_keys=True,
    )
    database.execute(
        "INSERT INTO role_package_snapshots("
        "content_hash, package_id, role, canonical_json, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (content_hash, package_id, role, canonical, NOW_ISO),
    )


def seed_seat_binding(
    database: Database, *, seat_id: str, generation: int, content_hash: str
) -> None:
    database.execute(
        "INSERT INTO seat_package_bindings("
        "seat_id, generation, content_hash, bound_at) VALUES (?, ?, ?, ?)",
        (seat_id, generation, content_hash, NOW_ISO),
    )


def seed_reviewer_channel(
    database: Database,
    *,
    project_key: str,
    thread_id: str,
    generation: int,
    state: str = "ready",
) -> None:
    database.execute(
        "INSERT INTO reviewer_channels("
        "project_key, thread_id, generation, state, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (project_key, thread_id, generation, state, NOW_ISO, NOW_ISO),
    )


def seed_full_implementer(
    database: Database, *, project_key: str = "demo", cell_id: str = "cell-demo"
) -> None:
    seed_cell(database, cell_id=cell_id, project_key=project_key)
    seed_worker_binding(
        database, binding_id=f"wb-{cell_id}", cell_id=cell_id, generation=1
    )
    seed_surface(
        database,
        binding_id=f"sb-{cell_id}",
        role="lead",
        generation=1,
        lane_role="development",
        project_key=project_key,
        cell_id=cell_id,
        session_id="sess-cell-1",
        profile_alias="max-a",
    )
    seed_package(
        database,
        content_hash=f"hash-{cell_id}",
        package_id=IMPLEMENTER_TEMPLATE.role_package,
        role="implementer",
        runtime=IMPLEMENTER_TEMPLATE.runtime,
        model=IMPLEMENTER_TEMPLATE.model,
        provider=IMPLEMENTER_TEMPLATE.provider,
    )
    seed_seat_binding(
        database, seat_id=cell_id, generation=1, content_hash=f"hash-{cell_id}"
    )


def seed_full_merger(database: Database, *, project_key: str = "demo") -> None:
    thread_id = f"thread-{project_key}"
    seed_reviewer_channel(
        database, project_key=project_key, thread_id=thread_id, generation=1
    )
    seed_package(
        database,
        content_hash=f"hash-{thread_id}",
        package_id=MERGER_TEMPLATE.role_package,
        role="merger",
        runtime=MERGER_TEMPLATE.runtime,
        model=MERGER_TEMPLATE.model,
        provider=MERGER_TEMPLATE.provider,
    )
    seed_seat_binding(
        database, seat_id=thread_id, generation=1, content_hash=f"hash-{thread_id}"
    )


def seed_full_orchestrator(database: Database) -> None:
    seed_surface(
        database,
        binding_id="sb-orchestrator",
        role="orchestrator",
        generation=1,
        # cmux_surface_bindings.lane_role is CHECK-constrained to
        # ('development', 'harness') -- meaningless for a global
        # orchestrator row, so it carries the column's own default.
        lane_role="development",
        session_id="sess-orch-1",
        profile_alias="max-a",
    )
    seed_package(
        database,
        content_hash="hash-orchestrator",
        package_id=ORCHESTRATOR_TEMPLATE.role_package,
        role="orchestrator",
        runtime=ORCHESTRATOR_TEMPLATE.runtime,
        model=ORCHESTRATOR_TEMPLATE.model,
        provider=ORCHESTRATOR_TEMPLATE.provider,
    )
    seed_seat_binding(
        database, seat_id="orchestrator", generation=1, content_hash="hash-orchestrator"
    )


def implementer_assignment(
    project_key: str = "demo", required: bool = True
) -> Assignment:
    return Assignment(
        project_key=project_key,
        role="fable-implementer",
        kind="implementer",
        lane_role="development",
        required=required,
    )


def merger_assignment(project_key: str = "demo", required: bool = True) -> Assignment:
    return Assignment(
        project_key=project_key,
        role="sol-merger",
        kind="merger",
        lane_role="merger",
        required=required,
    )


def orchestrator_assignment(required: bool = True) -> Assignment:
    return Assignment(
        project_key=None,
        role="hermes-orchestrator",
        kind="orchestrator",
        lane_role="orchestrator",
        required=required,
    )


def find(
    view: ReconciliationView, *, lane_role: str, project_key: str | None
) -> RoleDrift:
    for role in view.roles:
        if role.lane_role == lane_role and role.project_key == project_key:
            return role
    raise AssertionError(
        f"no role for ({project_key!r}, {lane_role!r}) in {view.roles!r}"
    )


# --- adopted --------------------------------------------------------------


def test_adopted_implementer_merger_and_orchestrator_when_everything_matches(
    database: Database,
) -> None:
    seed_full_implementer(database)
    seed_full_merger(database)
    seed_full_orchestrator(database)

    topology = Topology(
        templates={
            "fable-implementer": IMPLEMENTER_TEMPLATE,
            "sol-merger": MERGER_TEMPLATE,
            "hermes-orchestrator": ORCHESTRATOR_TEMPLATE,
        },
        assignments=(
            implementer_assignment(),
            merger_assignment(),
            orchestrator_assignment(),
        ),
    )

    view = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)

    assert view.adopted == 3
    assert (view.missing, view.stale, view.drift, view.unconfigured, view.unproven) == (
        0,
        0,
        0,
        0,
        0,
    )
    for role in view.roles:
        assert role.status == "adopted"
        assert role.reason == "identity matches"
        assert role.observed is not None


def test_orchestrator_adopted_once_the_seat_package_binding_exists(
    database: Database,
) -> None:
    """INFRA-260: once ``runtime.resolve_orchestrator_package`` has bound
    the global orchestrator's role package for its active generation --
    the exact durable state a real ``config/roles.yaml`` topology
    produces (``portfolio-orchestrator-v1`` on the ``hermes`` runtime) --
    ``_walk_orchestrator``/``reconcile_roles`` reports the orchestrator
    slot ``adopted`` with a visible surface and the bound package id,
    never ``unproven``."""

    seed_surface(
        database,
        binding_id="sb-orchestrator",
        role="orchestrator",
        generation=1,
        lane_role="development",
        session_id="orchestrator",
        profile_alias=None,
    )
    seed_package(
        database,
        content_hash="hash-portfolio-orchestrator-v1",
        package_id="portfolio-orchestrator-v1",
        role="orchestrator",
        runtime="hermes",
        model="gpt-5.6-sol",
        provider=None,
    )
    seed_seat_binding(
        database,
        seat_id="orchestrator",
        generation=1,
        content_hash="hash-portfolio-orchestrator-v1",
    )

    template = Template(
        name="orchestrator",
        kind="orchestrator",
        runtime="hermes",
        model="gpt-5.6-sol",
        provider=None,
        role_package="portfolio-orchestrator-v1",
        visible_panel=True,
    )
    topology = Topology(
        templates={"orchestrator": template},
        assignments=(
            Assignment(
                project_key=None,
                role="orchestrator",
                kind="orchestrator",
                lane_role="orchestrator",
                required=True,
            ),
        ),
    )

    view = reconcile_roles(database, topology, project_keys=[], now=NOW)

    role = find(view, lane_role="orchestrator", project_key=None)
    assert role.status == "adopted"
    assert role.reason == "identity matches"
    assert role.observed is not None
    assert role.observed["visible_surface"] is True
    assert role.observed["package_id"] == "portfolio-orchestrator-v1"
    assert view.adopted == 1
    assert view.unproven == 0


# --- drift ------------------------------------------------------------


def test_drift_when_the_snapshots_model_differs(database: Database) -> None:
    seed_full_implementer(database)
    # Overwrite with a snapshot bound to a DIFFERENT model than desired.
    database.execute("DELETE FROM seat_package_bindings")
    database.execute("DELETE FROM role_package_snapshots")
    seed_package(
        database,
        content_hash="hash-drift",
        package_id=IMPLEMENTER_TEMPLATE.role_package,
        role="implementer",
        runtime=IMPLEMENTER_TEMPLATE.runtime,
        model="claude-wrong-model",
        provider=IMPLEMENTER_TEMPLATE.provider,
    )
    seed_seat_binding(
        database, seat_id="cell-demo", generation=1, content_hash="hash-drift"
    )

    topology = Topology(
        templates={"fable-implementer": IMPLEMENTER_TEMPLATE},
        assignments=(implementer_assignment(),),
    )

    view = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)

    role = find(view, lane_role="development", project_key="demo")
    assert role.status == "drift"
    assert (
        role.reason
        == f"model: desired {IMPLEMENTER_TEMPLATE.model} observed claude-wrong-model"
    )
    assert view.drift == 1
    assert view.adopted == 0


# --- missing ------------------------------------------------------------


def test_missing_implementer_when_cell_has_no_active_surface_binding(
    database: Database,
) -> None:
    seed_cell(database, cell_id="cell-demo", project_key="demo")
    seed_worker_binding(
        database, binding_id="wb-cell-demo", cell_id="cell-demo", generation=1
    )
    # No cmux_surface_bindings row at all.

    topology = Topology(
        templates={"fable-implementer": IMPLEMENTER_TEMPLATE},
        assignments=(implementer_assignment(),),
    )

    view = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)

    role = find(view, lane_role="development", project_key="demo")
    assert role.status == "missing"
    assert role.reason == "no visible panel"
    assert view.missing == 1


def test_missing_merger_when_no_ready_channel(database: Database) -> None:
    topology = Topology(
        templates={"sol-merger": MERGER_TEMPLATE},
        assignments=(merger_assignment(),),
    )

    view = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)

    role = find(view, lane_role="merger", project_key="demo")
    assert role.status == "missing"
    assert role.reason == "no ready merger channel"
    assert role.observed is None


# --- stale ------------------------------------------------------------


def test_stale_when_only_a_stale_surface_binding_remains(database: Database) -> None:
    seed_cell(database, cell_id="cell-demo", project_key="demo")
    seed_worker_binding(
        database, binding_id="wb-cell-demo", cell_id="cell-demo", generation=1
    )
    seed_surface(
        database,
        binding_id="sb-cell-demo",
        role="lead",
        generation=1,
        lane_role="development",
        project_key="demo",
        cell_id="cell-demo",
        session_id="sess-cell-1",
        profile_alias="max-a",
        state="stale",
    )

    topology = Topology(
        templates={"fable-implementer": IMPLEMENTER_TEMPLATE},
        assignments=(implementer_assignment(),),
    )

    view = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)

    role = find(view, lane_role="development", project_key="demo")
    assert role.status == "stale"
    assert role.reason == "surface binding generation 1 is stale"
    assert view.stale == 1


def test_stale_when_only_a_retired_worker_binding_remains(database: Database) -> None:
    seed_cell(database, cell_id="cell-demo", project_key="demo")
    seed_worker_binding(
        database,
        binding_id="wb-cell-demo",
        cell_id="cell-demo",
        generation=1,
        state="retired",
    )

    topology = Topology(
        templates={"fable-implementer": IMPLEMENTER_TEMPLATE},
        assignments=(implementer_assignment(),),
    )

    view = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)

    role = find(view, lane_role="development", project_key="demo")
    assert role.status == "stale"
    assert role.reason == "worker binding generation 1 retired"
    assert view.stale == 1


# --- unconfigured ------------------------------------------------------


def test_unconfigured_merger_for_a_project_absent_from_desired(
    database: Database,
) -> None:
    seed_full_implementer(database, project_key="demo", cell_id="cell-demo")
    seed_full_merger(database, project_key="rogue-project")

    topology = Topology(
        templates={"fable-implementer": IMPLEMENTER_TEMPLATE},
        assignments=(implementer_assignment(project_key="demo"),),
    )

    view = reconcile_roles(
        database, topology, project_keys=["demo", "rogue-project"], now=NOW
    )

    role = find(view, lane_role="merger", project_key="rogue-project")
    assert role.status == "unconfigured"
    assert "rogue-project" in role.reason
    assert role.desired == {}
    assert role.observed is not None
    assert view.unconfigured == 1


# --- unproven ------------------------------------------------------


def test_unproven_when_no_seat_package_binding_exists(database: Database) -> None:
    seed_cell(database, cell_id="cell-demo", project_key="demo")
    seed_worker_binding(
        database, binding_id="wb-cell-demo", cell_id="cell-demo", generation=1
    )
    seed_surface(
        database,
        binding_id="sb-cell-demo",
        role="lead",
        generation=1,
        lane_role="development",
        project_key="demo",
        cell_id="cell-demo",
        session_id="sess-cell-1",
        profile_alias="max-a",
    )
    # No seat_package_bindings / role_package_snapshots rows at all.

    topology = Topology(
        templates={"fable-implementer": IMPLEMENTER_TEMPLATE},
        assignments=(implementer_assignment(),),
    )

    view = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)

    role = find(view, lane_role="development", project_key="demo")
    assert role.status == "unproven"
    assert role.reason == "no seat package binding for generation 1"
    assert view.unproven == 1


# --- optional roles ------------------------------------------------------


def test_optional_role_absent_is_skipped_entirely(database: Database) -> None:
    # Nothing seeded at all: the harness lane has never existed.
    topology = Topology(
        templates={"fable-implementer": IMPLEMENTER_TEMPLATE},
        assignments=(
            Assignment(
                project_key="demo",
                role="fable-implementer",
                kind="harness",
                lane_role="harness",
                required=False,
            ),
        ),
    )

    view = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)

    assert view.roles == ()
    assert (
        view.adopted,
        view.missing,
        view.stale,
        view.drift,
        view.unconfigured,
        view.unproven,
    ) == (0, 0, 0, 0, 0, 0)


def test_optional_role_present_is_still_reported(database: Database) -> None:
    # A live optional role -- not the "absent" case -- must still be
    # reported (with its real, non-missing status) rather than skipped:
    # only "would otherwise be missing" is what optional silences.
    seed_full_implementer(database, project_key="demo", cell_id="cell-harness")

    topology = Topology(
        templates={"fable-implementer": IMPLEMENTER_TEMPLATE},
        assignments=(
            Assignment(
                project_key="demo",
                role="fable-implementer",
                kind="implementer",
                lane_role="development",
                required=False,
            ),
        ),
    )

    view = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)

    role = find(view, lane_role="development", project_key="demo")
    assert role.status == "adopted"
    assert view.adopted == 1
    assert view.missing == 0


# --- restart consistency ------------------------------------------------


def test_restart_produces_identical_desired_vs_observed_view(
    tmp_path: Path,
) -> None:
    path = tmp_path / "restart.db"
    database = Database.open(path)
    seed_full_implementer(database)
    seed_full_merger(database)
    seed_full_orchestrator(database)

    topology = Topology(
        templates={
            "fable-implementer": IMPLEMENTER_TEMPLATE,
            "sol-merger": MERGER_TEMPLATE,
            "hermes-orchestrator": ORCHESTRATOR_TEMPLATE,
        },
        assignments=(
            implementer_assignment(),
            merger_assignment(),
            orchestrator_assignment(),
        ),
    )

    before = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)
    database.close()

    reopened = Database.open(path)
    try:
        after = reconcile_roles(reopened, topology, project_keys=["demo"], now=NOW)
    finally:
        reopened.close()

    assert before.as_dict() == after.as_dict()


# --- counts ------------------------------------------------------------


def test_counts_sum_to_the_number_of_reported_roles(database: Database) -> None:
    seed_full_implementer(database, project_key="demo", cell_id="cell-demo")
    seed_full_merger(database, project_key="rogue-project")
    # A harness lane with no worker binding at all -> missing.
    seed_cell(database, cell_id="cell-harness", project_key="demo", lane_role="harness")

    topology = Topology(
        templates={
            "fable-implementer": IMPLEMENTER_TEMPLATE,
            "sol-merger": MERGER_TEMPLATE,
        },
        assignments=(
            implementer_assignment(project_key="demo"),
            Assignment(
                project_key="demo",
                role="fable-implementer",
                kind="harness",
                lane_role="harness",
                required=True,
            ),
        ),
    )

    view = reconcile_roles(
        database, topology, project_keys=["demo", "rogue-project"], now=NOW
    )

    total = (
        view.adopted
        + view.missing
        + view.stale
        + view.drift
        + view.unconfigured
        + view.unproven
    )
    assert total == len(view.roles)
    assert total >= 3  # adopted implementer, missing harness, unconfigured merger


# --- observe_roles (direct) ---------------------------------------------


def test_observe_roles_reports_live_implementer(database: Database) -> None:
    seed_full_implementer(database)

    observed = observe_roles(database, ["demo"])

    matches = [role for role in observed if role.lane_role == "development"]
    assert len(matches) == 1
    role: ObservedRole = matches[0]
    assert role.kind == "implementer"
    assert role.live is True
    assert role.visible_surface is True
    assert role.package_id == IMPLEMENTER_TEMPLATE.role_package
    assert role.model == IMPLEMENTER_TEMPLATE.model


def test_observe_roles_omits_a_slot_with_no_evidence_at_all(
    database: Database,
) -> None:
    observed = observe_roles(database, ["demo"])

    assert observed == ()


# --- INFRA-393 "Coordinator on the claude-code runtime": binding_drift, --
# --- unmanaged --------------------------------------------------------------


def test_orchestrator_binding_drift_when_topology_moves_runtime(
    database: Database,
) -> None:
    """The active generation's frozen package is still ``hermes``, but
    the desired topology now names ``claude-code`` -- the exact shape
    an operator's ``config/roles.yaml`` edit produces before ever
    running ``orchestrator-workspace adopt-binding``. ``roles status``
    must report this as drift, prefixed ``binding_drift:`` so it reads
    as this specific, actionable condition."""

    seed_surface(
        database,
        binding_id="sb-orchestrator",
        role="orchestrator",
        generation=1,
        lane_role="development",
        session_id="orchestrator",
        profile_alias=None,
    )
    seed_package(
        database,
        content_hash="hash-portfolio-orchestrator-v1",
        package_id="portfolio-orchestrator-v1",
        role="orchestrator",
        runtime="hermes",
        model="gpt-5.6-sol",
        provider=None,
    )
    seed_seat_binding(
        database,
        seat_id="orchestrator",
        generation=1,
        content_hash="hash-portfolio-orchestrator-v1",
    )

    template = Template(
        name="orchestrator",
        kind="orchestrator",
        runtime="claude-code",
        model="fable",
        provider=None,
        role_package="portfolio-orchestrator-v1",
        visible_panel=True,
    )
    topology = Topology(
        templates={"orchestrator": template},
        assignments=(
            Assignment(
                project_key=None,
                role="orchestrator",
                kind="orchestrator",
                lane_role="orchestrator",
                required=True,
            ),
        ),
    )

    view = reconcile_roles(database, topology, project_keys=[], now=NOW)

    role = find(view, lane_role="orchestrator", project_key=None)
    assert role.status == "drift"
    assert role.reason.startswith("binding_drift:")
    assert "runtime: desired claude-code observed hermes" in role.reason
    assert view.drift == 1


def test_implementer_drift_reason_is_not_prefixed_binding_drift(
    database: Database,
) -> None:
    """The ``binding_drift:`` prefix names the single global
    orchestrator role only -- an ordinary implementer/merger drift
    keeps its plain reason text unchanged."""

    seed_full_implementer(database)

    drifted_template = Template(
        name="fable-implementer",
        kind="implementer",
        runtime="claude-code",
        model="a-different-model",
        provider=IMPLEMENTER_TEMPLATE.provider,
        role_package=IMPLEMENTER_TEMPLATE.role_package,
        visible_panel=True,
    )
    topology = Topology(
        templates={"fable-implementer": drifted_template},
        assignments=(implementer_assignment(),),
    )

    view = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)

    role = find(view, lane_role="development", project_key="demo")
    assert role.status == "drift"
    assert not role.reason.startswith("binding_drift:")


def test_orchestrator_managed_false_reports_unmanaged(
    database: Database,
) -> None:
    """A ``managed: false`` orchestrator assignment is reported
    ``unmanaged`` outright -- no evidence-chain walk, regardless of
    whatever durable orchestrator state (or none at all) happens to be
    sitting in the database from a retired hermes pane."""

    seed_full_orchestrator(database)

    topology = Topology(
        templates={"hermes-orchestrator": ORCHESTRATOR_TEMPLATE},
        assignments=(
            Assignment(
                project_key=None,
                role="hermes-orchestrator",
                kind="orchestrator",
                lane_role="orchestrator",
                required=True,
                managed=False,
            ),
        ),
    )

    view = reconcile_roles(database, topology, project_keys=[], now=NOW)

    role = find(view, lane_role="orchestrator", project_key=None)
    assert role.status == "unmanaged"
    assert role.observed is None
    assert view.unmanaged == 1
    assert view.adopted == 0


def test_orchestrator_managed_false_with_no_durable_state_still_unmanaged(
    database: Database,
) -> None:
    """No durable orchestrator row at all (the daemon never composed a
    workspace owner for it) still reports ``unmanaged``, never
    ``missing``."""

    topology = Topology(
        templates={"hermes-orchestrator": ORCHESTRATOR_TEMPLATE},
        assignments=(
            Assignment(
                project_key=None,
                role="hermes-orchestrator",
                kind="orchestrator",
                lane_role="orchestrator",
                required=True,
                managed=False,
            ),
        ),
    )

    view = reconcile_roles(database, topology, project_keys=[], now=NOW)

    role = find(view, lane_role="orchestrator", project_key=None)
    assert role.status == "unmanaged"


def test_as_dict_includes_unmanaged_count() -> None:
    view = ReconciliationView(
        as_of=NOW.isoformat(),
        roles=(),
        adopted=0,
        missing=0,
        stale=0,
        drift=0,
        unconfigured=0,
        unproven=0,
        unmanaged=2,
    )

    assert view.as_dict()["unmanaged"] == 2


# --- INFRA-395 (critique I5): profile/unattended are binding identity -------


def _claude_orchestrator_view(
    database: Database,
    *,
    frozen: dict[str, object],
    runtime: str = "claude-code",
    desired_runtime: str = "claude-code",
    profile: str | None,
    unattended: bool,
):
    seed_surface(
        database,
        binding_id="sb-orchestrator",
        role="orchestrator",
        generation=1,
        lane_role="development",
        session_id="orchestrator",
        profile_alias=None,
    )
    seed_package(
        database,
        content_hash="hash-coordinator",
        package_id="portfolio-orchestrator-v1",
        role="orchestrator",
        runtime=runtime,
        model="fable",
        provider=None,
        launch_pins=frozen,
    )
    seed_seat_binding(
        database,
        seat_id="orchestrator",
        generation=1,
        content_hash="hash-coordinator",
    )
    template = Template(
        name="orchestrator",
        kind="orchestrator",
        runtime=desired_runtime,
        model="fable",
        provider=None,
        role_package="portfolio-orchestrator-v1",
        visible_panel=True,
        profile=profile,
        unattended=unattended,
    )
    topology = Topology(
        templates={"orchestrator": template},
        assignments=(
            Assignment(
                project_key=None,
                role="orchestrator",
                kind="orchestrator",
                lane_role="orchestrator",
                required=True,
            ),
        ),
    )
    view = reconcile_roles(database, topology, project_keys=[], now=NOW)
    return find(view, lane_role="orchestrator", project_key=None)


def test_orchestrator_launch_pins_matching_the_frozen_package_are_adopted(
    database: Database,
) -> None:
    role = _claude_orchestrator_view(
        database,
        frozen={"profile": "max-a", "unattended": True},
        profile="max-a",
        unattended=True,
    )

    assert (role.status, role.reason) == ("adopted", "identity matches")


def test_a_profile_edit_is_binding_drift(database: Database) -> None:
    role = _claude_orchestrator_view(
        database,
        frozen={"profile": "max-a", "unattended": False},
        profile="max-b",
        unattended=False,
    )

    assert role.status == "drift"
    assert role.reason == "binding_drift: profile: desired max-b observed max-a"


def test_an_unattended_flip_is_binding_drift(database: Database) -> None:
    role = _claude_orchestrator_view(
        database,
        frozen={"profile": "max-a", "unattended": False},
        profile="max-a",
        unattended=True,
    )

    assert role.status == "drift"
    assert role.reason == (
        "binding_drift: unattended: desired True observed False"
    )


def test_a_hermes_orchestrator_never_reports_a_launch_pin_drift(
    database: Database,
) -> None:
    """A hermes template pins nothing, whatever it happens to declare:
    the live hermes Coordinator's status is exactly what it was."""

    role = _claude_orchestrator_view(
        database,
        frozen={},
        runtime="hermes",
        desired_runtime="hermes",
        profile="max-a",
        unattended=False,
    )

    assert (role.status, role.reason) == ("adopted", "identity matches")



# --- INFRA-430: a blocked control channel shows on `roles status` --------


def _file_blocked_receipt(
    database: Database,
    *,
    session_id: str = "sess-cell-1",
    project_key: str = "demo",
    cell_id: str = "cell-demo",
    presented_session: str | None = "99999999-8888-4777-8666-555555555555",
) -> str:
    """The receipt exactly as ``ChannelHub._record_channel_blocked`` files
    it -- through ``ControlOperations``, not raw SQL, so the projection is
    read against the production row shape (dedup key, state, result_json).
    """

    from hermes_orchestrator.control_operations import ControlOperations
    from hermes_orchestrator.events import EventStore

    operations = ControlOperations(database, events=EventStore(database))
    result: dict[str, object] = {
        "refusal": "no active or staged seat binding for this session"
    }
    if presented_session is not None:
        result["presented_session"] = presented_session
        result["presented_cell_id"] = "cell-retired"
    operation = operations.record(
        kind="channel.blocked",
        project_key=project_key,
        cell_id=cell_id,
        session_id=session_id,
        result=result,
        reason="probe: the hosted sidecar presents another seat",
    )
    assert operation is not None
    return operation.operation_id


def test_a_live_blocked_channel_receipt_shows_in_the_roles_status_reason(
    database: Database,
) -> None:
    """INFRA-430 acceptance 2: "the refusal is visible and durable: it
    reaches the existing ``channel.blocked`` receipt and shows on ``roles
    status``".

    The live 2026-09-21 shape: the cell is active, the worker binding is
    active, and the newest lead surface binding is closed -- a seat that
    is running and cannot be reached at all. Before this correction the
    reconciliation view said only that the surface binding was closed,
    and nothing anywhere said the seat's channel was being refused every
    minute.
    """

    seed_cell(database, cell_id="cell-demo", project_key="demo")
    seed_worker_binding(
        database, binding_id="wb-cell-demo", cell_id="cell-demo", generation=1
    )
    seed_surface(
        database,
        binding_id="sb-cell-demo",
        role="lead",
        generation=1,
        lane_role="development",
        project_key="demo",
        cell_id="cell-demo",
        session_id="sess-cell-1",
        profile_alias="max-a",
        state="closed",
    )
    _file_blocked_receipt(database)

    topology = Topology(
        templates={"fable-implementer": IMPLEMENTER_TEMPLATE},
        assignments=(implementer_assignment(),),
    )

    view = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)

    role = find(view, lane_role="development", project_key="demo")
    assert role.status == "stale"
    assert role.reason == (
        "surface binding generation 1 is closed; control channel BLOCKED "
        "(live channel.blocked receipt for session sess-cell-1: no active "
        "or staged seat binding for this session; its sidecar presents "
        "session 99999999-8888-4777-8666-555555555555)"
    )
    # ``roles status`` prints the reason verbatim, and --json carries it.
    assert "channel.blocked" in json.dumps(view.as_dict())


def test_a_blocked_receipt_surfaces_even_when_the_identity_matches(
    database: Database,
) -> None:
    """A fully bound, ``adopted`` lead can still be channel-less: the
    refusal is about the sidecar's identity, not the seat's bindings."""

    seed_full_implementer(database)
    _file_blocked_receipt(database, presented_session=None)

    topology = Topology(
        templates={"fable-implementer": IMPLEMENTER_TEMPLATE},
        assignments=(implementer_assignment(),),
    )

    view = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)

    role = find(view, lane_role="development", project_key="demo")
    assert role.status == "adopted"
    assert role.reason == (
        "identity matches; control channel BLOCKED (live channel.blocked "
        "receipt for session sess-cell-1: no active or staged seat binding "
        "for this session)"
    )


def test_an_acknowledged_receipt_is_not_reported_and_a_recurrence_is(
    database: Database,
) -> None:
    """Only a LIVE (``published``) receipt is reported: once the lead has
    acknowledged it the row is history, and the hub republishes a fresh
    one the moment the refusal recurs (``channel_hub`` correction
    ec769a6c), which shows again."""

    from hermes_orchestrator.control_operations import ControlOperations
    from hermes_orchestrator.events import EventStore

    seed_full_implementer(database)
    operation_id = _file_blocked_receipt(database, presented_session=None)
    operations = ControlOperations(database, events=EventStore(database))
    assert operations.acknowledge(operation_id, session_id="sess-cell-1")

    topology = Topology(
        templates={"fable-implementer": IMPLEMENTER_TEMPLATE},
        assignments=(implementer_assignment(),),
    )

    acknowledged = reconcile_roles(
        database, topology, project_keys=["demo"], now=NOW
    )
    assert find(
        acknowledged, lane_role="development", project_key="demo"
    ).reason == "identity matches"

    _file_blocked_receipt(database, presented_session=None)
    recurred = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)
    assert "control channel BLOCKED" in find(
        recurred, lane_role="development", project_key="demo"
    ).reason


# The live 2026-09-22 shape recorded in the critique of correction
# ec769a6c: cell ``fcf9f909`` rotated from session ``dd1dd2b4`` to
# ``af455996``, and the ``channel.blocked`` receipt ``894ed5e0`` filed
# for ``dd1dd2b4`` is still ``published`` -- and always will be, because
# that session will never register again (the only automatic supersede)
# and no lead will ever acknowledge a receipt addressed to it.
ROTATED_CELL = "cell-fcf9f909"
ROTATED_AWAY_SESSION = "dd1dd2b4-1111-4222-8333-444444444444"
CURRENT_SESSION = "af455996-1111-4222-8333-444444444444"


def test_a_receipt_for_a_session_the_cell_rotated_away_from_is_not_reported(
    database: Database,
) -> None:
    """Critique 3bc84a5b, F3: a live receipt is not the same thing as a
    live incident.

    The reachable window is exactly this one: the incumbent's worker
    binding is retired and the replacement's is not bound yet, so
    ``_walk_lane``'s ``binding_stale`` branch reports the RETIRED
    binding's session -- the very session the never-clearable receipt
    names. Without the staleness clause ``roles status`` prints
    ``control channel BLOCKED`` about an incident the rotation ended
    (three of the four published rows on live were in that shape, one of
    them six days old).
    """

    seed_cell(
        database,
        cell_id=ROTATED_CELL,
        project_key="demo",
        session_id=CURRENT_SESSION,
    )
    seed_worker_binding(
        database,
        binding_id="wb-rotated-away",
        cell_id=ROTATED_CELL,
        generation=2,
        session_id=ROTATED_AWAY_SESSION,
        state="retired",
    )
    seed_surface(
        database,
        binding_id="sb-rotated-away",
        role="lead",
        generation=5,
        lane_role="development",
        project_key="demo",
        cell_id=ROTATED_CELL,
        session_id=ROTATED_AWAY_SESSION,
        profile_alias="max-a",
        state="lost",
    )
    _file_blocked_receipt(
        database,
        session_id=ROTATED_AWAY_SESSION,
        cell_id=ROTATED_CELL,
        presented_session=None,
    )

    topology = Topology(
        templates={"fable-implementer": IMPLEMENTER_TEMPLATE},
        assignments=(implementer_assignment(),),
    )

    view = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)

    role = find(view, lane_role="development", project_key="demo")
    # The role IS resolved to the rotated-away session -- the clause is
    # what keeps the receipt off it, not a missing session.
    assert role.observed is not None
    assert role.observed["session_id"] == ROTATED_AWAY_SESSION
    assert "BLOCKED" not in role.reason
    assert "channel.blocked" not in json.dumps(view.as_dict())


def test_a_receipt_for_the_cells_current_session_is_still_reported(
    database: Database,
) -> None:
    """The same rotated cell, one rotation later: the receipt filed for
    the session the cell now holds is a live incident and must still
    show. The clause drops stale receipts, never current ones."""

    seed_cell(
        database,
        cell_id=ROTATED_CELL,
        project_key="demo",
        session_id=CURRENT_SESSION,
    )
    seed_worker_binding(
        database,
        binding_id="wb-current",
        cell_id=ROTATED_CELL,
        generation=3,
        session_id=CURRENT_SESSION,
    )
    seed_surface(
        database,
        binding_id="sb-current",
        role="lead",
        generation=7,
        lane_role="development",
        project_key="demo",
        cell_id=ROTATED_CELL,
        session_id=CURRENT_SESSION,
        profile_alias="max-a",
    )
    _file_blocked_receipt(
        database,
        session_id=CURRENT_SESSION,
        cell_id=ROTATED_CELL,
        presented_session=None,
    )

    topology = Topology(
        templates={"fable-implementer": IMPLEMENTER_TEMPLATE},
        assignments=(implementer_assignment(),),
    )

    view = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)

    role = find(view, lane_role="development", project_key="demo")
    assert (
        "control channel BLOCKED (live channel.blocked receipt for session "
        f"{CURRENT_SESSION}: no active or staged seat binding for this "
        "session)"
    ) in role.reason


def test_blocked_receipts_are_read_only_for_the_reconciled_projects(
    database: Database,
) -> None:
    """Critique 3bc84a5b, F6: the scan is scoped to ``project_keys``, so
    another project's receipt is never read and a reconciliation with no
    assignments reads no ``control_operations`` row at all."""

    seed_full_implementer(database)
    _file_blocked_receipt(database, project_key="other", presented_session=None)

    topology = Topology(
        templates={"fable-implementer": IMPLEMENTER_TEMPLATE},
        assignments=(implementer_assignment(),),
    )

    view = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)

    assert find(
        view, lane_role="development", project_key="demo"
    ).reason == "identity matches"


def test_a_receipt_for_another_session_never_touches_this_role(
    database: Database,
) -> None:
    """The clause is keyed on the exact session the hub addressed the
    receipt to -- a receipt filed under the retired seat it was presented
    as (the pre-INFRA-430 address) belongs to nobody in this view."""

    seed_full_implementer(database)
    _file_blocked_receipt(
        database,
        session_id="99999999-8888-4777-8666-555555555555",
        cell_id="cell-retired",
        presented_session=None,
    )

    topology = Topology(
        templates={"fable-implementer": IMPLEMENTER_TEMPLATE},
        assignments=(implementer_assignment(),),
    )

    view = reconcile_roles(database, topology, project_keys=["demo"], now=NOW)

    assert find(
        view, lane_role="development", project_key="demo"
    ).reason == "identity matches"
